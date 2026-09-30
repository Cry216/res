from __future__ import annotations


def generate_seller_insights(
    category: str | None,
    title: str | None,
) -> list[str]:
    normalized = _normalize(category, title)

    if _looks_like_backpack(normalized):
        return [
            "понятный массовый спрос: школа, работа, поездки",
            "товар легко сравнивать по фото и характеристикам",
            "можно искать модели с фишкой: USB, защита от кражи, ноутбук",
            "подходит для теста небольшими партиями",
        ]

    if _looks_like_bag(normalized):
        return [
            "понятный спрос на каждый день",
            "товар легко сравнивать по фото, размеру и материалу",
            "можно искать варианты с необычным дизайном",
        ]

    return [
        "можно проверить спрос через цену и похожие карточки Kaspi",
        "товар подходит для ручного сравнения с китайскими поставщиками",
        "лучше искать варианты с явным отличием по цене или комплектации",
    ]


def generate_better_search_suggestions(
    category: str | None,
    title: str | None,
) -> list[str]:
    normalized = _normalize(category, title)

    if _looks_like_backpack(normalized):
        return [
            "рюкзак с USB-портом",
            "антивор-рюкзак",
            "рюкзак для ноутбука",
            "водонепроницаемый рюкзак",
            "вакуумный рюкзак",
        ]

    if _looks_like_bag(normalized):
        return [
            "сумка через плечо",
            "водонепроницаемая сумка",
            "дорожная сумка",
            "сумка для ноутбука",
        ]

    base = (category or title or "товар").strip()
    return [
        f"{base} оптом",
        f"{base} с улучшенной комплектацией",
        f"{base} премиум качество",
    ]


def _normalize(category: str | None, title: str | None) -> str:
    return f"{category or ''} {title or ''}".lower().replace("ё", "е")


def _looks_like_backpack(value: str) -> bool:
    return any(marker in value for marker in ("рюкзак", "backpack", "schoolbag"))


def _looks_like_bag(value: str) -> bool:
    return any(marker in value for marker in ("сумк", "bag"))
