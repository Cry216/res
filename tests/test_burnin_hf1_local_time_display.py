"""burn-in-hf1 defect 1: client/operator-facing times render in server-local zone.

Guarantees under test:
- the shared display converter treats naive datetimes as UTC (what SQLite
  hands back from UTC-stored columns) and converts them to the server-local
  clock — the same convention the 22:00-08:00 quiet hours use;
- aware datetimes convert identically (parity for future engines that
  return tz-aware values);
- the /my buyer status line, the /watch_1688_status operator line and the
  short/full datetime helpers render the converted (not the raw UTC) value;
- storage-layer values are never rewritten (converter returns a new value,
  input stays naive/unchanged).
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.bot import negotiation_1688
from app.services.watch_1688_reply_service import format_watch_1688_status, local_display_datetime

ALMATY_TZ = "Asia/Almaty"
UTC_0832 = datetime(2026, 10, 4, 8, 32, tzinfo=timezone.utc)
NAIVE_UTC_0832 = datetime(2026, 10, 4, 8, 32)


@pytest.fixture
def almaty_host_tz(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("tzset unavailable on this platform")
    old_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", ALMATY_TZ)
    time.tzset()
    yield
    if old_tz is None:
        monkeypatch.delenv("TZ", raising=False)
    else:
        monkeypatch.setenv("TZ", old_tz)
    time.tzset()


def test_naive_utc_converts_to_plus05_server_local(almaty_host_tz) -> None:
    local = local_display_datetime(NAIVE_UTC_0832)
    assert local.utcoffset() == timedelta(hours=5)
    assert (local.hour, local.minute) == (13, 32)


def test_aware_utc_converts_identically(almaty_host_tz) -> None:
    local = local_display_datetime(UTC_0832)
    assert local.utcoffset() == timedelta(hours=5)
    assert (local.hour, local.minute) == (13, 32)


def test_converter_never_mutates_its_input() -> None:
    value = NAIVE_UTC_0832
    local_display_datetime(value)
    assert value.tzinfo is None
    assert (value.hour, value.minute) == (8, 32)


def test_buyer_last_checked_text_renders_plus05(almaty_host_tz) -> None:
    # the reported defect: real local check time 13:32 was printed as 08:32
    assert negotiation_1688._buyer_last_checked_text(NAIVE_UTC_0832) == "13:32"
    assert negotiation_1688._buyer_last_checked_text(UTC_0832) == "13:32"
    assert negotiation_1688._buyer_last_checked_text(None) == "ещё не проверял"


def test_buyer_status_line_shows_local_time(almaty_host_tz) -> None:
    watch = SimpleNamespace(task_id=6, task=None, last_checked_at=NAIVE_UTC_0832, last_error_key=None)
    text = negotiation_1688.format_buyer_status([watch], auto_task_ids=set())
    assert "последняя проверка: 13:32" in text
    assert "последняя проверка: 08:32" not in text


def test_datetime_short_text_renders_plus05(almaty_host_tz) -> None:
    assert negotiation_1688._datetime_short_text(NAIVE_UTC_0832) == "2026-10-04 13:32"
    assert negotiation_1688._datetime_text(NAIVE_UTC_0832) == "2026-10-04T13:32:00+05:00"


def test_watch_1688_status_renders_local_time(almaty_host_tz) -> None:
    watch = SimpleNamespace(task_id=7, task=None, last_checked_at=NAIVE_UTC_0832, last_error_key=None)
    text = format_watch_1688_status([watch])
    assert "Последняя проверка: 2026-10-04 13:32" in text
    assert "08:32" not in text


def test_non_datetime_values_pass_through_untouched() -> None:
    assert local_display_datetime(None) is None
    assert local_display_datetime("2026-10-04 08:32") == "2026-10-04 08:32"


def test_format_buyer_status_smoke_via_handler_service_shim(almaty_host_tz) -> None:
    # format_negotiation_list path ("Обновлено:") uses the same converter
    task = SimpleNamespace(
        task_id=6,
        status="sent",
        product_url="https://detail.1688.com/offer/1.html",
        supplier_chat_url="",
        sent_message_zh="你好",
        last_error=None,
        updated_at=NAIVE_UTC_0832,
    )
    text = negotiation_1688.format_negotiation_list([task])
    assert "Обновлено: 2026-10-04 13:32" in text


def test_asyncio_run_compatibility(almaty_host_tz) -> None:
    async def run() -> str:
        return negotiation_1688._buyer_last_checked_text(NAIVE_UTC_0832)

    assert asyncio.run(run()) == "13:32"
