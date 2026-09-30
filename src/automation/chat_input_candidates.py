from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping


MIN_ACCEPTED_SCORE = 2500

PROMPT_RE = re.compile(
    "|".join(
        (
            r"\bmessage\b",
            r"\bchat\b",
            r"\breply\b",
            r"\bwrite\b",
            r"\btype\b",
            r"\bcompose\b",
            r"\btextbox\b",
            r"\u8bf7\u8f93\u5165",
            r"\u8bf7\u8f93\u5165\u6d88\u606f",
            r"\u6d88\u606f",
            r"\u804a\u5929",
            r"\u56de\u590d",
            r"\u53d1\u9001",
            r"\u0412\u0432\u0435\u0434\u0438\u0442\u0435",
            r"\u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435",
            r"\u041f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430",
            r"\u043d\u0430\u043f\u0438\u0448\u0438\u0442\u0435",
        )
    ),
    flags=re.IGNORECASE,
)

SEARCH_RE = re.compile(
    "|".join(
        (
            r"\bsearch\b",
            r"\bfind\b",
            r"\bquery\b",
            r"\bkeyword\b",
            r"\bkeywords\b",
            r"\bfilter\b",
            r"global-search",
            r"top-search",
            r"contact-search",
            r"wangwang-search",
            r"ww-search",
            r"ali-?search",
            r"\u641c\u7d22",
            r"\u67e5\u627e",
            r"\u641c\u4e00\u4e0b",
            r"\u5173\u952e\u8bcd",
            r"\u043f\u043e\u0438\u0441\u043a",
        )
    ),
    flags=re.IGNORECASE,
)

LOGIN_RE = re.compile(
    "|".join(
        (
            r"\blogin\b",
            r"\bsign[\s_-]*in\b",
            r"\bpassword\b",
            r"\bpasswd\b",
            r"\busername\b",
            r"\baccount\b",
            r"\bemail\b",
            r"\bphone\b",
            r"\bmobile\b",
            r"\u767b\u5f55",
            r"\u5bc6\u7801",
            r"\u8d26\u53f7",
            r"\u624b\u673a",
            r"\u90ae\u7bb1",
        )
    ),
    flags=re.IGNORECASE,
)

FILE_UPLOAD_RE = re.compile(
    r"\bfile\b|\bupload\b|\battachment\b|\bimage\b|\bphoto\b|\u4e0a\u4f20|\u9644\u4ef6|\u56fe\u7247",
    flags=re.IGNORECASE,
)

RICH_EDITOR_RE = re.compile(
    r"prosemirror|ql-editor|quill|drafteditor|public-drafteditor-content|editor|composer|sendbox|textarea|textbox|rich",
    flags=re.IGNORECASE,
)

MESSAGE_CLASS_RE = re.compile(
    r"message|chat|im|ww|wangwang|editor|composer|sendbox|textarea|textbox|input",
    flags=re.IGNORECASE,
)

EXCLUDED_INPUT_TYPES = {
    "hidden",
    "button",
    "submit",
    "checkbox",
    "radio",
    "file",
    "image",
    "reset",
    "password",
    "search",
}


@dataclass(frozen=True, slots=True)
class CandidateBox:
    x: float = 0.0
    y: float = 0.0
    width: float = 0.0
    height: float = 0.0
    top: float = 0.0
    bottom: float = 0.0
    left: float = 0.0
    right: float = 0.0

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "CandidateBox":
        data = value or {}
        x = _float(data.get("x", data.get("left", 0)))
        y = _float(data.get("y", data.get("top", 0)))
        width = _float(data.get("width", 0))
        height = _float(data.get("height", 0))
        top = _float(data.get("top", y))
        left = _float(data.get("left", x))
        bottom = _float(data.get("bottom", top + height))
        right = _float(data.get("right", left + width))
        return cls(x=x, y=y, width=width, height=height, top=top, bottom=bottom, left=left, right=right)

    @property
    def center_y(self) -> float:
        return self.top + self.height / 2


@dataclass(frozen=True, slots=True)
class ChatInputCandidate:
    tag_name: str
    input_type: str
    role: str
    contenteditable: str
    placeholder: str
    aria_label: str
    class_name: str
    element_id: str
    name: str
    inner_text: str
    text_content: str
    value: str
    selector: str
    rect: CandidateBox
    viewport_width: float
    viewport_height: float
    visible: bool
    enabled: bool
    editable: bool
    disabled: bool
    readonly: bool
    is_iframe: bool
    frame_url: str | None
    source: str
    stage: str
    dist_to_send: float | None
    dist_to_counter: float | None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "ChatInputCandidate":
        tag_name = str(raw.get("tagName") or raw.get("tag_name") or "").lower()
        input_type = str(raw.get("type") or raw.get("input_type") or "").lower()
        role = str(raw.get("role") or "").lower()
        contenteditable = str(raw.get("contenteditable") or raw.get("contentEditable") or "").lower()
        class_name = str(raw.get("className") or raw.get("class_name") or "")
        element_id = str(raw.get("id") or raw.get("element_id") or "")
        placeholder = str(raw.get("placeholder") or "")
        aria_label = str(raw.get("ariaLabel") or raw.get("aria-label") or raw.get("aria_label") or "")
        inner_text = str(raw.get("innerText") or raw.get("inner_text") or "")
        text_content = str(raw.get("textContent") or raw.get("text_content") or "")
        value = str(raw.get("value") or "")
        rect = CandidateBox.from_mapping(raw.get("rect") if isinstance(raw.get("rect"), Mapping) else None)
        viewport = raw.get("viewport") if isinstance(raw.get("viewport"), Mapping) else {}
        viewport_width = _float(raw.get("viewportWidth", viewport.get("width", 0)))
        viewport_height = _float(raw.get("viewportHeight", viewport.get("height", 0))) or 900.0

        editable = raw.get("isEditable")
        if editable is None:
            editable = _infer_editable(tag_name, input_type, role, contenteditable, class_name)

        return cls(
            tag_name=tag_name,
            input_type=input_type,
            role=role,
            contenteditable=contenteditable,
            placeholder=placeholder,
            aria_label=aria_label,
            class_name=class_name,
            element_id=element_id,
            name=str(raw.get("name") or ""),
            inner_text=inner_text,
            text_content=text_content,
            value=value,
            selector=str(raw.get("selector") or ""),
            rect=rect,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            visible=_bool(raw.get("isVisible", raw.get("visible", True))),
            enabled=_bool(raw.get("isEnabled", raw.get("enabled", True))),
            editable=_bool(editable),
            disabled=_bool(raw.get("disabled", False)),
            readonly=_bool(raw.get("readOnly", raw.get("readonly", False))),
            is_iframe=_bool(raw.get("is_iframe", raw.get("isIframe", False))),
            frame_url=str(raw.get("frame_url") or raw.get("frameUrl") or "") or None,
            source=str(raw.get("source") or ""),
            stage=str(raw.get("stage") or ""),
            dist_to_send=_optional_float(raw.get("distToSend", raw.get("dist_to_send"))),
            dist_to_counter=_optional_float(raw.get("distToCounter", raw.get("dist_to_counter"))),
        )


@dataclass(frozen=True, slots=True)
class CandidateScore:
    score: int
    accepted: bool
    positive_reasons: tuple[str, ...]
    rejection_reasons: tuple[str, ...]


def score_chat_input_candidate(raw: Mapping[str, Any] | ChatInputCandidate) -> CandidateScore:
    candidate = raw if isinstance(raw, ChatInputCandidate) else ChatInputCandidate.from_mapping(raw)
    score = 0
    positive: list[str] = []
    rejected: list[str] = []

    searchable_text = _searchable_text(candidate)
    lower_class = candidate.class_name.lower()

    if not candidate.visible:
        score -= 10_000
        rejected.append("not_visible")
    else:
        score += 1000
        positive.append("visible")

    if not candidate.enabled or candidate.disabled or candidate.readonly:
        score -= 8000
        rejected.append("not_enabled")
    else:
        score += 500
        positive.append("enabled")

    if candidate.input_type in EXCLUDED_INPUT_TYPES:
        score -= 9000
        rejected.append(f"excluded_type:{candidate.input_type}")

    if not candidate.editable:
        score -= 7000
        rejected.append("not_editable")
    else:
        score += 1200
        positive.append("editable")

    if SEARCH_RE.search(searchable_text):
        score -= 9000
        rejected.append("search_field")

    if LOGIN_RE.search(searchable_text):
        score -= 9000
        rejected.append("login_field")

    if candidate.input_type == "file" or FILE_UPLOAD_RE.search(searchable_text):
        score -= 9000
        rejected.append("file_upload")

    if candidate.rect.width < 20 or candidate.rect.height < 8:
        score -= 5000
        rejected.append("too_small")

    if candidate.tag_name == "textarea":
        score += 900
        positive.append("textarea")
    elif candidate.tag_name == "input":
        score += 350
        positive.append("input")

    if candidate.contenteditable in {"true", "plaintext-only"}:
        score += 1200
        positive.append("contenteditable")

    if candidate.role == "textbox":
        score += 900
        positive.append("role_textbox")

    if RICH_EDITOR_RE.search(lower_class):
        score += 1400
        positive.append("rich_editor_class")

    if MESSAGE_CLASS_RE.search(searchable_text):
        score += 350
        positive.append("message_context")

    if PROMPT_RE.search(searchable_text):
        score += 1200
        positive.append("message_prompt")

    bottom_ratio = candidate.rect.center_y / max(candidate.viewport_height, 1)
    if bottom_ratio >= 0.60:
        score += 1200
        positive.append("bottom_40_percent")
    elif bottom_ratio >= 0.50:
        score += 450
        positive.append("lower_half")
    elif bottom_ratio < 0.25:
        score -= 1500
        positive.append("top_of_viewport_penalty")

    if 80 <= candidate.rect.width <= 1400 and 14 <= candidate.rect.height <= 280:
        score += 450
        positive.append("composer_dimensions")

    if candidate.dist_to_send is not None:
        if candidate.dist_to_send < 100:
            score += 1700
            positive.append("very_close_to_send_button")
        elif candidate.dist_to_send < 220:
            score += 1200
            positive.append("close_to_send_button")
        elif candidate.dist_to_send < 450:
            score += 650
            positive.append("near_send_button")

    if candidate.dist_to_counter is not None:
        if candidate.dist_to_counter < 100:
            score += 900
            positive.append("close_to_character_counter")
        elif candidate.dist_to_counter < 220:
            score += 450
            positive.append("near_character_counter")

    if candidate.stage == "after_panel_click":
        score += 150
        positive.append("after_panel_click")

    if len(candidate.inner_text) > 800 or len(candidate.text_content) > 1000:
        score -= 1200
        rejected.append("too_much_text")

    accepted = not rejected and score >= MIN_ACCEPTED_SCORE
    return CandidateScore(
        score=int(score),
        accepted=accepted,
        positive_reasons=tuple(positive),
        rejection_reasons=tuple(rejected),
    )


def rank_chat_input_candidates(raw_candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ranked: list[dict[str, Any]] = []
    for raw in raw_candidates:
        scored = score_chat_input_candidate(raw)
        item = dict(raw)
        item["score"] = scored.score
        item["isAccepted"] = scored.accepted
        item["scoreReasons"] = list(scored.positive_reasons)
        item["rejectionReasons"] = list(scored.rejection_reasons)
        ranked.append(item)
    ranked.sort(key=lambda item: (bool(item.get("isAccepted")), int(item.get("score", 0))), reverse=True)
    return ranked


def best_chat_input_candidate(raw_candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    for candidate in rank_chat_input_candidates(raw_candidates):
        if candidate.get("isAccepted"):
            return candidate
    return None


def _infer_editable(
    tag_name: str,
    input_type: str,
    role: str,
    contenteditable: str,
    class_name: str,
) -> bool:
    if tag_name == "textarea":
        return True
    if tag_name == "input" and input_type not in EXCLUDED_INPUT_TYPES:
        return True
    if role == "textbox":
        return True
    if contenteditable in {"true", "plaintext-only"}:
        return True
    return bool(RICH_EDITOR_RE.search(class_name or ""))


def _searchable_text(candidate: ChatInputCandidate) -> str:
    return " ".join(
        value
        for value in (
            candidate.placeholder,
            candidate.aria_label,
            candidate.class_name,
            candidate.element_id,
            candidate.name,
            candidate.inner_text[:500],
            candidate.text_content[:500],
            candidate.value[:200],
            candidate.selector,
        )
        if value
    )


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "none", "no"}
    return bool(value)


def _float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
