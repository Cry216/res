"""Parser tests for the 1688 buyer order list HTML.

The real page fixture (tests/fixtures/order_list_sample.html) is captured by
the first dry-run scan on the server; until then the structural tests run on
the synthetic fixture and inline HTML.  Once the real fixture exists, the
fixture test locks the parser onto production DOM automatically.

The scanner (app/browser/order_list_1688) is tested here too against fake
UC drivers that emulate execute_script for the deep-DOM scripts (deep-text /
deep-html / deep-find / deep-click markers): the production page renders
entirely inside shadow roots, so every read/click goes through those scripts
and no real browser is started.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.order_flags import ORDER_1688_BUYER_ORDER_LIST_URL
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
    assert first.shop_name == "若伦箱包工厂"
    assert first.supplier_name == "若伦箱包工厂"
    assert first.supplier_touid == "cnalichnruolun"
    assert first.chat_url is None  # no chat href in the synthetic supplier cell
    assert first.amount_text == "1234.00"
    assert first.currency == "CNY"
    assert first.status_text == "等待买家付款"
    assert first.source_strategy == "structure"

    second = by_id["9876543210987654"]
    assert second.source_strategy == "aria"
    assert second.status_text == "等待付款"
    assert second.amount_text is None
    assert second.chat_url is None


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


def test_structure_strategy_extracts_chat_url_from_touid_href() -> None:
    """The supplier cell's chat icon/name-link href becomes row.chat_url."""

    html = (
        "<html><body><div class='order-card'>"
        "<span>订单编号: 421122334455667788 等待买家付款</span>"
        "<a href='https://detail.1688.com/offer/700777.html'>товар</a>"
        "<a href='https://shop700777.1688.com/page/window?memberId=cnalichnshop'"
        "   title='МагазинSeven'>МагазинSeven</a>"
        "<a href='https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html"
        "?touid=cnalichnshop&amp;scene=order' aria-label='若伦箱包工厂'>若伦箱包工厂</a>"
        "</div></body></html>"
    )
    rows = parse_order_list_html(html)
    assert len(rows) == 1
    row = rows[0]
    # offerId appended from the row's product offer link (watcher identity).
    assert row.chat_url == (
        "https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html"
        "?touid=cnalichnshop&scene=order&offerId=700777"
    )
    assert row.supplier_touid == "cnalichnshop"
    assert row.supplier_name == "若伦箱包工厂"  # the chat name-link is the display name
    assert row.shop_url is not None
    assert "shop700777.1688.com" in row.shop_url
    assert row.shop_name == "МагазинSeven"


def test_member_id_href_is_chat_only_off_shop_host() -> None:
    shop_host = (
        "<html><body><div class='order-card'>"
        "<span>订单编号: 421122334455667788 等待买家付款</span>"
        "<a href='https://detail.1688.com/offer/700777.html'>товар</a>"
        "<a href='https://shop123.1688.com/page/window?memberId=cnabc'>магазин</a>"
        "</div></body></html>"
    )
    row = parse_order_list_html(shop_host)[0]
    assert row.chat_url is None
    assert row.shop_url is not None and "shop123.1688.com" in row.shop_url
    assert row.supplier_touid == "cnabc"

    air_host = shop_host.replace(
        "https://shop123.1688.com/page/window?memberId=cnabc",
        "https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html?memberId=cnabc",
    )
    row = parse_order_list_html(air_host)[0]
    assert row.chat_url is not None and "def_cbu_web_im" in row.chat_url
    assert row.supplier_touid == "cnabc"


def test_chat_href_ranking_prefers_im_route_over_touid_only_anchor() -> None:
    html = (
        "<html><body><div class='order-card'>"
        "<span>订单编号: 421122334455667788 等待买家付款</span>"
        "<a href='https://detail.1688.com/offer/700777.html'>товар</a>"
        "<a href='https://air.1688.com/some-page?touid=cnfirst'>первый</a>"
        "<a href='//air.1688.com/app/ctf-page/def_cbu_web_im/index.html?touid=cnbest'"
        "   aria-label='若伦箱包工厂'>若伦箱包工厂</a>"
        "</div></body></html>"
    )
    row = parse_order_list_html(html)[0]
    assert row.chat_url == (
        "https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html?touid=cnbest&offerId=700777"
    )
    assert row.supplier_touid == "cnbest"


def test_structure_chat_url_keeps_existing_offer_id_param() -> None:
    """A chat href that already pins an offerId is never rewritten."""

    html = (
        "<html><body><div class='order-card'>"
        "<span>订单编号: 421122334455667788 等待买家付款</span>"
        "<a href='https://detail.1688.com/offer/700777.html'>товар</a>"
        "<a href='https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html"
        "?touid=cnalichnshop&offerId=700999' aria-label='若伦箱包工厂'>若伦箱包工厂</a>"
        "</div></body></html>"
    )
    row = parse_order_list_html(html)[0]
    assert row.chat_url == (
        "https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html"
        "?touid=cnalichnshop&offerId=700999"
    )


def test_shadow_chat_url_gains_offer_id_from_row_product_url() -> None:
    """The nick-built chat_url pins &offerId of the row's product offer."""

    html = (
        "<html><body>"
        "<template data-shadow-root='order-item'>"
        "<span class='order-id'><copy-to-clipboard text='1111222233334444004'>"
        "订单编号 1111222233334444004</copy-to-clipboard></span>"
        "</template>"
        "<template data-shadow-root='order-item-seller-info'>"
        "<wang-wang nick='nicefactory' orderid='1111222233334444004'></wang-wang>"
        "<a class='product-name' href='https://detail.1688.com/offer/700777.html'>товар</a>"
        "</template>"
        "</body></html>"
    )
    row = parse_order_list_html(html)[0]
    assert row.product_url == "https://detail.1688.com/offer/700777.html"
    assert row.chat_url == (
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/index.html"
        "?touid=cnalichnnicefactory&offerId=700777"
    )


def test_chat_url_with_offer_id_helper_is_idempotent_and_conservative() -> None:
    """Append once, never duplicate, never invent an offer id."""

    from app.services.order_list_parser import chat_url_with_offer_id

    chat = "https://air.1688.com/app/x/def_cbu_web_im/index.html?touid=cnalichnabc"
    product = "https://detail.1688.com/offer/700777.html"
    once = chat_url_with_offer_id(chat, product)
    assert once == chat + "&offerId=700777"
    assert chat_url_with_offer_id(once, product) == once  # idempotent

    # A chat URL that already pins an offerId stays byte-identical.
    pinned = "https://air.1688.com/app/x/def_cbu_web_im/index.html?offerId=700999&touid=cn"
    assert chat_url_with_offer_id(pinned, product) == pinned

    # No offer in product_url -> unchanged; empty chat_url stays as-is.
    assert chat_url_with_offer_id(chat, "https://detail.1688.com/category/x.html") == chat
    assert chat_url_with_offer_id(None, product) is None
    assert chat_url_with_offer_id("", product) == ""

    # Query-form product URLs (offerId=...) also yield the offer id.
    assert chat_url_with_offer_id(
        chat, "https://detail.1688.com/item.htm?offerId=700777"
    ) == chat + "&offerId=700777"


def test_real_fixture_locks_parser_when_present() -> None:
    """Production deep-DOM dump: 7 unpaid rows, each with nick + chat_url."""

    if not REAL_FIXTURE_PATH.exists():
        pytest.skip("real order-list fixture not captured yet (dry-run on server saves it)")
    rows = parse_order_list_html(REAL_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert len(rows) == 7
    assert {row.source_strategy for row in rows} == {"shadow_row_span"}

    # 7 unique order ids, 7 nicks (wang-wang -> touid), 7 chat urls, and the
    # RU unpaid status text on every row.
    by_id = {row.order_id: row for row in rows}
    assert len(by_id) == 7
    touids = {row.supplier_touid for row in rows}
    assert len(touids) == 7
    assert all(touid and touid.startswith("cnalichn") for touid in touids)
    assert all(row.chat_url for row in rows)
    assert all(row.status_text == "Неоплачено" for row in rows)

    # chat_url is built from the nick: touid = cnalichn + URL-encoded nick,
    # plus &offerId=<offer of the row's product_url> for the reply watcher.
    # The ASCII-nick row locks the live-chat-confirmed form; the Chinese-nick
    # row locks the percent-encoding.
    ascii_row = by_id["5127874993035054206"]
    assert ascii_row.supplier_touid == "cnalichnyifankezhiyi"
    assert ascii_row.chat_url == (
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/index.html"
        "?touid=cnalichnyifankezhiyi&offerId=651882345790"
    )
    chinese_row = by_id["5127368871034009014"]
    assert chinese_row.supplier_touid == "cnalichn兢辉辅料"
    assert chinese_row.chat_url == (
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/index.html"
        "?touid=cnalichn%E5%85%A2%E8%BE%89%E8%BE%85%E6%96%99&offerId=1074809939849"
    )
    assert chinese_row.amount_text == "69.40"
    assert chinese_row.currency == "CNY"
    assert chinese_row.product_url == "https://detail.1688.com/offer/1074809939849.html"
    assert chinese_row.shop_url is not None
    assert "shop3539911j319e2.1688.com" in chinese_row.shop_url
    assert len(chinese_row.product_titles) == 2


def test_shadow_row_span_keeps_rows_with_other_statuses_marked() -> None:
    """Rows whose status is not unpaid stay in the result, status marked.

    Filtering unpaid rows is the service's job, never the parser's.
    """

    html = (
        "<html><body>"
        "<template data-shadow-root='order-item'>"
        "<span class='order-id'><copy-to-clipboard text='1111222233334444001'>"
        "订单编号 1111222233334444001</copy-to-clipboard></span>"
        "</template>"
        "<template data-shadow-root='order-item-status'>"
        "<div class='order-status waitbuyerpay'>等待买家付款</div>"
        "</template>"
        "<template data-shadow-root='order-item'>"
        "<span class='order-id'><copy-to-clipboard text='1111222233334444002'>"
        "订单编号 1111222233334444002</copy-to-clipboard></span>"
        "</template>"
        "<template data-shadow-root='order-item-status'>"
        "<div class='order-status waitsellersend'>等待卖家发货</div>"
        "</template>"
        "</body></html>"
    )
    rows = parse_order_list_html(html)
    assert len(rows) == 2
    by_id = {row.order_id: row for row in rows}
    assert by_id["1111222233334444001"].status_text == "等待买家付款"
    assert by_id["1111222233334444002"].status_text == "等待卖家发货"


def test_shadow_row_span_row_wins_over_plain_dom_row() -> None:
    """The shadow span row (nick -> chat_url) beats a same-id plain-DOM row."""

    shadow = (
        "<template data-shadow-root='order-item'>"
        "<span class='order-id'><copy-to-clipboard text='1111222233334444003'>"
        "订单编号 1111222233334444003</copy-to-clipboard></span>"
        "</template>"
        "<template data-shadow-root='order-item-seller-info'>"
        "<wang-wang nick='nicefactory' orderid='1111222233334444003'></wang-wang>"
        "</template>"
    )
    plain = (
        "<div class='order-card'>"
        "<span>订单编号: 1111222233334444003 等待买家付款</span>"
        "<a href='https://detail.1688.com/offer/700777.html'>товар</a>"
        "</div>"
    )
    rows = parse_order_list_html(shadow + plain)
    assert len(rows) == 1
    assert rows[0].source_strategy == "shadow_row_span"
    assert rows[0].chat_url == (
        "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/index.html"
        "?touid=cnalichnnicefactory"
    )


# --- Deep-DOM scanner tests (app/browser/order_list_1688) --------------------

_SKELETON_PAGE_TEXT = "已买到的货品 首页 会员 消息 购物车 买家中心 скелет страницы без заказов "

# A rendered unpaid row with the full supplier cell: chat href on the icon.
DEEP_HTML_OK = (
    "<html><body>"
    "<div class='order-card'><span>订单编号: 512736871034009014</span>"
    "<a href='https://detail.1688.com/offer/700321.html'>товар</a>"
    "<a href='https://shop700321.1688.com/page/window?memberId=cnalichnabc'>若伦箱包工厂</a>"
    "<a aria-label='若伦箱包工厂'"
    " href='https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html?touid=cnalichnabc'>"
    "若伦箱包工厂</a>"
    "<span>等待买家付款</span></div>"
    "</body></html>"
)

# Same row but the chat icon carries no href -> the click fallback must run.
DEEP_HTML_NO_CHAT_HREF = (
    "<html><body>"
    "<div class='order-card'><span>订单编号: 512736871034009014</span>"
    "<a href='https://detail.1688.com/offer/700321.html'>товар</a>"
    "<a href='https://shop700321.1688.com/page/window?memberId=cnalichnabc'>若伦箱包工厂</a>"
    "<span>等待买家付款</span></div>"
    "</body></html>"
)

FALLBACK_CHAT_URL = "https://air.1688.com/app/ctf-page/def_cbu_web_im/index.html?touid=cnalichnxyz"


def _skeleton_text() -> str:
    """A >2000-char SPA shell: no unpaid-row markers anywhere."""

    return _SKELETON_PAGE_TEXT * 60


def _ready_text() -> str:
    """Skeleton + a rendered unpaid row (order id + per-row status)."""

    return _skeleton_text() + "订单编号: 512736871034009014 等待买家付款"


class _FakeSwitchTo:
    def __init__(self, driver: "_ScriptedDriver") -> None:
        self._driver = driver

    def window(self, handle: str) -> None:
        self._driver._current_handle = handle
        self._driver.current_url = self._driver._handle_urls.get(handle, "")


class _ScriptedDriver:
    """Fake UC driver: execute_script dispatches on the deep-script markers."""

    def __init__(
        self,
        deep_pages: list[str],
        *,
        deep_html_value: str = "",
        shadow_root_count: int = 0,
        iframe_count: int = 0,
    ) -> None:
        self._deep_pages = list(deep_pages)
        self.deep_reads = 0
        self.deep_html_value = deep_html_value
        self.shadow_root_count = shadow_root_count
        self.iframe_count = iframe_count
        self.current_url = ORDER_1688_BUYER_ORDER_LIST_URL
        self.navigated_urls: list[str] = []
        self.click_calls: list[str] = []
        self.click_outcomes: list[dict[str, Any]] = []
        self.click_side_effect: Any = None
        self.page_source = ""
        self.window_handles = ["main"]
        self._handle_urls: dict[str, str] = {"main": ORDER_1688_BUYER_ORDER_LIST_URL}
        self._current_handle = "main"
        self.closed_handles: list[str] = []
        self.switch_to = _FakeSwitchTo(self)

    # -- script surface ------------------------------------------------------
    def execute_script(self, script: str, *args: Any) -> Any:
        if "deep-text-v1" in script:
            index = min(self.deep_reads, len(self._deep_pages) - 1)
            self.deep_reads += 1
            return {
                "text": self._deep_pages[index],
                "shadow_root_count": self.shadow_root_count,
                "iframe_count": self.iframe_count,
            }
        if "deep-html-v1" in script:
            return {
                "html": self.deep_html_value,
                "shadow_root_count": self.shadow_root_count,
                "iframe_count": self.iframe_count,
            }
        if "deep-click-v1" in script:
            needle = str(args[0]) if args else ""
            self.click_calls.append(needle)
            if self.click_side_effect is not None:
                self.click_side_effect(needle)
            if self.click_outcomes:
                outcome = self.click_outcomes.pop(0)
                self.click_outcomes.append(outcome)  # repeat the last outcome
                return outcome
            return {"clicked": False, "reason": "not_found"}
        if "document.readyState" in script:
            return "complete"
        return ""  # login-UI body-text script: no login markers

    # -- navigation / window surface -----------------------------------------
    def get(self, url: str) -> None:
        self.navigated_urls.append(url)
        self.current_url = url
        self._handle_urls[self._current_handle] = url

    @property
    def current_window_handle(self) -> str:
        return self._current_handle

    def save_screenshot(self, path: str) -> bool:
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\n")  # real driver writes the file
        return True

    def quit(self) -> None:
        return None


class _ChatTabFallbackDriver(_ScriptedDriver):
    """Clicking the supplier name opens a new tab whose URL is the chat page."""

    def __init__(
        self,
        deep_pages: list[str],
        *,
        deep_html_value: str,
        ready_page: str,
        supplier_needle: str,
        chat_url: str,
    ) -> None:
        super().__init__(deep_pages, deep_html_value=deep_html_value)
        self._ready_page = ready_page
        self._supplier_needle = supplier_needle
        self._chat_url = chat_url
        self._opened_tabs = 0

    def execute_script(self, script: str, *args: Any) -> Any:
        if "deep-click-v1" in script:
            needle = str(args[0]) if args else ""
            self.click_calls.append(needle)
            if needle == "Ожидает оплаты":
                self._deep_pages.append(self._ready_page)  # tab click renders rows
                return {"clicked": True, "text": needle}
            if needle == self._supplier_needle:
                self._opened_tabs += 1
                handle = f"chat-tab-{self._opened_tabs}"
                self.window_handles.append(handle)
                self._handle_urls[handle] = self._chat_url
                return {"clicked": True, "text": needle}
            return {"clicked": False, "reason": "not_found"}
        return super().execute_script(script, *args)

    def close(self) -> None:
        self.closed_handles.append(self._current_handle)
        self.window_handles.remove(self._current_handle)
        self._current_handle = self.window_handles[0]
        self.current_url = self._handle_urls.get(self._current_handle, "")


def _patch_scanner_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, driver: Any
) -> None:
    from app.browser import hello_1688, order_list_1688

    startup = SimpleNamespace(failure=None, driver=driver)
    monkeypatch.setattr(
        hello_1688, "_start_uc_driver_with_startup_retry", lambda *args, **kwargs: startup
    )
    monkeypatch.setattr(order_list_1688, "ORDER_LIST_DIAGNOSTICS_DIR", tmp_path / "diag")


# -- deep wrappers -------------------------------------------------------------


def test_deep_text_and_deep_html_collect_shadow_content() -> None:
    from app.browser.order_list_1688 import deep_html, deep_text

    driver = _ScriptedDriver(
        ["теневой текст из shadowRoot"],
        deep_html_value="<template data-shadow-root='buyer-workbench'>inner</template>",
        shadow_root_count=910,
        iframe_count=2,
    )

    assert deep_text(driver) == "теневой текст из shadowRoot"
    assert deep_html(driver) == "<template data-shadow-root='buyer-workbench'>inner</template>"
    assert driver.deep_reads == 1


def test_deep_text_fails_soft_on_broken_driver() -> None:
    from app.browser.order_list_1688 import deep_text

    class _BrokenDriver:
        def execute_script(self, script: str, *args: Any) -> Any:
            raise RuntimeError("dead window")

    assert deep_text(_BrokenDriver()) == ""
    assert deep_text(None) == ""


def test_deep_find_rows_returns_candidates() -> None:
    from app.browser.order_list_1688 import deep_find_rows

    class _FindDriver:
        def execute_script(self, script: str, *args: Any) -> Any:
            assert "deep-find-v1" in script
            assert args[0] == "Ожидает оплаты"
            return [{"tag": "a", "cls": "tab", "text": "Ожидает оплаты 7", "len": 16}]

    hits = deep_find_rows(_FindDriver(), "Ожидает оплаты", limit=5)
    assert hits == [{"tag": "a", "cls": "tab", "text": "Ожидает оплаты 7", "len": 16}]


def test_deep_click_by_text_returns_outcome_and_never_raises() -> None:
    from app.browser.order_list_1688 import deep_click_by_text

    driver = _ScriptedDriver([""])
    driver.click_outcomes = [{"clicked": True, "text": "Ожидает оплаты 7"}]
    assert deep_click_by_text(driver, "Ожидает оплаты") == {
        "clicked": True,
        "text": "Ожидает оплаты 7",
    }

    class _BrokenDriver:
        def execute_script(self, script: str, *args: Any) -> Any:
            raise RuntimeError("no such window")

    outcome = deep_click_by_text(_BrokenDriver(), "Ожидает оплаты")
    assert outcome["clicked"] is False
    assert outcome["reason"] == "script_failed"


# -- unpaid-row readiness ------------------------------------------------------


def test_deep_text_shows_unpaid_rows_matrix() -> None:
    from app.browser.order_list_1688 import _deep_text_shows_unpaid_rows

    assert _deep_text_shows_unpaid_rows(_skeleton_text()) is False  # long shell
    # Tab-bar wording alone is NOT readiness (present on every tab).
    assert _deep_text_shows_unpaid_rows("Ожидает оплаты 7 等待付款 0 等待发货 3") is False
    assert _deep_text_shows_unpaid_rows("订单编号 1234567890123456 等待买家付款") is True
    assert _deep_text_shows_unpaid_rows("Неоплачено") is True
    assert _deep_text_shows_unpaid_rows("Не оплачено") is True
    assert _deep_text_shows_unpaid_rows("Waiting for buyer payment") is True
    assert _deep_text_shows_unpaid_rows("") is False


def test_poller_skeleton_without_markers_waits_full_timeout() -> None:
    from app.browser.order_list_1688 import _poll_until_ready

    skeleton = _skeleton_text()
    assert len(skeleton) > 2000
    driver = _ScriptedDriver([skeleton])

    started = time.monotonic()
    deep, marker = _poll_until_ready(driver, timeout_seconds=1.2, visible_debug=False)
    elapsed = time.monotonic() - started

    assert marker == ""  # no readiness without a real unpaid-row marker
    assert len(deep.text) == len(skeleton)
    assert driver.deep_reads >= 2  # polled repeatedly, not a one-shot pass
    assert elapsed >= 1.0  # waited the whole budget instead of early "ready"


def test_poller_returns_ready_when_unpaid_rows_appear_on_third_poll() -> None:
    from app.browser.order_list_1688 import _poll_until_ready

    skeleton = _skeleton_text()
    ready = _ready_text()
    driver = _ScriptedDriver([skeleton, skeleton, ready])

    started = time.monotonic()
    deep, marker = _poll_until_ready(driver, timeout_seconds=5.0, visible_debug=False)
    elapsed = time.monotonic() - started

    assert marker == "等待买家付款" and marker in ready
    assert len(deep.text) == len(ready)
    assert driver.deep_reads == 4  # 3 polls to the marker + 1 settle poll (no growth)
    assert elapsed < 5.0  # returned before the timeout


def test_poller_settles_two_extra_polls_while_text_grows() -> None:
    from app.browser.order_list_1688 import _poll_until_ready

    skeleton = _skeleton_text()
    page_a = skeleton + "等待买家付款"
    page_b = page_a + " 订单编号: 512736871034009014"
    page_c = page_b + " 第一行详情"
    driver = _ScriptedDriver([skeleton, skeleton, page_a, page_b, page_c])

    deep, marker = _poll_until_ready(driver, timeout_seconds=10.0, visible_debug=False)

    assert marker == "等待买家付款"
    assert driver.deep_reads == 5  # marker poll + 2 extra settle polls (growing)
    assert len(deep.text) == len(page_c)


# -- full scanner flow ----------------------------------------------------------


def test_sync_read_skips_click_when_deep_text_already_shows_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """already_loaded: unpaid rows visible at open -> no tab click, straight to parse."""

    from app.browser import order_list_1688

    ready = _ready_text()
    driver = _ScriptedDriver(
        [ready],
        deep_html_value=DEEP_HTML_OK,
        shadow_root_count=910,
    )

    _patch_scanner_startup(monkeypatch, tmp_path, driver)
    monkeypatch.setenv("ORDER_SCAN_RENDER_WAIT_SECONDS", "2")

    result = order_list_1688._sync_read_1688_order_list(
        profile_dir=str(tmp_path / "profile"),
        open_timeout_seconds=60.0,
        visible_debug_override=True,
    )

    assert result.success is True
    assert result.final_result == "ok"
    assert driver.click_calls == []  # already_loaded: the tab must not be clicked
    assert driver.navigated_urls == [ORDER_1688_BUYER_ORDER_LIST_URL]  # no fallback
    assert result.deep_text_length == len(ready)
    assert result.shadow_root_count == 910

    rows = parse_order_list_html(result.html)
    assert len(rows) == 1
    assert rows[0].order_id == "512736871034009014"
    assert rows[0].chat_url == FALLBACK_CHAT_URL.replace("cnalichnxyz", "cnalichnabc") + "&offerId=700321"
    assert result.resolved_chat_urls == {}  # href present: no click fallback

    out = capsys.readouterr().out
    assert "order_list_scan_tab_click=already_loaded" in out
    assert "shadow_root_count=910" in out
    assert "rows_found=1 chat_url_found=1 chat_url_resolved=0" in out


def test_sync_read_clicks_pending_payment_tab_then_reads_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Skeleton at open -> deep-click the tab -> unpaid rows are read and parsed."""

    from app.browser import order_list_1688

    skeleton = _skeleton_text()
    ready = _ready_text()
    driver = _ScriptedDriver([skeleton], deep_html_value=DEEP_HTML_OK)
    driver.click_outcomes = [{"clicked": True, "text": "Ожидает оплаты 7"}]
    driver.click_side_effect = lambda needle: driver._deep_pages.append(ready)

    _patch_scanner_startup(monkeypatch, tmp_path, driver)
    monkeypatch.setenv("ORDER_SCAN_RENDER_WAIT_SECONDS", "2")

    result = order_list_1688._sync_read_1688_order_list(
        profile_dir=str(tmp_path / "profile"),
        open_timeout_seconds=60.0,
        visible_debug_override=True,
    )

    assert result.success is True
    assert result.final_result == "ok"
    assert driver.click_calls == ["Ожидает оплаты"]
    assert driver.navigated_urls == [ORDER_1688_BUYER_ORDER_LIST_URL]  # no fallback
    rows = parse_order_list_html(result.html)
    assert len(rows) == 1
    assert rows[0].supplier_name == "若伦箱包工厂"
    assert rows[0].chat_url and "touid=cnalichnabc" in rows[0].chat_url

    out = capsys.readouterr().out
    assert "order_list_scan_tab_click=ok marker=Ожидает оплаты" in out
    assert "order_list_scan_rows rows_found=1 chat_url_found=1" in out


def test_sync_read_tab_not_found_falls_back_and_never_crashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Missing tab: categorical log + deep_html dump + page-1 fallback, no crash."""

    from app.browser import order_list_1688
    from app.browser.order_list_1688 import _order_list_fallback_url

    skeleton = _skeleton_text()
    driver = _ScriptedDriver([skeleton], deep_html_value="<html><body>skeleton</body></html>")

    _patch_scanner_startup(monkeypatch, tmp_path, driver)
    monkeypatch.setenv("ORDER_SCAN_RENDER_WAIT_SECONDS", "1")

    result = order_list_1688._sync_read_1688_order_list(
        profile_dir=str(tmp_path / "profile"),
        open_timeout_seconds=60.0,
        visible_debug_override=True,
    )

    assert result.success is False
    assert result.final_result == "order_list_not_loaded"  # honest, loop survived
    assert driver.navigated_urls[-1] == _order_list_fallback_url()
    # Each click round sweeps all locale labels; both rounds ran.
    assert set(driver.click_calls) == {"Ожидает оплаты", "等待付款", "待付款", "Awaiting payment"}
    assert driver.click_calls.count("Ожидает оплаты") >= 2
    assert "order_list_scan_tab_click=not_found" in capsys.readouterr().out

    diagnostics_dir = tmp_path / "diag"
    assert list(diagnostics_dir.glob("dump_tab_not_found_*.html")), "HTML dump missing"
    assert list(diagnostics_dir.glob("dump_empty_*.html")), "empty-state dump missing"
    assert list(diagnostics_dir.glob("*.png")), "diagnostics screenshot missing"


def test_sync_read_timeout_returns_not_loaded_without_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skeleton-only page after the render timeout: honest result, no "ok"."""

    from app.browser import order_list_1688

    skeleton = _skeleton_text()
    driver = _ScriptedDriver([skeleton], deep_html_value=f"<html><body>{skeleton}</body></html>")
    driver.click_outcomes = [{"clicked": True, "text": "Ожидает оплаты 7"}]

    _patch_scanner_startup(monkeypatch, tmp_path, driver)
    monkeypatch.setenv("ORDER_SCAN_RENDER_WAIT_SECONDS", "1")

    result = order_list_1688._sync_read_1688_order_list(
        profile_dir=str(tmp_path / "profile"),
        open_timeout_seconds=60.0,
        visible_debug_override=False,
    )

    assert result.success is False
    assert result.final_result == "order_list_not_loaded"  # honest: no "ok"
    assert result.html == ""


def test_chat_url_fallback_click_opens_tab_and_reads_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Row without chat href: deep-click the supplier name -> new tab -> chat URL -> close."""

    from app.browser import order_list_1688

    skeleton = _skeleton_text()
    ready = _ready_text()
    driver = _ChatTabFallbackDriver(
        [skeleton],
        deep_html_value=DEEP_HTML_NO_CHAT_HREF,
        ready_page=ready,
        supplier_needle="若伦箱包工厂",
        chat_url=FALLBACK_CHAT_URL,
    )

    _patch_scanner_startup(monkeypatch, tmp_path, driver)
    monkeypatch.setenv("ORDER_SCAN_RENDER_WAIT_SECONDS", "2")

    result = order_list_1688._sync_read_1688_order_list(
        profile_dir=str(tmp_path / "profile"),
        open_timeout_seconds=60.0,
        visible_debug_override=True,
    )

    assert result.success is True
    assert result.resolved_chat_urls == {"512736871034009014": FALLBACK_CHAT_URL}
    assert driver.closed_handles == ["chat-tab-1"]  # the chat tab was closed again
    assert driver.current_window_handle == "main"  # back on the order list
    assert "若伦箱包工厂" in driver.click_calls

    out = capsys.readouterr().out
    assert "chat_url_found=0 chat_url_resolved=1" in out
    assert "order_list_scan_chat_fallback order_id=512736871034009014" in out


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
