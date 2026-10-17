"""Parser for the 1688 buyer order list page ("Ожидает оплаты").

Pure HTML -> ParsedOrderRow extraction, deliberately independent of the
browser layer so tests run on saved page HTML (tests/fixtures/order_list_sample.html,
captured by a real dry-run scan on the server) as well as on a synthetic
fixture.  Multiple strategies are tried because the production DOM may change:

- structure: order cards found via offer links (detail.1688.com/offer/<id>.html),
  walking up to the enclosing card container;
- aria: order ids carried in aria-label attributes;
- text: labelled order ids in the page text.

Rows are merged by order_id; the richer row wins, strategy priority
(structure > aria > text) breaks ties.  The parser never raises: any input it
cannot understand yields [] (the scanner then saves diagnostics and alerts the
admin instead of messaging suppliers).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from bs4 import BeautifulSoup

__all__ = ["ParsedOrderRow", "parse_order_list_html", "UNPAID_STATUS_MARKERS"]


UNPAID_STATUS_MARKERS = (
    "等待买家付款",
    "等待付款",
    "Waiting for buyer payment",
    "Awaiting payment",
    "Не оплачено",
)

_ORDER_ID_LABEL_RE = re.compile(
    r"(?:订单编号|订单号|Order\s*(?:No\.?|number))\s*[:：]?\s*([0-9]{10,24})(?!\d)"
)
_BARE_ORDER_ID_RE = re.compile(r"(?<!\d)(\d{14,24})(?!\d)")
_OFFER_HREF_RE = re.compile(r"offer/(\d{6,})\.html", re.IGNORECASE)
_SHOP_HOST_RE = re.compile(r"shop\d+\.1688\.com", re.IGNORECASE)
_SELLER_ID_KEYS = ("touid", "memberid", "loginid")
_AMOUNT_RE = re.compile(r"[￥¥]\s*([\d,]+(?:\.\d+)?)")
_YUAN_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*元")

_STRATEGY_PRIORITY = {"structure": 0, "aria": 1, "text": 2}


@dataclass(frozen=True, slots=True)
class ParsedOrderRow:
    order_id: str
    product_url: str | None = None
    shop_url: str | None = None
    supplier_name: str | None = None
    supplier_touid: str | None = None
    amount_text: str | None = None
    currency: str | None = None
    status_text: str | None = None
    source_strategy: str = ""


def parse_order_list_html(html: str | None) -> list[ParsedOrderRow]:
    if html is None or not str(html).strip():
        return []
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return []
    if soup is None:
        return []

    candidates: dict[str, ParsedOrderRow] = {}
    for strategy, rows in (
        ("structure", _parse_structure(soup)),
        ("aria", _parse_aria(soup)),
        ("text", _parse_text(soup)),
    ):
        for row in rows:
            key = row.order_id
            existing = candidates.get(key)
            if existing is None or _row_rank(row) < _row_rank(existing):
                candidates[key] = row
    return list(candidates.values())


def _row_rank(row: ParsedOrderRow) -> tuple[int, int]:
    return (-_filled_count(row), _STRATEGY_PRIORITY.get(row.source_strategy, 99))


def _filled_count(row: ParsedOrderRow) -> int:
    return sum(
        1
        for value in (
            row.product_url,
            row.shop_url,
            row.supplier_name,
            row.supplier_touid,
            row.amount_text,
            row.currency,
            row.status_text,
        )
        if value
    )


def _clean_text(value: Any) -> str | None:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text or None


def _first_status_marker(text: str) -> str | None:
    for marker in UNPAID_STATUS_MARKERS:
        if marker in text:
            return marker
    return None


def _extract_amount(text: str) -> tuple[str | None, str | None]:
    match = _AMOUNT_RE.search(text) or _YUAN_RE.search(text)
    if match is None:
        return None, None
    amount = match.group(1).replace(",", "")
    return amount, "CNY"


def _order_id_from_text(text: str) -> str | None:
    label_match = _ORDER_ID_LABEL_RE.search(text)
    if label_match is not None:
        return label_match.group(1)
    bare_match = _BARE_ORDER_ID_RE.search(text)
    if bare_match is not None:
        return bare_match.group(1)
    return None


def _canonical_offer_url(offer_id: str) -> str:
    return f"https://detail.1688.com/offer/{offer_id}.html"


def _shop_href_ok(href: str) -> bool:
    parsed = urlparse(href)
    host = (parsed.hostname or "").casefold()
    if _SHOP_HOST_RE.search(host):
        return True
    query_keys = {key.casefold() for key, _ in parse_qsl(parsed.query)}
    return bool(query_keys & set(_SELLER_ID_KEYS))


def _shop_fields(href: str, anchor: Any) -> tuple[str | None, str | None, str | None]:
    parsed = urlparse(href)
    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parsed.query)
            if key.casefold() not in {"spm", "spm-cnt", "traceId"}
        ]
    )
    shop_url = urlunparse((parsed.scheme or "https", parsed.netloc, parsed.path, "", query, ""))
    touid: str | None = None
    for key, value in parse_qsl(parsed.query):
        if key.casefold() in _SELLER_ID_KEYS and value.strip():
            touid = value.strip()
            break
    supplier_name = (
        _clean_text(getattr(anchor, "get", lambda *_: None)("aria-label"))
        or _clean_text(getattr(anchor, "get", lambda *_: None)("title"))
        or _clean_text(anchor.get_text(" "))
    )
    return shop_url, supplier_name, touid


def _parse_structure(soup: Any) -> list[ParsedOrderRow]:
    rows: list[ParsedOrderRow] = []
    seen_order_ids: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "")
        offer_match = _OFFER_HREF_RE.search(href)
        if offer_match is None:
            continue
        offer_id = offer_match.group(1)
        product_url = _canonical_offer_url(offer_id)

        container = _order_container(anchor)
        order_id: str | None = None
        amount_text: str | None = None
        currency: str | None = None
        status_text: str | None = None
        shop_url: str | None = None
        supplier_name: str | None = None
        supplier_touid: str | None = None

        if container is not None:
            container_text = container.get_text(" ")
            order_id = _order_id_from_text(container_text)
            amount_text, currency = _extract_amount(container_text)
            status_text = _first_status_marker(container_text)
            for sibling in container.find_all("a", href=True):
                sibling_href = str(sibling.get("href") or "")
                if _OFFER_HREF_RE.search(sibling_href):
                    continue
                if _shop_href_ok(sibling_href):
                    shop_url, supplier_name, supplier_touid = _shop_fields(sibling_href, sibling)
                    break

        if order_id is None:
            # Bare offer link without any order-id context cannot be tracked
            # back to an order row.
            continue
        if order_id in seen_order_ids:
            continue
        seen_order_ids.add(order_id)
        rows.append(
            ParsedOrderRow(
                order_id=order_id,
                product_url=product_url,
                shop_url=shop_url,
                supplier_name=supplier_name,
                supplier_touid=supplier_touid,
                amount_text=amount_text,
                currency=currency,
                status_text=status_text,
                source_strategy="structure",
            )
        )
    return rows


def _order_container(anchor: Any) -> Any | None:
    current = anchor
    for _ in range(5):
        parent = current.parent
        if parent is None or getattr(parent, "name", None) in {None, "html", "body", "[document]"}:
            return None
        text = parent.get_text(" ")
        if _order_id_from_text(text) is not None:
            return parent
        current = parent
    return None


def _parse_aria(soup: Any) -> list[ParsedOrderRow]:
    rows: list[ParsedOrderRow] = []
    seen_order_ids: set[str] = set()
    for element in soup.find_all(attrs={"aria-label": True}):
        label = str(element.get("aria-label") or "")
        order_id = _order_id_from_text(label)
        if order_id is None or order_id in seen_order_ids:
            continue
        seen_order_ids.add(order_id)
        rows.append(
            ParsedOrderRow(
                order_id=order_id,
                status_text=_status_from_ancestors(element) or _first_status_marker(label),
                source_strategy="aria",
            )
        )
    return rows


def _status_from_ancestors(element: Any, levels: int = 3) -> str | None:
    """Order status often sits in a sibling span of the aria carrier."""

    current = element
    for _ in range(max(1, levels)):
        parent = current.parent
        if parent is None or getattr(parent, "name", None) in {None, "html", "body", "[document]"}:
            return None
        marker = _first_status_marker(parent.get_text(" "))
        if marker is not None:
            return marker
        current = parent
    return None


def _parse_text(soup: Any) -> list[ParsedOrderRow]:
    rows: list[ParsedOrderRow] = []
    seen_order_ids: set[str] = set()
    for chunk in soup.get_text("\n").split("\n"):
        order_id = _order_id_from_text(chunk)
        if order_id is None or order_id in seen_order_ids:
            continue
        seen_order_ids.add(order_id)
        amount_text, currency = _extract_amount(chunk)
        rows.append(
            ParsedOrderRow(
                order_id=order_id,
                amount_text=amount_text,
                currency=currency,
                status_text=_first_status_marker(chunk),
                source_strategy="text",
            )
        )
    return rows


def row_to_dict(row: ParsedOrderRow) -> dict[str, Any]:
    return {
        "order_id": row.order_id,
        "supplier_name": row.supplier_name,
        "supplier_touid": row.supplier_touid,
        "product_url": row.product_url,
        "shop_url": row.shop_url,
        "amount_text": row.amount_text,
        "currency": row.currency,
    }
