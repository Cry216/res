from __future__ import annotations

import logging

from app.api.access_log_privacy import (
    Auth1688CapabilityAccessLogFilter,
    install_auth_1688_access_log_filter,
    redact_auth_1688_capability_path,
)


def test_auth_capability_path_redaction_preserves_action_and_query_shape() -> None:
    raw = "/auth/1688/sensitive-capability/status?poll=1"
    redacted = redact_auth_1688_capability_path(raw)

    assert redacted == "/auth/1688/<redacted>/status?poll=1"
    assert "sensitive-capability" not in redacted
    assert redact_auth_1688_capability_path("/health") == "/health"


def test_uvicorn_access_filter_redacts_token_before_formatting() -> None:
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "127.0.0.1:1",
            "GET",
            "/auth/1688/secret-value/desktop/websockify",
            "1.1",
            101,
        ),
        exc_info=None,
    )

    assert Auth1688CapabilityAccessLogFilter().filter(record) is True
    assert "secret-value" not in str(record.args)
    assert record.args[2] == "/auth/1688/<redacted>/desktop/websockify"


def test_filter_installation_is_idempotent() -> None:
    logger = logging.getLogger("uvicorn.access")
    before = sum(
        isinstance(item, Auth1688CapabilityAccessLogFilter)
        for item in logger.filters
    )
    install_auth_1688_access_log_filter()
    install_auth_1688_access_log_filter()
    after = sum(
        isinstance(item, Auth1688CapabilityAccessLogFilter)
        for item in logger.filters
    )

    assert after == max(1, before)
