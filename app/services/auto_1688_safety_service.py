from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class Auto1688SafetyDecision:
    safe: bool
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {"safe": self.safe, "reason": self.reason}


class Auto1688SafetyService:
    def evaluate_suggested_reply(
        self,
        suggested_reply: str | None,
        *,
        supplier_reply_text: str | None = None,
        previous_outgoing_message: str | None = None,
        supplier_messages: list[dict[str, Any]] | None = None,
        allow_ambiguous_followup: bool = False,
    ) -> Auto1688SafetyDecision:
        text = _repair_possible_mojibake(str(suggested_reply or ""))
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            return Auto1688SafetyDecision(safe=False, reason="suggested reply is empty")

        risk_reason = _first_risk_reason(text)
        if risk_reason:
            return Auto1688SafetyDecision(safe=False, reason=risk_reason)

        supplier_context = _supplier_context_text(supplier_reply_text, supplier_messages)
        if _supplier_refused_direct_overseas_shipping(supplier_context):
            if _asks_rejected_direct_international_shipping(text):
                return Auto1688SafetyDecision(
                    safe=False,
                    reason="Suggested reply repeats rejected direct international shipping path.",
                )
            if not _mentions_china_warehouse_or_forwarder(text):
                return Auto1688SafetyDecision(
                    safe=False,
                    reason=(
                        "supplier refused direct overseas shipping and reply does not switch to "
                        "China domestic warehouse/freight-forwarder"
                    ),
                )

        if _is_too_similar_to_previous_outgoing(text, previous_outgoing_message):
            return Auto1688SafetyDecision(safe=False, reason="suggested reply repeats previous outgoing message")

        if not _looks_like_clarification_question(text):
            return Auto1688SafetyDecision(safe=False, reason="reply is not a clarification question")

        if _is_generic_low_quality_question(text):
            return Auto1688SafetyDecision(safe=False, reason="suggested reply is generic and not useful")

        if _supplier_reply_is_negative_or_unhelpful(supplier_context) and not _adapts_to_supplier_context(text):
            if allow_ambiguous_followup and _mentions_allowed_procurement_detail(text):
                return Auto1688SafetyDecision(
                    safe=True,
                    reason="Safe aggressive clarification question. It asks only for allowed procurement details.",
                )
            return Auto1688SafetyDecision(
                safe=False,
                reason="supplier reply is negative/refusal/unhelpful and the next step is ambiguous",
            )

        if not _mentions_allowed_procurement_detail(text):
            return Auto1688SafetyDecision(
                safe=False,
                reason="reply does not ask only for allowed procurement details",
            )

        if _supplier_refused_direct_overseas_shipping(supplier_context) and _mentions_china_warehouse_or_forwarder(text):
            return Auto1688SafetyDecision(
                safe=True,
                reason=(
                    "Safe clarification question. It asks about China domestic warehouse/freight-forwarder "
                    "instead of rejected direct overseas shipping."
                ),
            )

        return Auto1688SafetyDecision(
            safe=True,
            reason="clarification question within allowed procurement details",
        )


_RISK_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, flags=re.IGNORECASE), reason)
    for pattern, reason in (
        (
            r"\b(pay|payment|prepay|paid)\b"
            r"|\u043e\u043f\u043b\u0430\u0442\w*"
            r"|\u043f\u043b\u0430\u0442[\u0435\u0451]\u0436\w*"
            r"|\u0437\u0430\u043f\u043b\u0430\u0447\w*"
            r"|\u652f\u4ed8|\u4ed8\u6b3e|\u9a6c\u4e0a\u4ed8\u6b3e",
            "reply mentions payment",
        ),
        (
            r"\binvoice\b"
            r"|\u0441\u0447[\u0435\u0451]\u0442\w*"
            r"|\u0438\u043d\u0432\u043e\u0439\u0441\w*"
            r"|\u53d1\u7968",
            "reply mentions invoice",
        ),
        (
            r"\bconfirm(?:\s+the)?\s+order\b|\u786e\u8ba4\u8ba2\u5355|\u786e\u8ba4\u4e0b\u5355",
            "reply confirms an order",
        ),
        (
            r"\bplace(?:\s+an)?\s+order\b|\border\s+now\b|\border\b(?!\s+quantity)"
            r"|\u0437\u0430\u043a\u0430\u0437\w*|\u043e\u0444\u043e\u0440\u043c\w*"
            r"|\u4e0b\u5355|\u53ef\u4ee5\u4e0b\u5355|\u8ba2\u5355",
            "reply places an order",
        ),
        (
            r"\bi\s+will\s+buy\b|\bwe\s+will\s+buy\b|\bagree(?:d|ment)?\b"
            r"|\u6211\u4f1a\u4e70|\u540c\u610f|\u0441\u043e\u0433\u043b\u0430\u0441\w*",
            "reply agrees to buy",
        ),
        (
            r"\bwe\s+accept\b|\baccepted\b|\baccept(?:ed|s)?\s+(?:price|terms?)\b|\bterms?\b"
            r"|\u6211\u4eec\u63a5\u53d7|\u6761\u6b3e|\u6761\u4ef6|\u0443\u0441\u043b\u043e\u0432\w*",
            "reply accepts terms",
        ),
        (
            r"\bsend\s+to\s+this\s+address\b|\baddress\b"
            r"|\u0430\u0434\u0440\u0435\u0441\w*|\u5730\u5740|\u6536\u8d27\u5730\u5740",
            "reply contains address or personal data",
        ),
        (r"\blink\b|\burl\b|\u94fe\u63a5|\u0441\u0441\u044b\u043b\u043a\w*", "reply mentions link"),
        (r"\b(phone|tel|telephone|whatsapp|wechat)\b|\u7535\u8bdd|\u624b\u673a|\u5fae\u4fe1", "reply contains address or personal data"),
        (r"\b(bank|card|credit\s+card|debit\s+card)\b|\u94f6\u884c|\u94f6\u884c\u5361|\u5361\u53f7", "reply contains bank or card info"),
        (r"\b(passport|id\s+number|personal\s+data)\b|\u8eab\u4efd\u8bc1|\u62a4\u7167", "reply contains personal data"),
    )
)

_ALLOWED_DETAIL_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, flags=re.IGNORECASE)
    for pattern in (
        r"\b(unit\s+price|price|cost)\b|\u5355\u4ef7|\u4ef7\u683c|\u62a5\u4ef7",
        r"\bmoq\b|\bminimum\s+order\s+quantity\b|\u8d77\u8ba2\u91cf",
        r"\bshipping\s+(cost|fee|price|time|method|path|route)\b"
        r"|\blogistics\s+(path|route)\b|\bfreight\b|\bdelivery\s+(cost|time|method)\b"
        r"|\u8fd0\u8d39|\u7269\u6d41|\u53d1\u8d27|\u8fd0\u8f93",
        r"\bwarehouse\b|\bforwarder\b|\bfreight\s+forwarder\b|\bforwarding\s+agent\b|\bchina\s+(address|warehouse)\b|\u4ed3\u5e93|\u8d27\u4ee3|\u8f6c\u8fd0",
        r"\bproduction\s+time\b|\blead\s+time\b|\bdispatch\s+time\b|\bship\s+out\s+time\b"
        r"|\u4ea4\u671f|\u751f\u4ea7\u65f6\u95f4|\u53d1\u8d27\u65f6\u95f4",
        r"\bpackaging\b|\bpackage\b|\bpacking\b|\u5305\u88c5",
        r"\bcarton\b|\bpcs?\s+per\s+carton\b|\bquantity\s+per\s+carton\b|\u6bcf\u7bb1|\u88c5\u7bb1|\u7bb1\u89c4",
        r"\bweight\b|\u91cd\u91cf",
        r"\bdimensions?\b|\bsize\b|\u5c3a\u5bf8",
        r"\bstock\b|\binventory\b|\bavailability\b|\bin\s+stock\b|\u5e93\u5b58|\u73b0\u8d27",
        r"\bmaterial\b|\bfabric\b|\bcomposition\b|\bcustomi[sz](e|ed|ation)\b"
        r"|\bcustom\s+(logo|color|size)\b|\boem\b|\bodm\b"
        r"|\u6750\u8d28|\u6750\u6599|\u5b9a\u5236|\u5b9a\u505a",
    )
)

_QUESTION_START_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, flags=re.IGNORECASE)
    for pattern in (
        r"^(could|can|would|will|do|does|is|are|what|how|when|which|please\s+(confirm|clarify|provide|tell))\b",
        r"^(\u8bf7\u95ee|\u8bf7\u786e\u8ba4|\u9ebb\u70e6\u786e\u8ba4|\u80fd\u5426|\u53ef\u4ee5|\u591a\u4e45|\u591a\u5c11)",
    )
)

_DIRECT_OVERSEAS_REFUSAL_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, flags=re.IGNORECASE)
    for pattern in (
        r"\b(do\s+not|don't|cannot|can't|can\s+not|unable\s+to|not\s+able\s+to)\s+ship\s+(directly\s+)?(abroad|overseas|internationally|to\s+kazakhstan|to\s+kz)\b",
        r"\b(no|not)\s+(direct\s+)?(overseas|international)\s+shipping\b",
        r"\bonly\s+(ship|deliver|send)\s+(within\s+)?china\b",
        r"\b(domestic|china)\s+(shipping|delivery)\s+only\b",
        r"\bnot\s+support\s+(overseas|international)\s+(shipping|delivery)\b",
        r"\u4e0d\u652f\u6301(\u56fd\u5916|\u6d77\u5916|\u56fd\u9645)",
        r"\u4e0d\u53d1(\u56fd\u5916|\u6d77\u5916|\u54c8\u8428\u514b\u65af\u5766)",
        r"\u4e0d\u80fd\u53d1(\u56fd\u5916|\u6d77\u5916|\u54c8\u8428\u514b\u65af\u5766)",
        r"\u65e0\u6cd5\u53d1\u5230(\u56fd\u5916|\u6d77\u5916|\u54c8\u8428\u514b\u65af\u5766)",
        r"\u53ea\u53d1\u56fd\u5185",
        r"\u53ea\u80fd\u53d1\u56fd\u5185",
        r"\u53ea\u652f\u6301\u56fd\u5185",
    )
)

_DIRECT_SHIPPING_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, flags=re.IGNORECASE)
    for pattern in (
        r"\bship(ping)?\b",
        r"\bdeliver(y)?\b",
        r"\bsend\b",
        r"\bfreight\b",
        r"\btransport\b",
        r"\bdirect(ly)?\b",
        r"\u76f4\u53d1",
        r"\u53d1\u8d27",
        r"\u8fd0\u8f93",
        r"\u7269\u6d41",
        r"\u8fd0\u8d39",
    )
)

_INTERNATIONAL_DESTINATION_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, flags=re.IGNORECASE)
    for pattern in (
        r"\bkazakhstan\b",
        r"\bkazakh\b",
        r"\bkz\b",
        r"\balmaty\b",
        r"\bastana\b",
        r"\babroad\b",
        r"\boverseas\b",
        r"\binternational\b",
        r"\u54c8\u8428\u514b\u65af\u5766",
        r"\u56fd\u5916",
        r"\u6d77\u5916",
        r"\u56fd\u9645",
    )
)

_CHINA_WAREHOUSE_FORWARDER_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, flags=re.IGNORECASE)
    for pattern in (
        r"\bchina\s+(domestic\s+)?warehouse\b",
        r"\bchinese\s+warehouse\b",
        r"\bwarehouse\s+in\s+china\b",
        r"\bchina\s+(domestic\s+)?address\b",
        r"\bdomestic\s+(warehouse|shipping|delivery|freight|logistics)\b",
        r"\bfreight\s+forwarder\b",
        r"\bforwarding\s+agent\b",
        r"\bforwarder\b",
        r"\u4e2d\u56fd\u4ed3",
        r"\u56fd\u5185\u4ed3",
        r"\u4ed3\u5e93",
        r"\u4e2d\u56fd\u5730\u5740",
        r"\u56fd\u5185\u5730\u5740",
        r"\u56fd\u5185\u7269\u6d41",
        r"\u56fd\u5185\u53d1\u8d27",
        r"\u53d1\u5230\u56fd\u5185",
        r"\u8d27\u4ee3",
        r"\u8f6c\u8fd0",
    )
)

_GENERIC_REPLY_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, flags=re.IGNORECASE)
    for pattern in (
        r"(please\s+)?confirm\??",
        r"(please\s+)?advise\??",
        r"(please\s+)?reply\??",
        r"can\s+you\s+confirm\??",
        r"could\s+you\s+confirm\??",
        r"what\s+do\s+you\s+mean\??",
        r"ok\??",
        r"thanks?\??",
    )
)

_NEGATIVE_OR_UNHELPFUL_SUPPLIER_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, flags=re.IGNORECASE)
    for pattern in (
        r"\b(no|not|cannot|can't|can\s+not|unable|don't|do\s+not|refuse|sorry|unavailable|not\s+possible)\b",
        r"\bwe\s+don't\s+know\b",
        r"\bnot\s+sure\b",
        r"\u4e0d\u884c",
        r"\u4e0d\u80fd",
        r"\u4e0d\u652f\u6301",
        r"\u6ca1\u6709",
        r"\u4e0d\u77e5\u9053",
        r"\u62b1\u6b49",
    )
)


def _first_risk_reason(text: str) -> str | None:
    for pattern, reason in _RISK_PATTERNS:
        if pattern.search(text):
            return reason
    return None


def _looks_like_clarification_question(text: str) -> bool:
    if "?" in text or "\uff1f" in text or "\u5417" in text:
        return True
    return any(pattern.search(text) for pattern in _QUESTION_START_PATTERNS)


def _mentions_allowed_procurement_detail(text: str) -> bool:
    return any(pattern.search(text) for pattern in _ALLOWED_DETAIL_PATTERNS)


def _supplier_context_text(
    supplier_reply_text: str | None,
    supplier_messages: list[dict[str, Any]] | None,
) -> str:
    parts = [str(supplier_reply_text or "")]
    for message in supplier_messages or []:
        if isinstance(message, dict):
            parts.append(str(message.get("text") or message.get("message") or ""))
    return _normalize_for_matching(" ".join(parts))


def _normalize_for_matching(text: str | None) -> str:
    normalized = unicodedata.normalize("NFKC", _repair_possible_mojibake(str(text or "")))
    normalized = normalized.casefold()
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def _repair_possible_mojibake(text: str) -> str:
    try:
        repaired = _mojibake_bytes(text).decode("utf-8")
    except UnicodeError:
        return text
    if _cjk_count(repaired) > _cjk_count(text):
        return repaired
    return text


def _mojibake_bytes(text: str) -> bytes:
    buffer = bytearray()
    for char in text:
        try:
            buffer.extend(char.encode("cp1251"))
        except UnicodeEncodeError:
            codepoint = ord(char)
            if 0 <= codepoint <= 255:
                buffer.append(codepoint)
                continue
            raise
    return bytes(buffer)


def _cjk_count(text: str) -> int:
    return sum(1 for char in text if "\u4e00" <= char <= "\u9fff")


def _normalize_for_similarity(text: str | None) -> str:
    normalized = _normalize_for_matching(text)
    normalized = re.sub(r"[^\w\u4e00-\u9fff]+", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def _is_too_similar_to_previous_outgoing(text: str, previous_outgoing_message: str | None) -> bool:
    current = _normalize_for_similarity(text)
    previous = _normalize_for_similarity(previous_outgoing_message)
    if not current or not previous:
        return False
    if current == previous:
        return True
    shorter, longer = sorted((current, previous), key=len)
    if len(shorter) >= 20 and shorter in longer:
        return True
    return difflib.SequenceMatcher(None, current, previous).ratio() >= 0.86


def _supplier_refused_direct_overseas_shipping(context: str) -> bool:
    if not context:
        return False
    return any(pattern.search(context) for pattern in _DIRECT_OVERSEAS_REFUSAL_PATTERNS)


def _asks_rejected_direct_international_shipping(text: str) -> bool:
    normalized = _normalize_for_matching(text)
    return _mentions_direct_shipping(normalized) and _mentions_international_destination(normalized)


def _mentions_china_warehouse_or_forwarder(text: str) -> bool:
    normalized = _normalize_for_matching(text)
    return any(pattern.search(normalized) for pattern in _CHINA_WAREHOUSE_FORWARDER_PATTERNS)


def _is_generic_low_quality_question(text: str) -> bool:
    normalized = _normalize_for_similarity(text)
    if not normalized:
        return True
    words = normalized.split()
    if len(words) <= 3 and not _mentions_allowed_procurement_detail(text):
        return True
    return any(pattern.fullmatch(normalized) for pattern in _GENERIC_REPLY_PATTERNS)


def _supplier_reply_is_negative_or_unhelpful(context: str) -> bool:
    if not context:
        return False
    return any(pattern.search(context) for pattern in _NEGATIVE_OR_UNHELPFUL_SUPPLIER_PATTERNS)


def _adapts_to_supplier_context(text: str) -> bool:
    normalized = _normalize_for_matching(text)
    return (
        _mentions_china_warehouse_or_forwarder(normalized)
        or bool(re.search(r"\b(alternative|other\s+option|instead|can\s+you\s+suggest|what\s+can\s+you)\b", normalized))
        or bool(re.search(r"\b(moq|minimum|price|cost|lead\s+time|production|packaging|weight|dimension|freight)\b", normalized))
    )


def _mentions_direct_shipping(normalized_text: str) -> bool:
    return any(pattern.search(normalized_text) for pattern in _DIRECT_SHIPPING_PATTERNS)


def _mentions_international_destination(normalized_text: str) -> bool:
    return any(pattern.search(normalized_text) for pattern in _INTERNATIONAL_DESTINATION_PATTERNS)


auto_1688_safety_service = Auto1688SafetyService()
