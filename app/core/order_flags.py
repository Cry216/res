"""Order automsg feature flags (unpaid 1688 orders + two fixed templates).

Kept additive and separate from app/core/config.py on purpose: the feature
ships dark (enabled=False, dry_run=True) and the chief toggles it purely via
environment variables on the server.  Values are re-read on every call so
tests can monkeypatch the environment cheaply and a process restart picks up
.env.local changes without code changes.
"""

from __future__ import annotations

import re

from dataclasses import dataclass
from os import getenv
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[2]

ORDER_1688_BUYER_ORDER_LIST_URL = (
    "https://air.1688.com/app/ctf-page/trade-order-list/buyer-order-list.html"
    "?tradeStatus=waitbuyerpay"
)

DEFAULT_ORDER_SCAN_INTERVAL_MIN = 20
DEFAULT_ORDER_MSG2_DELAY_MIN = 60
DEFAULT_ORDER_MAX_PER_CYCLE = 6
DEFAULT_ORDER_DAILY_CAP = 30
# Render-wait budget for the order-list scanner: the buyer-order-list SPA
# often paints real rows well past document ready, so the poller needs a
# generous deadline instead of the short page-open timeout.
DEFAULT_ORDER_SCAN_RENDER_WAIT_SECONDS = 45


def _env_bool(name: str, default: bool) -> bool:
    value = getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(getenv(name, str(default)).strip())
    except ValueError:
        return default


@dataclass(frozen=True, slots=True)
class OrderAutomsgFlags:
    enabled: bool
    dry_run: bool
    msg2_delay_min: int
    scan_interval_min: int
    max_per_cycle: int
    daily_cap: int
    initial_backlog_enabled: bool
    quiet_hours: str
    watch_enabled: bool


def get_order_automsg_flags() -> OrderAutomsgFlags:
    return OrderAutomsgFlags(
        enabled=_env_bool("ORDER_AUTOMSG_ENABLED", False),
        dry_run=_env_bool("ORDER_AUTOMSG_DRY_RUN", True),
        msg2_delay_min=max(1, _env_int("ORDER_MSG2_DELAY_MIN", DEFAULT_ORDER_MSG2_DELAY_MIN)),
        scan_interval_min=max(1, _env_int("ORDER_SCAN_INTERVAL_MIN", DEFAULT_ORDER_SCAN_INTERVAL_MIN)),
        max_per_cycle=max(1, _env_int("ORDER_MAX_PER_CYCLE", DEFAULT_ORDER_MAX_PER_CYCLE)),
        daily_cap=max(1, _env_int("ORDER_DAILY_CAP", DEFAULT_ORDER_DAILY_CAP)),
        initial_backlog_enabled=_env_bool("INITIAL_BACKLOG_ENABLED", True),
        quiet_hours=getenv("ORDER_QUIET_HOURS", "").strip(),
        watch_enabled=_env_bool("ORDER_AUTOMSG_WATCH_ENABLED", False),
    )


def get_order_scan_render_wait_seconds() -> int:
    """ORDER_SCAN_RENDER_WAIT_SECONDS: timeout for the order-list render wait.

    Re-read on every call like the other flags, so tests can monkeypatch the
    environment and a process restart picks up .env.local changes.
    """

    return max(1, _env_int("ORDER_SCAN_RENDER_WAIT_SECONDS", DEFAULT_ORDER_SCAN_RENDER_WAIT_SECONDS))


def parse_order_quiet_hours(raw: str | None) -> tuple[int, int] | None:
    """Parse ORDER_QUIET_HOURS as "START-END" local hours (e.g. "23-8").

    Empty or unparsable values mean quiet hours are OFF (the client asked for
    immediate notifications; this is an opt-in mute for Telegram pushes only).
    """

    text = str(raw or "").strip()
    if not text:
        return None
    match = re.fullmatch(r"(\d{1,2})\s*-\s*(\d{1,2})", text)
    if match is None:
        return None
    start, end = int(match.group(1)), int(match.group(2))
    if start > 23 or end > 23 or start == end:
        return None
    return start, end
