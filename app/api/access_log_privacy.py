from __future__ import annotations

import logging
import re
from typing import Any


_AUTH_1688_CAPABILITY_PATH = re.compile(
    r"(?i)(/auth/1688/)[^/?\s]+"
)
_FILTER_MARKER = "_techno1688_auth_capability_filter"


class Auth1688CapabilityAccessLogFilter(logging.Filter):
    """Redact the one-time 1688 capability from Uvicorn access records."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) < 3:
            return True
        mutable = list(args)
        mutable[2] = redact_auth_1688_capability_path(mutable[2])
        record.args = tuple(mutable)
        return True


def install_auth_1688_access_log_filter() -> None:
    logger = logging.getLogger("uvicorn.access")
    if any(bool(getattr(item, _FILTER_MARKER, False)) for item in logger.filters):
        return
    item = Auth1688CapabilityAccessLogFilter()
    setattr(item, _FILTER_MARKER, True)
    logger.addFilter(item)


def redact_auth_1688_capability_path(value: Any) -> str:
    return _AUTH_1688_CAPABILITY_PATH.sub(
        r"\1<redacted>",
        str(value or ""),
        count=1,
    )
