"""Parser for the 1688 buyer order list page ("Ожидает оплаты").

Pure HTML -> ParsedOrderRow extraction, deliberately independent of the
browser layer so tests run on saved page HTML (tests/fixtures/order_list_sample.html,
captured from the production deep-DOM dump) as well as on a synthetic
fixture.  Multiple strategies are tried because the production DOM may change:

- shadow_row_span: the production page renders inside shadow roots and the
  deep-DOM read serializes every shadow root as a separate
  `<template data-shadow-root="...">` block, so one order row is spread over
  several sibling blocks (order-item -> order-item-total-price ->
  order-item-seller-info(+wang-wang) -> order-item-status).  The strategy
  anchors on each `<template data-shadow-root="order-item">`, slices the raw
  HTML into per-row spans [anchor[i], anchor[i+1]) and extracts every field
  from the span (order id, status, company name, short seller id, wang-wang
  nick, total, product titles); chat_url is built from the nick
  (touid=cnalichn<nick>, URL-encoded) and gains &offerId=<offer id of the
  row's product_url> (the reply watcher verifies the opened chat by offer
  id, so a chat URL without it fails as wrong_offer_id);
- structure: order cards found via offer links (detail.1688.com/offer/<id>.html),
  walking up to the enclosing card container; within a card the supplier-cell
  anchors are classified into shop links and CHAT links (def_cbu_web_im /
  touid= / memberId= hrefs), so each row carries the direct chat URL;
- aria: order ids carried in aria-label attributes;
- text: labelled order ids in the page text.

Rows are merged by order_id; the richer row wins, strategy priority
(shadow_row_span > structure > aria > text) breaks ties.  Rows are never
dropped for their status: whatever the order-status block says is stored in
status_text (filtering unpaid rows is the service's job).  The parser never
raises: any input it cannot understand yields [] (the scanner then saves
diagnostics and alerts the admin instead of messaging suppliers).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

from bs4 import BeautifulSoup
from bs4.element import NavigableString, PreformattedString

__all__ = [
    "ParsedOrderRow",
    "parse_order_list_html",
    "UNPAID_STATUS_MARKERS",
    "chat_url_with_offer_id",
]


UNPAID_STATUS_MARKERS = (
    "等待买家付款",
    "等待付款",
    "Waiting for buyer payment",
    "Awaiting payment",
    "Не оплачено",
    "Неоплачено",  # RU locale renders the unpaid status as one word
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

_STRATEGY_PRIORITY = {"shadow_row_span": 0, "structure": 1, "aria": 2, "text": 3}

# Chat-link detection inside an order card.  The supplier cell carries a blue
# chat icon plus the name-link; their hrefs point at the 1688 IM route.
_IM_ROUTE_MARKER = "def_cbu_web_im"

# shadow_row_span strategy: the deep-DOM serialization anchors each order row
# on its order-item shadow root; the row's other fields live in the sibling
# shadow-root blocks that follow it until the next order-item anchor.
_SHADOW_ORDER_ITEM_RE = re.compile(r'<template\s+data-shadow-root=["\']order-item["\'][^>]*>')
# The IM route confirmed on a live chat: touid = "cnalichn" + wang-wang nick.
_SHADOW_CHAT_URL_TEMPLATE = (
    "https://air.1688.com/app/ocms-fusion-components-1688/def_cbu_web_im/index.html"
    "?touid=cnalichn{nick}"
)


@dataclass(frozen=True, slots=True)
class ParsedOrderRow:
    order_id: str
    product_url: str | None = None
    shop_url: str | None = None
    shop_name: str | None = None
    supplier_name: str | None = None
    supplier_touid: str | None = None
    chat_url: str | None = None
    amount_text: str | None = None
    currency: str | None = None
    status_text: str | None = None
    product_titles: tuple[str, ...] = ()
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
    text = str(html)
    for strategy, rows in (
        ("shadow_row_span", _parse_shadow_row_span(text)),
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
            row.shop_name,
            row.supplier_name,
            row.supplier_touid,
            row.chat_url,
            row.amount_text,
            row.currency,
            row.status_text,
            row.product_titles,
        )
        if value
    )


def _clean_text(value: Any) -> str | None:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text or None


def _deep_text(element: Any) -> str:
    """get_text() that also sees the inert strings bs4 wraps inside <template>.

    bs4 >= 4.13 stores the text of a serialized <template data-shadow-root>
    block as TemplateString, which the default get_text() types
    (exact-match NavigableString/CData) skip -- so a plain get_text() on the
    deep-DOM span comes back empty.  Walk the NavigableString descendants
    directly and skip the preformatted ones (comments, doctype, ...); that is
    version-independent and keeps the visible text only.
    """

    parts: list[str] = []
    for node in element.descendants:
        if not isinstance(node, NavigableString):
            continue
        if isinstance(node, PreformattedString):
            continue
        parts.append(str(node))
    return " ".join(parts)


def _anchor_label(anchor: Any) -> str | None:
    """Displayed anchor text: aria-label, then title, then node text."""

    get = getattr(anchor, "get", lambda *_: None)
    return (
        _clean_text(get("aria-label"))
        or _clean_text(get("title"))
        or _clean_text(anchor.get_text(" "))
    )


def _seller_id_from_href(href: str, *, keys: tuple[str, ...] = _SELLER_ID_KEYS) -> str | None:
    """First non-empty seller id among the query keys (touid/memberId/loginId)."""

    for key, value in parse_qsl(urlparse(href).query):
        if key.casefold() in keys and value.strip():
            return value.strip()
    return None


def _chat_candidate_rank(href: str) -> int | None:
    """Chat-link likelihood of an href; None when it is not a chat link.

    0 = IM route in the path (def_cbu_web_im), 1 = touid= query key,
    2 = memberId= off a shop host (on shopN.1688.com it is the shop page).
    """

    lowered = str(href or "").casefold()
    if not lowered:
        return None
    if _IM_ROUTE_MARKER in lowered:
        return 0
    parsed = urlparse(str(href))
    keys = {key.casefold() for key, _ in parse_qsl(parsed.query)}
    if "touid" in keys:
        return 1
    if "memberid" in keys and not _SHOP_HOST_RE.search(parsed.hostname or ""):
        return 2
    return None


def _absolute_chat_url(href: str) -> str:
    """Protocol-relative / origin-relative chat hrefs made absolute."""

    if href.startswith("//"):
        return f"https:{href}"
    if href.startswith("/"):
        return f"https://air.1688.com{href}"
    return href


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


# Offer-id query keys the 1688 chat/watch identity layer treats as an offer
# (hello_1688._chat_url_matches_offer_id reads offerId/offerid there).
_OFFER_ID_QUERY_KEYS = ("offerid", "offer_id")


def _offer_id_from_product_url(product_url: str | None) -> str | None:
    """Offer id of a product URL: /offer/<id>.html path, then offerId= query."""

    raw = str(product_url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    path_match = _OFFER_HREF_RE.search(parsed.path or "")
    if path_match is not None:
        return path_match.group(1)
    for key, value in parse_qsl(parsed.query or ""):
        if key.casefold() in _OFFER_ID_QUERY_KEYS and value.strip().isdigit():
            return value.strip()
    return None


def chat_url_with_offer_id(chat_url: str | None, product_url: str | None) -> str | None:
    """chat_url carrying &offerId=<offer id of product_url>.

    The reply watcher verifies the opened chat by offer id
    (hello_1688._saved_1688_chat_open_state -> _chat_url_matches_offer_id),
    so a chat URL without an offer id always fails as wrong_offer_id when the
    task carries a product URL.  Append the offer id only when BOTH hold: the
    chat URL does not pin an offer id yet, and the product URL has one.
    Otherwise chat_url is returned unchanged (None stays None; the helper is
    idempotent, which the one-shot auto_order_jobs repair relies on).
    """

    url = str(chat_url or "").strip()
    if not url:
        return chat_url
    offer_id = _offer_id_from_product_url(product_url)
    if offer_id is None:
        return url
    try:
        parsed = urlparse(url)
    except ValueError:
        return url
    if _OFFER_HREF_RE.search(parsed.path or ""):
        return url
    query_keys = {key.casefold() for key, _ in parse_qsl(parsed.query or "")}
    if query_keys & set(_OFFER_ID_QUERY_KEYS):
        return url
    # urlunparse prepends the '?' itself, so an existing query only needs '&'.
    new_query = (
        f"{parsed.query}&offerId={quote(offer_id, safe='')}"
        if parsed.query
        else f"offerId={quote(offer_id, safe='')}"
    )
    return urlunparse(parsed._replace(query=new_query))


def _shop_href_ok(href: str) -> bool:
    parsed = urlparse(href)
    host = (parsed.hostname or "").casefold()
    if _SHOP_HOST_RE.search(host):
        return True
    query_keys = {key.casefold() for key, _ in parse_qsl(parsed.query)}
    return bool(query_keys & set(_SELLER_ID_KEYS))


def _shop_url_without_tracking(href: str) -> str:
    parsed = urlparse(href)
    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parsed.query)
            if key.casefold() not in {"spm", "spm-cnt", "traceId"}
        ]
    )
    return urlunparse((parsed.scheme or "https", parsed.netloc, parsed.path, "", query, ""))


def _shop_fields(href: str, anchor: Any) -> tuple[str | None, str | None, str | None]:
    touid = _seller_id_from_href(href)
    supplier_name = _anchor_label(anchor)
    return _shop_url_without_tracking(href), supplier_name, touid


# -- shadow_row_span: one row spread over sibling shadow-root templates --------


def _parse_shadow_row_span(html: str) -> list[ParsedOrderRow]:
    """Anchor on every order-item shadow root, slice [anchor[i], anchor[i+1]).

    The deep-DOM read serializes every shadow root into its own
    `<template data-shadow-root="...">` block, so one order row is spread over
    several sibling blocks (order-item, order-item-total-price,
    order-item-seller-info with wang-wang, order-item-status); everything
    between two consecutive order-item anchors belongs to that one order.
    """

    if not html:
        return []
    anchors = list(_SHADOW_ORDER_ITEM_RE.finditer(html))
    if not anchors:
        return []
    rows: list[ParsedOrderRow] = []
    seen_order_ids: set[str] = set()
    for index, anchor in enumerate(anchors):
        end = anchors[index + 1].start() if index + 1 < len(anchors) else len(html)
        row = _parse_shadow_row_span_row(html[anchor.start() : end])
        if row is None or row.order_id in seen_order_ids:
            continue
        seen_order_ids.add(row.order_id)
        rows.append(row)
    return rows


def _parse_shadow_row_span_row(span: str) -> ParsedOrderRow | None:
    """Fields of one order row from its shadow-root span; None without order id."""

    try:
        soup = BeautifulSoup(span, "html.parser")
    except Exception:
        return None
    if soup is None:
        return None

    order_id = _shadow_order_id(soup)
    if order_id is None:
        return None

    wang_wang = soup.find("wang-wang", attrs={"nick": True})
    nick = str(wang_wang.get("nick") or "").strip() if wang_wang is not None else ""

    status_el = soup.find("div", class_="order-status")
    status_text = _clean_text(_deep_text(status_el)) if status_el is not None else None

    company_el = soup.find("span", class_="company-name")
    company_name = _clean_text(_deep_text(company_el)) if company_el is not None else None
    short_el = soup.find("span", class_="seller-id-text")
    seller_short = _clean_text(_deep_text(short_el)) if short_el is not None else None

    amount_text: str | None = None
    currency: str | None = None
    total_el = soup.find("div", class_="total-price")
    if total_el is not None:
        amount_text, currency = _extract_amount(_deep_text(total_el))

    product_url: str | None = None
    titles: list[str] = []
    for anchor in soup.find_all("a", class_="product-name", href=True):
        title = _clean_text(_deep_text(anchor))
        if title:
            titles.append(title)
        if product_url is None:
            offer_match = _OFFER_HREF_RE.search(str(anchor.get("href") or ""))
            if offer_match is not None:
                product_url = _canonical_offer_url(offer_match.group(1))

    shop_url: str | None = None
    shop_anchor = soup.find("a", class_="seller-info-company", href=True)
    if shop_anchor is not None:
        shop_url = _shop_url_without_tracking(str(shop_anchor.get("href") or ""))

    chat_url: str | None = None
    supplier_touid: str | None = None
    if nick:
        supplier_touid = f"cnalichn{nick}"
        chat_url = chat_url_with_offer_id(
            _SHADOW_CHAT_URL_TEMPLATE.format(nick=quote(nick)), product_url
        )

    return ParsedOrderRow(
        order_id=order_id,
        product_url=product_url,
        shop_url=shop_url,
        shop_name=company_name or seller_short,
        supplier_name=company_name or seller_short,
        supplier_touid=supplier_touid,
        chat_url=chat_url,
        amount_text=amount_text,
        currency=currency,
        status_text=status_text,
        product_titles=tuple(titles),
        source_strategy="shadow_row_span",
    )


def _shadow_order_id(soup: Any) -> str | None:
    """Order id: span.order-id copy-to-clipboard text, then wang-wang orderid."""

    order_id_span = soup.find("span", class_="order-id")
    if order_id_span is not None:
        carrier = order_id_span.find(attrs={"text": True})
        value = str(carrier.get("text") or "").strip() if carrier is not None else ""
        if re.fullmatch(r"\d{10,24}", value):
            return value
        text_id = _order_id_from_text(_deep_text(order_id_span))
        if text_id is not None:
            return text_id
    wang_wang = soup.find("wang-wang", attrs={"orderid": True})
    if wang_wang is not None:
        value = str(wang_wang.get("orderid") or "").strip()
        if re.fullmatch(r"\d{10,24}", value):
            return value
    return None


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
        shop_name: str | None = None
        supplier_name: str | None = None
        supplier_touid: str | None = None
        chat_url: str | None = None

        if container is not None:
            container_text = container.get_text(" ")
            order_id = _order_id_from_text(container_text)
            amount_text, currency = _extract_amount(container_text)
            status_text = _first_status_marker(container_text)
            # Classify the supplier-cell anchors: the best (lowest-ranked)
            # chat href wins the chat link, the first shop href fills the
            # shop fields; the chat name-link is the displayed supplier name.
            chat_best: tuple[int, str, Any] | None = None
            shop_first: tuple[str, Any] | None = None
            for sibling in container.find_all("a", href=True):
                sibling_href = str(sibling.get("href") or "")
                if _OFFER_HREF_RE.search(sibling_href):
                    continue
                rank = _chat_candidate_rank(sibling_href)
                if rank is not None:
                    if chat_best is None or rank < chat_best[0]:
                        chat_best = (rank, sibling_href, sibling)
                    continue
                if shop_first is None and _shop_href_ok(sibling_href):
                    shop_first = (sibling_href, sibling)

            if chat_best is not None:
                chat_url = chat_url_with_offer_id(
                    _absolute_chat_url(chat_best[1]), product_url
                )
                supplier_name = _anchor_label(chat_best[2])
                supplier_touid = _seller_id_from_href(chat_best[1])
            if shop_first is not None:
                shop_url, shop_name, shop_touid = _shop_fields(shop_first[0], shop_first[1])
                supplier_name = supplier_name or shop_name
                supplier_touid = supplier_touid or shop_touid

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
                shop_name=shop_name,
                supplier_name=supplier_name,
                supplier_touid=supplier_touid,
                chat_url=chat_url,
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
        "shop_name": row.shop_name,
        "chat_url": row.chat_url,
        "amount_text": row.amount_text,
        "currency": row.currency,
    }
