from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any


logger = logging.getLogger("negotiator.telemetry")

_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(cookie|cookies|authorization|x-csrf-token|token)=([^;\s]+)", re.IGNORECASE),
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]+", re.IGNORECASE),
)


def sanitize_for_log(value: object) -> str:
    text = str(value)
    for pattern in _SENSITIVE_PATTERNS:
        text = pattern.sub(lambda match: f"{match.group(1)}=<redacted>", text)
    return text[:1_000]


async def capture_exception(
    exc: BaseException,
    *,
    event: str,
    telegram_id: int | None = None,
    extra: Mapping[str, Any] | None = None,
) -> None:
    safe_extra = {
        key: sanitize_for_log(value)
        for key, value in (extra or {}).items()
        if key.lower() not in {"cookie", "cookies", "authorization", "password"}
    }
    logger.error(
        "%s telegram_id=%s error_type=%s error=%s extra=%s",
        event,
        telegram_id,
        exc.__class__.__name__,
        sanitize_for_log(exc),
        safe_extra,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
