from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ProductFingerprint:
    source_title: str
    clean_title: str
    category: str | None
    product_type: str | None
    color: str | None
    material: str | None
    brand: str | None
    image_url: str | None
    kaspi_price_kzt: int | None
    keywords_ru: tuple[str, ...]
    keywords_en: tuple[str, ...]
    keywords_zh: tuple[str, ...]
    search_queries_en: tuple[str, ...]
    search_queries_zh: tuple[str, ...]


PRODUCT_TYPE_RULES = (
    {
        "product_type": "backpacks_bags",
        "markers": ("рюкзак", "сумк", "backpack", "bag", "портфель"),
        "ru": ("рюкзак", "сумка"),
        "en": ("backpack", "bag"),
        "zh": ("双肩包", "包"),
    },
    {
        "product_type": "clothes_shoes",
        "markers": ("одеж", "куртк", "футболк", "обув", "кроссов", "ботин", "shoes", "sneakers"),
        "ru": ("одежда", "обувь"),
        "en": ("clothing", "shoes"),
        "zh": ("服装", "鞋"),
    },
    {
        "product_type": "electronics_accessories",
        "markers": ("телефон", "чехол", "наушник", "кабель", "заряд", "phone", "case", "headphones"),
        "ru": ("электроника", "аксессуары"),
        "en": ("electronics accessories", "phone accessories"),
        "zh": ("电子配件", "手机配件"),
    },
    {
        "product_type": "home_goods",
        "markers": ("органайзер", "полк", "коврик", "декор", "home", "storage", "organizer"),
        "ru": ("товары для дома",),
        "en": ("home goods", "storage organizer"),
        "zh": ("家居用品", "收纳"),
    },
    {
        "product_type": "kitchen_household",
        "markers": ("кухн", "посуда", "сковород", "кастрюл", "контейнер", "kitchen"),
        "ru": ("кухня", "посуда"),
        "en": ("kitchen household", "kitchenware"),
        "zh": ("厨房用品", "厨具"),
    },
    {
        "product_type": "beauty",
        "markers": ("космет", "крем", "макияж", "маникюр", "beauty", "cosmetic"),
        "ru": ("красота", "косметика"),
        "en": ("beauty product", "cosmetics"),
        "zh": ("美妆", "化妆品"),
    },
    {
        "product_type": "drying_racks_appliances",
        "markers": ("сушил", "сушилка", "пылесос", "чайник", "утюг", "appliance", "drying rack"),
        "ru": ("сушилка", "бытовая техника"),
        "en": ("drying rack", "household appliance"),
        "zh": ("晾衣架", "家用电器"),
    },
)

EXPENSIVE_ITEM_PRICE_KZT = 150_000

COLOR_RULES = (
    ("black", "черный", "黑色", ("черн", "чёрн", "black")),
    ("white", "белый", "白色", ("бел", "white")),
    ("red", "красный", "红色", ("красн", "red")),
    ("blue", "синий", "蓝色", ("син", "голуб", "blue")),
    ("green", "зеленый", "绿色", ("зелен", "green")),
    ("gray", "серый", "灰色", ("сер", "grey", "gray")),
    ("beige", "бежевый", "米色", ("беж", "beige")),
    ("brown", "коричневый", "棕色", ("корич", "brown")),
    ("pink", "розовый", "粉色", ("роз", "pink")),
    ("yellow", "желтый", "黄色", ("желт", "yellow")),
)

MATERIAL_RULES = (
    ("textile", "текстиль", "布料", ("текстил", "textile", "fabric", "cloth", "polyester", "nylon")),
    ("leather", "кожа", "皮革", ("кожа", "leather", "экокожа", "pu")),
    ("plastic", "пластик", "塑料", ("пластик", "plastic", "abs", "пвх", "pvc")),
    ("metal", "металл", "金属", ("металл", "metal", "steel", "aluminum")),
    ("silicone", "силикон", "硅胶", ("силикон", "silicone")),
    ("cotton", "хлопок", "棉", ("хлопок", "cotton")),
)

STOPWORDS_RU = {
    "для",
    "или",
    "при",
    "без",
    "под",
    "над",
    "товар",
    "kaspi",
    "купить",
    "цена",
}
GENERIC_BRAND_TOKENS = STOPWORDS_RU | {
    "рюкзак",
    "рюкзаки",
    "сумка",
    "сумки",
    "черный",
    "черная",
    "черное",
    "текстиль",
    "backpack",
    "bag",
    "school",
    "laptop",
}


def build_product_fingerprint(kaspi_product: Any) -> ProductFingerprint:
    source_title = str(getattr(kaspi_product, "title", None) or "Товар Kaspi")
    category = getattr(kaspi_product, "category", None)
    image_url = getattr(kaspi_product, "image_url", None)
    kaspi_price_kzt = getattr(kaspi_product, "price_kzt", None)
    clean_title = _clean_title(source_title)
    haystack = _normalize_text(f"{clean_title} {category or ''}")
    product_type = _detect_product_type(haystack, kaspi_price_kzt)
    color_en, color_ru, color_zh = _detect_attribute(haystack, COLOR_RULES)
    material_en, material_ru, material_zh = _detect_attribute(haystack, MATERIAL_RULES)
    brand = _extract_brand(source_title)
    type_ru, type_en, type_zh = _product_type_keywords(product_type)
    title_keywords_ru = _meaningful_ru_tokens(clean_title)

    keywords_ru = _unique(
        [
            *(type_ru or ()),
            color_ru,
            material_ru,
            *title_keywords_ru,
        ]
    )
    keywords_en = _unique(
        [
            _brand_for_english_query(brand),
            color_en,
            material_en,
            *(type_en or ()),
        ]
    )
    keywords_zh = _unique(
        [
            color_zh,
            material_zh,
            *(type_zh or ()),
        ]
    )

    return ProductFingerprint(
        source_title=source_title,
        clean_title=clean_title,
        category=category,
        product_type=product_type,
        color=color_en,
        material=material_en,
        brand=brand,
        image_url=image_url,
        kaspi_price_kzt=kaspi_price_kzt if isinstance(kaspi_price_kzt, int) else None,
        keywords_ru=tuple(keywords_ru),
        keywords_en=tuple(keywords_en),
        keywords_zh=tuple(keywords_zh),
        search_queries_en=tuple(_build_english_queries(brand, color_en, material_en, type_en, keywords_en)),
        search_queries_zh=tuple(_build_chinese_queries(color_zh, material_zh, type_zh, keywords_zh)),
    )


def _detect_product_type(haystack: str, price_kzt: Any) -> str | None:
    for rule in PRODUCT_TYPE_RULES:
        if any(marker in haystack for marker in rule["markers"]):
            return str(rule["product_type"])

    if isinstance(price_kzt, int) and price_kzt >= EXPENSIVE_ITEM_PRICE_KZT:
        return "expensive_items"

    return None


def _product_type_keywords(product_type: str | None) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    if product_type == "expensive_items":
        return ("дорогой товар",), ("premium product", "wholesale product"), ("高价商品", "批发商品")

    for rule in PRODUCT_TYPE_RULES:
        if rule["product_type"] == product_type:
            return tuple(rule["ru"]), tuple(rule["en"]), tuple(rule["zh"])

    return (), ("wholesale product",), ("批发商品",)


def _detect_attribute(
    haystack: str,
    rules: tuple[tuple[str, str, str, tuple[str, ...]], ...],
) -> tuple[str | None, str | None, str | None]:
    for english, russian, chinese, markers in rules:
        if any(marker in haystack for marker in markers):
            return english, russian, chinese

    return None, None, None


def _build_english_queries(
    brand: str | None,
    color: str | None,
    material: str | None,
    type_keywords: tuple[str, ...],
    keywords: list[str],
) -> list[str]:
    product = type_keywords[0] if type_keywords else "wholesale product"
    brand_query = _brand_for_english_query(brand)
    queries = [
        _join_query([brand_query, color, material, product]),
        _join_query([color, material, product]),
        _join_query([color, product]),
        _join_query([product, "wholesale"]),
        _join_query(keywords[:5]),
    ]
    return _unique([query for query in queries if query]) or ["wholesale product"]


def _build_chinese_queries(
    color: str | None,
    material: str | None,
    type_keywords: tuple[str, ...],
    keywords: list[str],
) -> list[str]:
    product = type_keywords[0] if type_keywords else "批发商品"
    queries = [
        _join_query([color, material, product]),
        _join_query([color, product]),
        _join_query([product, "批发"]),
        _join_query(keywords[:5]),
    ]
    return _unique([query for query in queries if query]) or ["批发 商品"]


def _meaningful_ru_tokens(text: str) -> list[str]:
    tokens = re.findall(r"[а-яёa-z0-9]+", text.lower().replace("ё", "е"))
    result: list[str] = []

    for token in tokens:
        if len(token) < 3 or token in STOPWORDS_RU or token.isdigit():
            continue
        result.append(token)
        if len(result) >= 6:
            break

    return _unique(result)


def _extract_brand(source_title: str) -> str | None:
    for token in re.findall(r"[A-Za-z][A-Za-z0-9-]{1,}|[А-ЯЁ][А-ЯЁа-яё0-9-]{2,}", source_title):
        normalized = token.lower().replace("ё", "е")
        if normalized in GENERIC_BRAND_TOKENS:
            continue
        if token.isdigit():
            continue
        return token.strip()

    return None


def _brand_for_english_query(brand: str | None) -> str | None:
    if not brand or not re.search(r"[a-z]", brand, flags=re.IGNORECASE):
        return None

    return brand


def _clean_title(title: str) -> str:
    value = re.sub(r"\s+", " ", title or "").strip()
    value = re.sub(r"\s*\|\s*Kaspi\.kz.*$", "", value, flags=re.IGNORECASE)
    value = re.sub(r"^купить\s+", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\s+купить\s+.*$", "", value, flags=re.IGNORECASE)
    return value or "Товар Kaspi"


def _normalize_text(text: str) -> str:
    return (text or "").lower().replace("ё", "е")


def _join_query(parts: list[str | None] | tuple[str | None, ...]) -> str:
    return re.sub(r"\s+", " ", " ".join(part for part in parts if part)).strip()


def _unique(values: list[str | None]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()

    for value in values:
        normalized = re.sub(r"\s+", " ", value or "").strip()
        if not normalized or normalized.lower() in seen:
            continue
        seen.add(normalized.lower())
        result.append(normalized)

    return result
