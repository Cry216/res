from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.domain.models import ProductCandidate


def product_results_keyboard(
    *,
    job_id: int | None,
    candidates: list[ProductCandidate],
    start_index: int = 0,
    limit: int = 5,
) -> InlineKeyboardMarkup | None:
    if job_id is None or not candidates:
        return None

    rows: list[list[InlineKeyboardButton]] = []
    visible = candidates[start_index : start_index + limit]
    for offset, candidate in enumerate(visible, start=start_index):
        rows.append(
            [
                InlineKeyboardButton(text=f"Открыть товар #{offset + 1}", url=candidate.url),
                InlineKeyboardButton(text=f"Не тот товар #{offset + 1}", callback_data=f"product_bad:{job_id}:{offset}"),
            ]
        )

    if len(candidates) > start_index + limit:
        rows.append(
            [
                InlineKeyboardButton(text="Показать ещё", callback_data=f"product_more:{job_id}:{start_index + limit}"),
            ]
        )

    return InlineKeyboardMarkup(inline_keyboard=rows)
