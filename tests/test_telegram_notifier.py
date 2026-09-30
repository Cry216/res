from __future__ import annotations

import asyncio
from types import SimpleNamespace

from src.domain.negotiation import DialogueMessage, NegotiationResult
from src.services.telegram_notifier import TelegramNegotiationNotifier


def test_pending_human_review_sends_manual_takeover_alert() -> None:
    async def run() -> None:
        sent: list[dict[str, object]] = []
        notifier = TelegramNegotiationNotifier(SimpleNamespace(bot_token="token"))

        async def fake_send(telegram_id: int, text: str) -> None:
            sent.append({"telegram_id": telegram_id, "text": text})

        notifier._send_message = fake_send

        await notifier.send_success(
            NegotiationResult(
                telegram_id=42,
                product_url="https://detail.1688.com/offer/123.html",
                status="PENDING_HUMAN_REVIEW",
                summary="summary",
                dialogue=[DialogueMessage(direction="agent", text="hello")],
            )
        )

        assert sent == [
            {
                "telegram_id": 42,
                "text": (
                    "\u26a0\ufe0f Negotiation paused. Human decision needed.\n\n"
                    "Product: https://detail.1688.com/offer/123.html\n"
                    "Use `/open_chat <url>` to open the live browser and talk to the seller manually.\n\n"
                    "Command: /open_chat https://detail.1688.com/offer/123.html"
                ),
            }
        ]

    asyncio.run(run())
