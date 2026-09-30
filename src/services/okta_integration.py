from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Mapping, NotRequired, Sequence, TypedDict

import httpx

from src.core.config import NegotiatorSettings, settings
from src.services.telegram_notifier import TelegramNegotiationNotifier


logger = logging.getLogger(__name__)

ItemStatus = Literal["PREORDER", "NEW", "PAID", "CANCELLED", "MANUAL_REVIEW"]
OktaRequestStatus = Literal["posted", "failed", "skipped"]

OKTA_STATUS_TRANSLATIONS = {
    "arrived at china warehouse": "Arrived at China warehouse",
    "in transit to destination": "In transit to destination",
    "arrived at destination warehouse": "Arrived at destination warehouse",
    "ready for pickup": "Ready for pickup",
    "delivered": "Delivered",
    "cancelled": "Cancelled",
}


class OktaCargoResult(TypedDict):
    status: OktaRequestStatus
    endpoint: str | None
    manifest_id: str | None
    remote_status: str | None
    response: dict[str, Any] | None
    error: NotRequired[str]


class OktaWebhookResult(TypedDict):
    accepted: bool
    normalized_status: str | None
    telegram_id: int | None
    telegram_notified: bool
    error: NotRequired[str]


@dataclass(frozen=True, slots=True)
class CargoManifestPayload:
    order_id: str
    telegram_id: int | None = None
    product_url: str | None = None
    source_url_1688: str | None = None
    quantity: int = 1
    weight_kg: float | None = None
    volume_m3: float | None = None
    warehouse_tracking_numbers: tuple[str, ...] = field(default_factory=tuple)
    customer_metadata: dict[str, Any] = field(default_factory=dict)
    economics: dict[str, Any] = field(default_factory=dict)
    label_metadata: dict[str, Any] = field(default_factory=dict)

    def to_api_payload(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "telegram_id": self.telegram_id,
            "product_url": self.product_url,
            "source_url_1688": self.source_url_1688,
            "quantity": self.quantity,
            "weight_kg": self.weight_kg,
            "volume_m3": self.volume_m3,
            "warehouse_tracking_numbers": list(self.warehouse_tracking_numbers),
            "customer": self.customer_metadata,
            "economics": self.economics,
            "label": self.label_metadata,
        }

    def idempotency_key(self) -> str:
        base = f"{self.order_id}:{self.source_url_1688 or ''}:{','.join(self.warehouse_tracking_numbers)}"
        return hashlib.sha256(base.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["warehouse_tracking_numbers"] = list(self.warehouse_tracking_numbers)
        return value

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "CargoManifestPayload":
        tracking_numbers = payload.get("warehouse_tracking_numbers") or payload.get("china_tracking_numbers") or []
        if isinstance(tracking_numbers, str):
            tracking_numbers = [tracking_numbers]
        if not isinstance(tracking_numbers, Sequence):
            tracking_numbers = []

        quantity = _to_int(payload.get("quantity")) or 1
        return cls(
            order_id=str(payload.get("order_id") or payload.get("id") or "unknown"),
            telegram_id=_to_int(payload.get("telegram_id")),
            product_url=_optional_string(payload.get("product_url") or payload.get("kaspi_url")),
            source_url_1688=_optional_string(payload.get("source_url_1688") or payload.get("1688_url") or payload.get("supplier_url")),
            quantity=max(1, quantity),
            weight_kg=_to_float(payload.get("weight_kg")),
            volume_m3=_to_float(payload.get("volume_m3")),
            warehouse_tracking_numbers=tuple(str(item) for item in tracking_numbers if str(item).strip()),
            customer_metadata=dict(payload.get("customer_metadata") or payload.get("customer") or {}),
            economics=dict(payload.get("economics") or {}),
            label_metadata=dict(payload.get("label_metadata") or payload.get("label") or {}),
        )


class OktaCargoClient:
    def __init__(self, config: NegotiatorSettings = settings) -> None:
        self._settings = config

    async def register_preorder_manifest(
        self,
        manifest: CargoManifestPayload,
        *,
        item_status: str = "PREORDER",
    ) -> OktaCargoResult:
        if item_status.upper() != "PREORDER":
            return {
                "status": "skipped",
                "endpoint": None,
                "manifest_id": None,
                "remote_status": None,
                "response": None,
            }
        return await self.register_manifest(manifest)

    async def register_manifest(self, manifest: CargoManifestPayload) -> OktaCargoResult:
        if not self._settings.okta_cargo_api_base_url or not self._settings.okta_cargo_api_token:
            logger.info("okta_cargo_not_configured")
            return {
                "status": "skipped",
                "endpoint": None,
                "manifest_id": None,
                "remote_status": None,
                "response": None,
                "error": "okta_cargo_not_configured",
            }

        endpoint = _join_url(self._settings.okta_cargo_api_base_url, self._settings.okta_cargo_manifest_path)
        try:
            async with httpx.AsyncClient(timeout=self._settings.okta_cargo_timeout_seconds) as client:
                response = await client.post(
                    endpoint,
                    headers={
                        "Accept": "application/json",
                        "Authorization": f"Bearer {self._settings.okta_cargo_api_token}",
                        "Content-Type": "application/json",
                        "Idempotency-Key": manifest.idempotency_key(),
                    },
                    json=manifest.to_api_payload(),
                )
                response.raise_for_status()
                payload = response.json() if response.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("okta_cargo_manifest_post_failed error=%s", exc.__class__.__name__)
            return {
                "status": "failed",
                "endpoint": endpoint,
                "manifest_id": None,
                "remote_status": None,
                "response": None,
                "error": exc.__class__.__name__,
            }

        return {
            "status": "posted",
            "endpoint": endpoint,
            "manifest_id": _first_string(payload, ("manifest_id", "id", "cargo_id")),
            "remote_status": _first_string(payload, ("status", "cargo_status")),
            "response": payload if isinstance(payload, dict) else {"raw": payload},
        }


async def on_item_status_changed(
    *,
    item_status: str,
    manifest_payload: CargoManifestPayload | Mapping[str, Any],
    client: OktaCargoClient | None = None,
) -> OktaCargoResult:
    manifest = (
        manifest_payload
        if isinstance(manifest_payload, CargoManifestPayload)
        else CargoManifestPayload.from_mapping(manifest_payload)
    )
    return await (client or OktaCargoClient()).register_preorder_manifest(
        manifest,
        item_status=item_status,
    )


async def handle_okta_cargo_webhook(
    payload: Mapping[str, Any],
    *,
    provided_secret: str | None = None,
    config: NegotiatorSettings = settings,
    notifier: TelegramNegotiationNotifier | None = None,
) -> OktaWebhookResult:
    if config.okta_cargo_webhook_secret:
        if provided_secret != config.okta_cargo_webhook_secret:
            return {
                "accepted": False,
                "normalized_status": None,
                "telegram_id": None,
                "telegram_notified": False,
                "error": "invalid_webhook_secret",
            }

    telegram_id = _extract_telegram_id(payload)
    raw_status = _extract_status(payload)
    normalized_status = translate_okta_status(raw_status)
    tracking_number = _first_nested_string(
        payload,
        (
            ("tracking_number",),
            ("cargo", "tracking_number"),
            ("manifest", "tracking_number"),
            ("warehouse_tracking_number",),
        ),
    )

    telegram_notified = False
    notify_error: str | None = None
    if telegram_id is not None and normalized_status:
        try:
            await (notifier or TelegramNegotiationNotifier()).send_cargo_status_update(
                telegram_id=telegram_id,
                status=normalized_status,
                tracking_number=tracking_number,
                order_id=_first_nested_string(payload, (("order_id",), ("order", "id"), ("manifest", "order_id"))),
            )
            telegram_notified = True
        except Exception as exc:
            logger.warning("okta_webhook_telegram_notify_failed error=%s", exc.__class__.__name__)
            notify_error = exc.__class__.__name__

    result: OktaWebhookResult = {
        "accepted": True,
        "normalized_status": normalized_status,
        "telegram_id": telegram_id,
        "telegram_notified": telegram_notified,
    }
    if notify_error:
        result["error"] = notify_error
    return result


def translate_okta_status(raw_status: str | None) -> str | None:
    if not raw_status:
        return None
    normalized = re.sub(r"\s+", " ", raw_status).strip().lower()
    return OKTA_STATUS_TRANSLATIONS.get(normalized, raw_status.strip())


def _extract_telegram_id(payload: Mapping[str, Any]) -> int | None:
    for path in (
        ("telegram_id",),
        ("telegramId",),
        ("user", "telegram_id"),
        ("customer", "telegram_id"),
        ("order", "telegram_id"),
        ("manifest", "telegram_id"),
    ):
        value = _first_nested_value(payload, path)
        parsed = _to_int(value)
        if parsed is not None:
            return parsed
    return None


def _extract_status(payload: Mapping[str, Any]) -> str | None:
    return _first_nested_string(
        payload,
        (
            ("status",),
            ("cargo_status",),
            ("event", "status"),
            ("cargo", "status"),
            ("manifest", "status"),
        ),
    )


def _first_nested_string(payload: Mapping[str, Any], paths: Sequence[Sequence[str]]) -> str | None:
    for path in paths:
        value = _first_nested_value(payload, path)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _first_nested_value(payload: Mapping[str, Any], path: Sequence[str]) -> Any:
    value: Any = payload
    for key in path:
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    return value


def _first_string(payload: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> int | None:
    parsed = _to_float(value)
    return int(parsed) if parsed is not None else None


def _join_url(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"
