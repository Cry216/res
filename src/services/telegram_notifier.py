from __future__ import annotations

from aiogram import Bot

from src.core.config import NegotiatorSettings, settings
from src.domain.negotiation import NegotiationResult


class TelegramNegotiationNotifier:
    def __init__(self, config: NegotiatorSettings = settings) -> None:
        self._settings = config

    async def send_success(self, result: NegotiationResult) -> None:
        if not self._settings.bot_token:
            return
        if result.status in {"PENDING_HUMAN_REVIEW", "PENDING_MANUAL_REVIEW"}:
            await self.send_human_review_needed(result)
            return
        await self._send_message(result.telegram_id, _format_result_message(result))

    async def send_human_review_needed(self, result: NegotiationResult) -> None:
        if not self._settings.bot_token:
            return
        message = (
            "\u26a0\ufe0f Negotiation paused. Human decision needed.\n\n"
            f"Product: {result.product_url}\n"
            "Use `/open_chat <url>` to open the live browser and talk to the seller manually.\n\n"
            f"Command: /open_chat {result.product_url}"
        )
        await self._send_message(result.telegram_id, message)

    async def send_failure(self, *, telegram_id: int, product_url: str, error: str) -> None:
        if not self._settings.bot_token:
            return
        message = (
            "Negotiation agent stopped safely.\n\n"
            f"Product: {product_url}\n"
            f"Reason: {error}\n\n"
            "The browser profile was closed to prevent a user profile lock."
        )
        await self._send_message(telegram_id, message)

    async def send_fallback_triggered(
        self,
        *,
        telegram_id: int,
        failed_product_url: str,
        alternative_count: int,
    ) -> None:
        if not self._settings.bot_token:
            return
        message = (
            "❌ Supplier A rejected our terms (No free shipping). "
            "🤖 Automated Fallback triggered: "
            f"I have discovered {alternative_count} identical items from alternative factories "
            "and queued them for negotiation under the same criteria.\n\n"
            f"Rejected supplier: {failed_product_url}"
        )
        await self._send_message(telegram_id, message)

    async def send_cargo_status_update(
        self,
        *,
        telegram_id: int,
        status: str,
        tracking_number: str | None = None,
        order_id: str | None = None,
    ) -> None:
        if not self._settings.bot_token:
            return
        details = []
        if order_id:
            details.append(f"Order: {order_id}")
        if tracking_number:
            details.append(f"Tracking: {tracking_number}")
        details_text = "\n".join(details)
        message = f"Cargo status update: {status}"
        if details_text:
            message = f"{message}\n\n{details_text}"
        await self._send_message(telegram_id, message)

    async def send_sourcing_manual_review(
        self,
        *,
        telegram_id: int,
        kaspi_url: str,
        reason: str,
    ) -> None:
        if not self._settings.bot_token:
            return
        message = (
            "Sourcing paused for manual review.\n\n"
            f"Kaspi product: {kaspi_url}\n"
            f"Reason: {reason}\n\n"
            "The task stayed safe and did not attempt to bypass the marketplace check."
        )
        await self._send_message(telegram_id, message)

    async def _send_message(self, telegram_id: int, text: str) -> None:
        bot = Bot(token=self._settings.bot_token)
        try:
            await bot.send_message(
                chat_id=telegram_id,
                text=text[:3_900],
                disable_web_page_preview=True,
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to send telegram message to %s: %s", telegram_id, exc)
        finally:
            await bot.session.close()


def _format_result_message(result: NegotiationResult) -> str:
    transcript = "\n".join(
        f"{_label(item.direction)}: {item.text}" for item in result.dialogue if item.direction != "system"
    )
    if len(transcript) > 1_500:
        transcript = f"{transcript[:1_500].rstrip()}\n..."

    return (
        "Negotiation finished.\n\n"
        f"Status: {result.status}\n"
        f"Product: {result.product_url}\n\n"
        "Translated dialogue summary:\n"
        f"{result.summary}\n\n"
        "Dialogue transcript:\n"
        f"{transcript or 'No supplier reply was captured.'}"
    )


def _label(direction: str) -> str:
    if direction == "agent":
        return "Agent"
    if direction == "supplier":
        return "Supplier"
    return "System"
