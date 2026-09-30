from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

REDACTED = "[REDACTED]"

_AUTH_HEADER_RE = re.compile(
    r"\b(authorization)\s*[:=]\s*(?:bearer|basic)?\s*[^\s,;]+",
    flags=re.IGNORECASE,
)
_COOKIE_HEADER_RE = re.compile(r"\b(cookie|set-cookie)\s*[:=]\s*[^;\n\r]+", flags=re.IGNORECASE)
_PASSWORD_FIELD_RE = re.compile(
    r"\b(password|passwd|pwd|pass|пароль|密码)\s*[:=]\s*([^\s,;]+)",
    flags=re.IGNORECASE,
)
_SECRET_FIELD_RE = re.compile(
    r"\b(token|api[_-]?key|secret|session[_-]?id|sessionid|sid|auth[_-]?token|csrf|xsrf)\s*[:=]\s*([^\s,;]+)",
    flags=re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", flags=re.IGNORECASE)
_LONG_SECRET_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9._~+/=-]{32,}(?![A-Za-z0-9])")
_SMS_HINT_RE = re.compile(
    r"\b(sms|code|код|код\s*подтверждения|验证码|短信)\b\s*[:=]?\s*\d{4,8}",
    flags=re.IGNORECASE,
)
_STANDALONE_SIX_DIGITS_RE = re.compile(r"(?<![\w/.-])\d{6}(?![\w/.-])")
_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE_RE = re.compile(r"(?<!\d)\+?\d[\d\s().-]{7,}\d(?!\d)")

_SENSITIVE_KEYS = {
    "authorization",
    "auth",
    "bearer",
    "cookie",
    "cookies",
    "set-cookie",
    "token",
    "access_token",
    "refresh_token",
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "pwd",
    "session",
    "session_id",
    "sessionid",
    "localstorage",
    "local_storage",
    "sms",
    "sms_code",
    "code",
}


def sanitize_text(value: Any, *, max_length: int | None = 2000) -> str | None:
    if value is None:
        return None

    text = str(value)
    replacements = (
        (_AUTH_HEADER_RE, r"\1: " + REDACTED),
        (_COOKIE_HEADER_RE, r"\1: " + REDACTED),
        (_PASSWORD_FIELD_RE, r"\1=" + REDACTED),
        (_SECRET_FIELD_RE, r"\1=" + REDACTED),
        (_BEARER_RE, "Bearer " + REDACTED),
        (_SMS_HINT_RE, REDACTED),
        (_CARD_RE, REDACTED),
        (_EMAIL_RE, REDACTED),
        (_PHONE_RE, REDACTED),
        (_LONG_SECRET_RE, REDACTED),
        (_STANDALONE_SIX_DIGITS_RE, REDACTED),
    )
    for pattern, replacement in replacements:
        text = pattern.sub(replacement, text)

    if max_length is not None and len(text) > max_length:
        text = text[: max_length - 3].rstrip() + "..."
    return text


def sanitize_metadata(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value

    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if key_text.lower() in _SENSITIVE_KEYS:
                sanitized[key_text] = REDACTED
            else:
                sanitized[key_text] = sanitize_metadata(item)
        return sanitized

    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [sanitize_metadata(item) for item in value]

    return sanitize_text(value)


def sanitize_error(error: Any) -> str | None:
    return sanitize_text(error, max_length=1000)


def metadata_to_json(metadata: Any) -> str | None:
    if metadata is None:
        return None
    try:
        return json.dumps(sanitize_metadata(metadata), ensure_ascii=False, sort_keys=True)
    except TypeError:
        return json.dumps(sanitize_text(metadata), ensure_ascii=False)
