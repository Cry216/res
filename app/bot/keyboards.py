from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def pending_product_search_keyboard(*, has_kaspi_photo: bool = True) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_kaspi_photo:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔎 Search using Kaspi photo",
                    callback_data="pending_search:kaspiphoto",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="⏭ Skip photo and search now",
                callback_data="pending_search:skip",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="❌ Cancel",
                callback_data="pending_search:cancel",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def analysis_actions_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔁 Проверить другой товар",
                    callback_data="check_another_product",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🇨🇳 Ссылки на поиск",
                    callback_data="show_search_links",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📸 Добавить фото",
                    callback_data="add_photo",
                ),
                InlineKeyboardButton(
                    text="💰 Маржа",
                    callback_data="show_margin",
                ),
            ],
        ]
    )
