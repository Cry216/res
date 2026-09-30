from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from app.core.config import settings
from app.domain.models import ProductCandidate


logger = logging.getLogger(__name__)


class SerpApiGoogleLensClient:
    name = "serpapi_google_lens"
    endpoint = "https://serpapi.com/search"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        timeout_seconds: float | None = None,
        max_results: int | None = None,
    ) -> None:
        self.api_key = (api_key if api_key is not None else settings.serpapi_api_key).strip()
        self.timeout_seconds = timeout_seconds or settings.search_timeout_seconds
        self.max_results = max_results or settings.max_results_per_provider

    async def search_by_image(self, image_url: str) -> list[ProductCandidate]:
        if not self.api_key:
            logger.info("provider_not_configured provider=%s", self.name)
            return []

        if not image_url:
            return []

        params = {
            "engine": "google_lens",
            "url": image_url,
            "api_key": self.api_key,
            "hl": "en",
            "output": "json",
        }

        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.get(self.endpoint, params=params)
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("provider_failed provider=%s error=%s", self.name, exc.__class__.__name__)
            return []

        return self.normalize_response(payload)[: self.max_results]

    async def search_by_image_file(self, file_path: str) -> list[ProductCandidate]:
        logger.info("provider_skipped provider=%s reason=public_image_url_required", self.name)
        return []

    async def search_by_text(self, query: str) -> list[ProductCandidate]:
        logger.info("provider_skipped provider=%s reason=image_required", self.name)
        return []

    def normalize_response(self, payload: dict[str, Any]) -> list[ProductCandidate]:
        candidates: list[ProductCandidate] = []
        candidates.extend(self._parse_results(payload.get("exact_matches"), result_type="exact_match"))
        candidates.extend(self._parse_results(payload.get("visual_matches"), result_type="visual_match"))
        candidates.extend(self._parse_results(payload.get("products"), result_type="product"))
        candidates.extend(self._parse_results(payload.get("shopping_results"), result_type="product"))
        return [candidate for candidate in candidates if candidate.url]

    def _parse_results(self, values: Any, *, result_type: str) -> list[ProductCandidate]:
        if not isinstance(values, list):
            return []

        candidates: list[ProductCandidate] = []
        for item in values:
            if not isinstance(item, dict):
                continue

            url = _first_string(item, ("link", "url", "product_link", "source_link"))
            if not url:
                continue

            price, currency = _parse_price(item.get("price") or item.get("extracted_price"))
            thumbnail = _first_string(item, ("thumbnail", "image", "image_url", "thumbnail_url"))
            title = _first_string(item, ("title", "name", "source"))
            source_name = _first_string(item, ("source", "domain"))
            raw = dict(item)
            raw["result_type"] = result_type
            raw["serpapi_result_type"] = result_type

            candidates.append(
                ProductCandidate(
                    source="SerpAPI Google Lens",
                    title=title,
                    translated_title=None,
                    url=url,
                    image_url=thumbnail,
                    price=price,
                    currency=currency,
                    supplier_name=source_name,
                    raw=raw,
                    image_similarity=_image_similarity_from_result_type(result_type),
                )
            )

        return candidates


def _first_string(item: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _image_similarity_from_result_type(result_type: str) -> float | None:
    if result_type == "exact_match":
        return 0.92

    if result_type == "visual_match":
        return 0.72

    if result_type == "product":
        return 0.66

    return None


def _parse_price(value: Any) -> tuple[float | None, str | None]:
    if value is None:
        return None, None

    if isinstance(value, dict):
        extracted = value.get("extracted_value") or value.get("value") or value.get("amount")
        currency = value.get("currency") or value.get("currency_symbol")
        price = _to_float(extracted)
        return price, _normalize_currency(str(currency)) if currency else None

    text = str(value)
    price_match = re.search(r"(\d+(?:[.,]\d+)?)", text.replace(" ", ""))
    price = _to_float(price_match.group(1)) if price_match else None
    currency = _detect_currency(text)
    return price, currency


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "."))
    except ValueError:
        return None


def _detect_currency(value: str) -> str | None:
    text = value.upper()
    if "$" in value or "USD" in text:
        return "USD"
    if "CNY" in text or "RMB" in text or "\u00a5" in value:
        return "CNY"
    if "KZT" in text or "\u20b8" in value:
        return "KZT"
    if "EUR" in text or "\u20ac" in value:
        return "EUR"
    return None


def _normalize_currency(value: str) -> str:
    return _detect_currency(value) or value.upper()
