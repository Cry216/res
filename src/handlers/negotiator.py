from __future__ import annotations

from urllib.parse import urlparse

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from src.core.telemetry import capture_exception
from src.services.anti_flood import (
    ProductResultWaitTimeout,
    ProductTaskSubmission,
    enqueue_supplier_negotiation_with_deduplication,
)
from src.services.negotiator_agent import SeniorTurnBasedNegotiatorAgent
from src.tasks.worker import estimate_negotiation_queue_position


router = Router(name="negotiator")


@router.message(Command("negotiate"))
async def negotiate_handler(message: Message) -> None:
    payload = _extract_command_payload(message.text)
    if not payload:
        await message.answer("Usage: /negotiate https://detail.1688.com/offer/... [| prompt]")
        return

    # Split by '|' if present to extract url and prompt
    if "|" in payload:
        url_part, prompt_part = payload.split("|", 1)
        product_url = url_part.strip()
        negotiation_prompt = prompt_part.strip()
    else:
        product_url = payload.strip()
        negotiation_prompt = None

    if not product_url or not _is_allowed_1688_url(product_url):
        await message.answer("Usage: /negotiate https://detail.1688.com/offer/... [| prompt]")
        return

    telegram_id = message.from_user.id if message.from_user else message.chat.id
    try:
        submission = await enqueue_supplier_negotiation_with_deduplication(
            telegram_id, 
            product_url,
            negotiation_prompt=negotiation_prompt
        )
        if submission.has_result:
            await message.answer(
                _format_cached_negotiation_result(submission),
                disable_web_page_preview=True,
            )
            return

        position = await estimate_negotiation_queue_position()
    except ProductResultWaitTimeout as exc:
        await capture_exception(
            exc,
            event="negotiate_duplicate_wait_timeout",
            telegram_id=telegram_id,
            extra={"product_url": product_url},
        )
        await message.answer(
            "This product is already being parsed. Please try again in a few minutes.",
            disable_web_page_preview=True,
        )
        return
    except Exception as exc:
        await capture_exception(
            exc,
            event="negotiate_enqueue_failed",
            telegram_id=telegram_id,
            extra={"product_url": product_url},
        )
        await message.answer("Could not queue the negotiation agent. Please try again later.")
        return

    queue_position = position if position is not None else 1
    await message.answer(
        "Agent is queued "
        f"(Position {queue_position}). "
        "You will receive the translated dialogue summary as soon as negotiations finish.",
        disable_web_page_preview=True,
    )


@router.message(Command("open_chat"))
async def open_chat_handler(message: Message) -> None:
    product_url = _extract_command_payload(message.text)
    if not product_url or not _is_allowed_1688_url(product_url):
        await message.answer("Usage: /open_chat https://detail.1688.com/offer/...")
        return

    telegram_id = message.from_user.id if message.from_user else message.chat.id
    await message.answer(
        "Opening the live browser chat. Finish the seller conversation there, then close "
        "the browser window to unlock your profile.",
        disable_web_page_preview=True,
    )

    try:
        await SeniorTurnBasedNegotiatorAgent().open_active_chat(
            telegram_id=telegram_id,
            product_url=product_url,
        )
    except Exception as exc:
        await capture_exception(
            exc,
            event="open_active_chat_failed",
            telegram_id=telegram_id,
            extra={"product_url": product_url},
        )
        await message.answer(
            "Could not open the live browser chat. Please make sure no other 1688 browser "
            "window is using this profile, then try again.",
            disable_web_page_preview=True,
        )
        return

    await message.answer(
        "Manual chat closed. Browser profile unlocked and autonomous continuation queued.",
        disable_web_page_preview=True,
    )


def _extract_command_payload(text: str | None) -> str:
    if not text:
        return ""
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _is_allowed_1688_url(raw_url: str) -> bool:
    parsed = urlparse(raw_url.strip())
    if parsed.scheme not in {"http", "https"}:
        return False
    hostname = (parsed.hostname or "").lower()
    return hostname == "1688.com" or hostname.endswith(".1688.com")


def _format_cached_negotiation_result(submission: ProductTaskSubmission) -> str:
    result = submission.result or {}
    if submission.status == "stale":
        source = "Cached negotiation result. Refreshing it in the background."
    elif submission.status == "cached":
        source = "Cached negotiation result."
    else:
        source = "Negotiation result is ready."
    status = str(result.get("status") or "completed")
    product_url = str(result.get("product_url") or submission.sanitized_url)
    summary = str(result.get("summary") or "No summary was cached for this product.")
    if len(summary) > 1_500:
        summary = f"{summary[:1_500].rstrip()}\n..."

    turn_count = result.get("turn_count")
    turn_line = f"\nTurns: {turn_count}" if turn_count is not None else ""

    return (
        f"{source}\n\n"
        f"Status: {status}{turn_line}\n"
        f"Product: {product_url}\n\n"
        "Translated dialogue summary:\n"
        f"{summary}"
    )
