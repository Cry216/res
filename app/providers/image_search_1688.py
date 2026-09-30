from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import httpx

from app.core.config import settings
from app.domain.models import ProductCandidate


logger = logging.getLogger(__name__)


class Provider1688ImageSearchClient:
    name = "1688_image_search"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float | None = None,
        max_results: int | None = None,
    ) -> None:
        self.base_url = (base_url if base_url is not None else settings.api_1688_base_url).strip().rstrip("/")
        self.api_key = (api_key if api_key is not None else settings.api_1688_key).strip()
        self.timeout_seconds = timeout_seconds or settings.search_timeout_seconds
        self.max_results = max_results or settings.max_results_per_provider

    async def search_by_image(self, image_url: str) -> list[ProductCandidate]:
        if not self._is_configured():
            logger.info("provider_not_configured provider=%s", self.name)
            return []

        request = self._build_image_url_request(image_url)
        return await self._send_json_request(request)

    async def search_by_image_file(self, file_path: str) -> list[ProductCandidate]:
        if not self._is_configured():
            logger.info("provider_not_configured provider=%s", self.name)
            return []

        request = self._build_image_file_request(file_path)
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                with Path(file_path).open("rb") as image_file:
                    response = await client.post(
                        request["url"],
                        headers=request["headers"],
                        data=request["data"],
                        files={"image": (Path(file_path).name, image_file, "application/octet-stream")},
                    )
                response.raise_for_status()
                payload = response.json()
        except (OSError, httpx.HTTPError, ValueError) as exc:
            logger.warning("provider_failed provider=%s error=%s", self.name, exc.__class__.__name__)
            return []

        return self.normalize_response(payload)[: self.max_results]

    async def search_by_text(self, query: str) -> list[ProductCandidate]:
        if not self._is_configured():
            logger.info("provider_not_configured provider=%s", self.name)
            return []

        request = self._build_text_request(query)
        return await self._send_json_request(request)

    def normalize_response(self, payload: dict[str, Any] | list[Any]) -> list[ProductCandidate]:
        items = _extract_items(payload)
        candidates = [self._normalize_item(item) for item in items if isinstance(item, dict)]
        return [candidate for candidate in candidates if candidate and candidate.url]

    def _is_configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _build_image_url_request(self, image_url: str) -> dict[str, Any]:
        return {
            "url": self.base_url,
            "headers": self._headers(),
            "json": {
                "image_url": image_url,
                "limit": self.max_results,
            },
        }

    def _build_image_file_request(self, file_path: str) -> dict[str, Any]:
        return {
            "url": self.base_url,
            "headers": self._headers(),
            "data": {
                "limit": str(self.max_results),
            },
            "file_path": file_path,
        }

    def _build_text_request(self, query: str) -> dict[str, Any]:
        return {
            "url": self.base_url,
            "headers": self._headers(),
            "json": {
                "q": query,
                "keyword": query,
                "limit": self.max_results,
            },
        }

    async def _send_json_request(self, request: dict[str, Any]) -> list[ProductCandidate]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(
                    request["url"],
                    headers=request["headers"],
                    json=request["json"],
                )
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("provider_failed provider=%s error=%s", self.name, exc.__class__.__name__)
            return []

        return self.normalize_response(payload)[: self.max_results]

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "X-API-Key": self.api_key,
        }

    def _normalize_item(self, item: dict[str, Any]) -> ProductCandidate | None:
        title = _first_string(item, ("title", "name", "subject", "product_title", "offer_title"))
        translated_title = _first_string(item, ("translated_title", "title_en", "english_title"))
        url = _first_string(item, ("url", "detail_url", "item_url", "product_url", "offer_url", "link"))
        image_url = _first_string(item, ("image_url", "pic_url", "picture", "img", "thumbnail", "image"))
        price, currency = _parse_price(
            item.get("price")
            or item.get("sale_price")
            or item.get("price_info")
            or item.get("amount")
        )
        moq = _parse_int(item.get("moq") or item.get("min_order") or item.get("min_order_quantity"))
        supplier = item.get("supplier") if isinstance(item.get("supplier"), dict) else {}
        supplier_name = (
            _first_string(item, ("supplier_name", "seller_name", "shop_name", "company_name"))
            or _first_string(supplier, ("name", "company_name", "shop_name"))
        )
        supplier_rating = _parse_float(
            item.get("supplier_rating")
            or item.get("rating")
            or supplier.get("rating")
            or supplier.get("score")
        )
        item_id = item.get("id") or item.get("offer_id") or item.get("item_id")

        if not url and item_id:
            url = f"https://detail.1688.com/offer/{item_id}.html"

        if not url:
            return None

        raw = dict(item)
        raw.setdefault("result_type", "1688_image_search")

        return ProductCandidate(
            source="1688 Image Search",
            title=title,
            translated_title=translated_title,
            url=url,
            image_url=image_url,
            price=price,
            currency=currency,
            moq=moq,
            supplier_name=supplier_name,
            supplier_rating=supplier_rating,
            raw=raw,
            image_similarity=_parse_similarity(item),
        )


def _extract_items(payload: dict[str, Any] | list[Any]) -> list[Any]:
    if isinstance(payload, list):
        return payload

    if not isinstance(payload, dict):
        return []

    candidate_paths = [
        ("data", "items"),
        ("data", "list"),
        ("data", "results"),
        ("result", "items"),
        ("result", "list"),
        ("result", "results"),
        ("items",),
        ("list",),
        ("results",),
    ]
    for path in candidate_paths:
        value: Any = payload
        for key in path:
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(key)
        if isinstance(value, list):
            return value

    return []


def _first_string(item: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _parse_price(value: Any) -> tuple[float | None, str | None]:
    if isinstance(value, dict):
        price = _parse_float(value.get("value") or value.get("amount") or value.get("price"))
        currency = value.get("currency") or value.get("currency_symbol")
        return price, _normalize_currency(str(currency)) if currency else "CNY"

    if value is None:
        return None, None

    text = str(value)
    match = re.search(r"(\d+(?:[.,]\d+)?)", text.replace(" ", ""))
    return _parse_float(match.group(1)) if match else None, _detect_currency(text) or "CNY"


def _parse_similarity(item: dict[str, Any]) -> float | None:
    value = item.get("similarity") or item.get("score") or item.get("image_similarity")
    parsed = _parse_float(value)
    if parsed is None:
        return None

    if parsed > 1:
        parsed = parsed / 100

    return max(0.0, min(1.0, parsed))


def _parse_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", "."))
    except ValueError:
        return None


def _parse_int(value: Any) -> int | None:
    parsed = _parse_float(value)
    return int(parsed) if parsed is not None else None


def _detect_currency(value: str) -> str | None:
    text = value.upper()
    if "USD" in text or "$" in value:
        return "USD"
    if "CNY" in text or "RMB" in text or "\u00a5" in value:
        return "CNY"
    if "KZT" in text or "\u20b8" in value:
        return "KZT"
    return None


def _normalize_currency(value: str) -> str:
    return _detect_currency(value) or value.upper()
