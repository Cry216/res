"""Parser tests for the 1688 buyer order list HTML.

The real page fixture (tests/fixtures/order_list_sample.html) is captured by
the first dry-run scan on the server; until then the structural tests run on
the synthetic fixture and inline HTML.  Once the real fixture exists, the
fixture test locks the parser onto production DOM automatically.

The scanner's render-wait poller (app/browser/order_list_1688) is tested here
too, against scripted fake drivers (no real browser is started).
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.order_list_parser import parse_order_list_html

FIXTURES_DIR = Path(__file__).parent / "fixtures"
REAL_FIXTURE_PATH = FIXTURES_DIR / "order_list_sample.html"
SYNTHETIC_FIXTURE_PATH = FIXTURES_DIR / "order_list_synthetic_sample.html"


def test_synthetic_fixture_structure_and_aria_rows() -> None:
    rows = parse_order_list_html(SYNTHETIC_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert len(rows) == 2

    by_id = {row.order_id: row for row in rows}
    first = by_id["1234567890123456"]
    assert first.product_url == "https://detail.1688.com/offer/700100123.html"
    assert first.shop_url is not None
    assert "shop700100123.1688.com" in first.shop_url
    assert "memberId=cnalichnruolun" in first.shop_url
    assert first.supplier_name == "若伦箱包工厂"
    assert first.supplier_touid == "cnalichnruolun"
    assert first.amount_text == "1234.00"
    assert first.currency == "CNY"
    assert first.status_text == "等待买家付款"
    assert first.source_strategy == "structure"

    second = by_id["9876543210987654"]
    assert second.source_strategy == "aria"
    assert second.status_text == "等待付款"
    assert second.amount_text is None


def test_text_strategy_finds_labelled_order_id() -> None:
    html = (
        "<html><body><div>订单编号：1111222233334444 等待买家付款</div>"
        "<div>￥88.50</div></body></html>"
    )
    rows = parse_order_list_html(html)
    assert len(rows) == 1
    row = rows[0]
    assert row.order_id == "1111222233334444"
    assert row.source_strategy == "text"
    assert row.status_text == "等待买家付款"
    assert row.amount_text is None


def test_dedupe_prefers_richer_structure_row() -> None:
    html = (
        "<html><body>"
        "<div>订单编号：2222333344445555 ￥66.00</div>"
        "<div class='order-card'>"
        "<span>订单编号: 2222333344445555</span>"
        "<a href='https://detail.1688.com/offer/700900.html'>товар</a>"
        "<a href='https://shop1.1688.com/page/window?memberId=cnalichnabc'>seller</a>"
        "<span>等待买家付款</span>"
        "</div>"
        "</body></html>"
    )
    rows = parse_order_list_html(html)
    assert len(rows) == 1
    row = rows[0]
    assert row.product_url == "https://detail.1688.com/offer/700900.html"
    assert row.supplier_touid == "cnalichnabc"
    assert row.status_text == "等待买家付款"
    assert row.source_strategy == "structure"


def test_empty_and_garbage_html_return_empty_list() -> None:
    assert parse_order_list_html(None) == []
    assert parse_order_list_html("") == []
    assert parse_order_list_html("   ") == []
    assert parse_order_list_html("<html><body><div>телефон 13800138000</div></body></html>") == []
    assert parse_order_list_html("<html><body>unclosed") == []


def test_order_ids_outside_length_bounds_are_ignored() -> None:
    html = (
        "<html><body>"
        "<div>订单编号: 12345</div>"
        "<div>订单编号: 999988887777666655554444333322222</div>"
        "<div>контакт 13800138000</div>"
        "</body></html>"
    )
    rows = parse_order_list_html(html)
    assert rows == []


def test_real_fixture_locks_parser_when_present() -> None:
    if not REAL_FIXTURE_PATH.exists():
        pytest.skip("real order-list fixture not captured yet (dry-run on server saves it)")
    rows = parse_order_list_html(REAL_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert len(rows) >= 1
    for row in rows:
        assert row.order_id
        assert len(row.order_id) >= 10


# --- Render-wait poller tests (app/browser/order_list_1688) -----------------

_SKELETON_PAGE_TEXT = "已买到的货品 首页 会员 消息 购物车 买家中心 скелет страницы без заказов "


def _skeleton_text() -> str:
    """A >2000-char SPA shell: correct title, but no real order-list markers."""

    return _SKELETON_PAGE_TEXT * 60


class _FakeBody:
    def __init__(self, text: str) -> None:
        self.text = text


class _ScriptedDriver:
    """Fake UC driver: body text follows a per-poll script of pages."""

    def __init__(self, pages: list[str]) -> None:
        self._pages = list(pages)
        self.body_reads = 0
        self.current_url = (
            "https://air.1688.com/app/ctf-page/trade-order-list/"
            "buyer-order-list.html?tradeStatus=waitbuyerpay"
        )
        self.page_source = ""

    def execute_script(self, script: str) -> str:
        if "document.readyState" in script:
            return "complete"
        return ""  # login-UI body-text script: empty page, no login markers

    def find_element(self, by: str, selector: str) -> _FakeBody:
        index = min(self.body_reads, len(self._pages) - 1)
        self.body_reads += 1
        return _FakeBody(self._pages[index])

    def get(self, url: str) -> None:
        self.current_url = url

    def save_screenshot(self, path: str) -> bool:
        return True

    def quit(self) -> None:
        return None


def test_looks_like_rendered_order_list_marker_matrix() -> None:
    from app.browser.order_list_1688 import _looks_like_rendered_order_list

    assert _looks_like_rendered_order_list(_skeleton_text()) is False  # long shell
    assert _looks_like_rendered_order_list("订单号 1234567890123456") is True
    assert _looks_like_rendered_order_list("等待付款") is True
    assert _looks_like_rendered_order_list("等待发货") is True
    assert _looks_like_rendered_order_list("Не оплачено") is True
    assert _looks_like_rendered_order_list("123456789012345") is True  # 15 digits
    assert _looks_like_rendered_order_list("12345678901234") is False  # 14 digits
    assert _looks_like_rendered_order_list("") is False


def test_poller_skeleton_without_markers_waits_full_timeout() -> None:
    from app.browser.order_list_1688 import _poll_until_ready

    skeleton = _skeleton_text()
    assert len(skeleton) > 2000  # the removed len>2000 loophole would pass this
    driver = _ScriptedDriver([skeleton])

    started = time.monotonic()
    length, marker = _poll_until_ready(driver, timeout_seconds=1.2, visible_debug=False)
    elapsed = time.monotonic() - started

    assert marker == ""  # no readiness without a real-list marker
    assert length == len(skeleton)
    assert driver.body_reads >= 2  # polled repeatedly, not a one-shot pass
    assert elapsed >= 1.0  # waited the whole budget instead of early "ready"


def test_poller_returns_ready_when_marker_appears_on_third_poll() -> None:
    from app.browser.order_list_1688 import _poll_until_ready

    skeleton = _skeleton_text()
    ready_text = skeleton + "订单号 1234567890123456 等待买家付款"
    driver = _ScriptedDriver([skeleton, skeleton, ready_text])

    started = time.monotonic()
    length, marker = _poll_until_ready(driver, timeout_seconds=5.0, visible_debug=False)
    elapsed = time.monotonic() - started

    assert marker != "" and marker in ready_text
    assert length == len(ready_text)
    assert driver.body_reads == 4  # 3 polls to the marker + 1 settle poll (no growth)
    assert elapsed < 5.0  # returned before the timeout


def test_poller_settles_two_extra_polls_while_text_grows() -> None:
    from app.browser.order_list_1688 import _poll_until_ready

    skeleton = _skeleton_text()
    page_a = skeleton + "订单号 1111222233334444"
    page_b = page_a + " 等待买家付款 第一行"
    page_c = page_b + " 第二行 2222333344445555"
    driver = _ScriptedDriver([skeleton, skeleton, page_a, page_b, page_c])

    length, marker = _poll_until_ready(driver, timeout_seconds=10.0, visible_debug=False)

    assert marker != ""
    assert driver.body_reads == 5  # marker poll + 2 extra settle polls (growing)
    assert length == len(page_c)


def test_sync_read_timeout_returns_not_loaded_without_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skeleton-only page after the render timeout: honest result, no "ok"."""

    from app.browser import hello_1688, order_list_1688

    skeleton = _skeleton_text()
    driver = _ScriptedDriver([skeleton])
    driver.page_source = f"<html><body>{skeleton}</body></html>"

    startup = SimpleNamespace(failure=None, driver=driver)
    monkeypatch.setattr(
        hello_1688, "_start_uc_driver_with_startup_retry", lambda *args, **kwargs: startup
    )
    monkeypatch.setattr(order_list_1688, "ORDER_LIST_DIAGNOSTICS_DIR", tmp_path / "diag")
    monkeypatch.setenv("ORDER_SCAN_RENDER_WAIT_SECONDS", "1")

    result = order_list_1688._sync_read_1688_order_list(
        profile_dir=str(tmp_path / "profile"),
        open_timeout_seconds=60.0,
        visible_debug_override=False,
    )

    assert result.success is False
    assert result.final_result == "order_list_not_loaded"  # honest: no "ok"
    assert result.html == ""


def test_order_scan_render_wait_seconds_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import order_flags

    monkeypatch.delenv("ORDER_SCAN_RENDER_WAIT_SECONDS", raising=False)
    assert order_flags.DEFAULT_ORDER_SCAN_RENDER_WAIT_SECONDS == 45
    assert order_flags.get_order_scan_render_wait_seconds() == 45

    monkeypatch.setenv("ORDER_SCAN_RENDER_WAIT_SECONDS", "90")
    assert order_flags.get_order_scan_render_wait_seconds() == 90

    monkeypatch.setenv("ORDER_SCAN_RENDER_WAIT_SECONDS", "abc")
    assert order_flags.get_order_scan_render_wait_seconds() == 45

    monkeypatch.setenv("ORDER_SCAN_RENDER_WAIT_SECONDS", "0")
    assert order_flags.get_order_scan_render_wait_seconds() == 1
