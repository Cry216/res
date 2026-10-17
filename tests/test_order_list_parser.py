"""Parser tests for the 1688 buyer order list HTML.

The real page fixture (tests/fixtures/order_list_sample.html) is captured by
the first dry-run scan on the server; until then the structural tests run on
the synthetic fixture and inline HTML.  Once the real fixture exists, the
fixture test locks the parser onto production DOM automatically.
"""

from __future__ import annotations

from pathlib import Path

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
