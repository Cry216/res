from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit


PLACEHOLDER_IDS = {
    "000000",
    "000000000001",
    "111111",
    "123456",
    "123456789",
    "1234567890",
    "987654321",
    "1005000000000001",
    "700000000001",
}
MOCK_MARKER_RE = re.compile(r"(?:^|[^a-z0-9])(mock|fake|placeholder|test|demo)(?:[^a-z0-9]|$)")
UNAVAILABLE_URL_MARKERS = (
    "wrongpage",
    "not-found",
    "notfound",
    "unavailable",
    "/404",
    "/error",
    "/punish",
    "login.",
    "passport.",
)


@dataclass(frozen=True, slots=True)
class UrlFilterResult:
    accepted: bool
    reason: str
    marketplace: str | None = None


@dataclass(frozen=True, slots=True)
class MarketplaceUrlRule:
    marketplace: str
    host_patterns: tuple[str, ...]
    product_path_patterns: tuple[re.Pattern[str], ...]
    search_path_prefixes: tuple[str, ...] = ()
    search_path_markers: tuple[str, ...] = ()
    search_query_markers: tuple[str, ...] = ()

    def matches_host(self, host: str) -> bool:
        return any(host == pattern or host.endswith(f".{pattern}") for pattern in self.host_patterns)

    def is_search_or_catalog(self, path: str, query: str) -> bool:
        return (
            any(path.startswith(prefix) for prefix in self.search_path_prefixes)
            or any(marker in path for marker in self.search_path_markers)
            or any(marker in query for marker in self.search_query_markers)
        )

    def is_product_detail(self, host: str, path: str) -> bool:
        return any(pattern.search(path) for pattern in self.product_path_patterns)


class CandidateUrlFilter:
    """Accepts only product detail URLs from supported marketplaces."""

    def __init__(self, rules: tuple[MarketplaceUrlRule, ...] | None = None) -> None:
        self.rules = rules or DEFAULT_MARKETPLACE_RULES

    def classify(self, url: str | None) -> UrlFilterResult:
        value = _normalize_input(url)
        if not value:
            return UrlFilterResult(False, "empty_url")

        parsed = _split_url(value)
        host = parsed.netloc.lower()
        path = parsed.path.lower()
        query = parsed.query.lower()

        rule = self._rule_for_host(host)
        if rule is None:
            return UrlFilterResult(False, "unsupported_marketplace")

        if _is_placeholder_or_mock_url(value):
            return UrlFilterResult(False, "placeholder_or_mock_url", marketplace=rule.marketplace)

        if _is_unavailable_or_wrongpage_url(value):
            return UrlFilterResult(False, "unavailable_or_wrongpage_url", marketplace=rule.marketplace)

        if rule.is_product_detail(host, path):
            return UrlFilterResult(True, "ok", marketplace=rule.marketplace)

        if rule.is_search_or_catalog(path, query):
            return UrlFilterResult(False, "search_or_catalog_url", marketplace=rule.marketplace)

        return UrlFilterResult(False, "not_direct_product_url", marketplace=rule.marketplace)

    def is_supported_marketplace_url(self, url: str | None) -> bool:
        value = _normalize_input(url)
        if not value:
            return False

        return self._rule_for_host(_split_url(value).netloc.lower()) is not None

    def is_search_or_catalog_url(self, url: str | None) -> bool:
        value = _normalize_input(url)
        if not value:
            return False

        parsed = _split_url(value)
        rule = self._rule_for_host(parsed.netloc.lower())
        if rule is None:
            return False

        return rule.is_search_or_catalog(parsed.path.lower(), parsed.query.lower())

    def is_direct_product_url(self, url: str | None) -> bool:
        return self.classify(url).accepted

    def _rule_for_host(self, host: str) -> MarketplaceUrlRule | None:
        for rule in self.rules:
            if rule.matches_host(host):
                return rule
        return None


DEFAULT_MARKETPLACE_RULES = (
    MarketplaceUrlRule(
        marketplace="AliExpress",
        host_patterns=("aliexpress.com", "aliexpress.us"),
        product_path_patterns=(
            re.compile(r"^/(?:item|i)/\d+\.html/?$", flags=re.IGNORECASE),
            re.compile(r"^/item/[^/]+/\d+\.html/?$", flags=re.IGNORECASE),
        ),
        search_path_prefixes=("/wholesale", "/search", "/w/wholesale"),
        search_path_markers=("/category/", "/store/group/"),
        search_query_markers=("searchtext=", "search_text=", "catid=", "initiative_id=sb_"),
    ),
    MarketplaceUrlRule(
        marketplace="Alibaba",
        host_patterns=("alibaba.com",),
        product_path_patterns=(
            re.compile(r"^/product-detail/[^?#]+", flags=re.IGNORECASE),
        ),
        search_path_prefixes=("/trade/search", "/showroom", "/catalog", "/search"),
        search_path_markers=("/products/", "/manufacturer/"),
        search_query_markers=("searchtext=", "search_text=", "keywords=", "indexarea="),
    ),
    MarketplaceUrlRule(
        marketplace="1688",
        host_patterns=("1688.com",),
        product_path_patterns=(
            re.compile(r"^/offer/\d+\.html/?$", flags=re.IGNORECASE),
        ),
        search_path_prefixes=("/selloffer", "/offer_search"),
        search_path_markers=("offer_search", "selloffer"),
        search_query_markers=("keywords=", "searchtext=", "search_text="),
    ),
)


def _normalize_input(url: str | None) -> str:
    value = str(url or "").strip()
    try:
        return unquote(value)
    except Exception:
        return value


def _split_url(url: str):
    value = _normalize_input(url)
    parsed = urlsplit(value)

    if not parsed.netloc and not parsed.scheme and _looks_like_host_path(value):
        parsed = urlsplit(f"https://{value}")

    return parsed


def _looks_like_host_path(value: str) -> bool:
    first_part = value.split("/", 1)[0].lower()
    return "." in first_part and " " not in first_part


def _is_placeholder_or_mock_url(url: str | None) -> bool:
    value = _normalize_input(url).lower()
    if not value:
        return False

    if MOCK_MARKER_RE.search(value):
        return True

    for numeric_id in re.findall(r"\d{6,}", value):
        if numeric_id in PLACEHOLDER_IDS or set(numeric_id) == {"0"}:
            return True

    return False


def _is_unavailable_or_wrongpage_url(url: str | None) -> bool:
    value = _normalize_input(url).lower()
    if not value:
        return False

    return any(marker in value for marker in UNAVAILABLE_URL_MARKERS)
