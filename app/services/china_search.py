from __future__ import annotations

import re
from urllib.parse import quote_plus

from app.schemas.product import ChinaSearchQueries, KaspiProduct
from app.services.search.product_fingerprint import build_product_fingerprint
from app.services.search_query_builder import SearchQueryBuilder


TERM_MAPPING = {
    "рюкзак": ("backpack", "双肩包"),
    "черный": ("black", "黑色"),
    "черная": ("black", "黑色"),
    "черное": ("black", "黑色"),
    "текстиль": ("textile", "布料"),
    "школьный": ("school backpack", "书包"),
    "школьная": ("school backpack", "书包"),
    "ноутбук": ("laptop backpack", "电脑包"),
    "водонепроницаемый": ("waterproof", "防水"),
    "водонепроницаемая": ("waterproof", "防水"),
    "сумка": ("bag", "包"),
    "женский": ("women", "女"),
    "женская": ("women", "女"),
    "мужской": ("men", "男"),
    "мужская": ("men", "男"),
    "детский": ("kids", "儿童"),
    "детская": ("kids", "儿童"),
}

CATEGORY_WORDS = {
    "рюкзак": ("backpack", "双肩包"),
    "рюкзаки": ("backpack", "双肩包"),
    "backpack": ("backpack", "双肩包"),
    "сумка": ("bag", "包"),
    "сумки": ("bag", "包"),
    "bag": ("bag", "包"),
}

COLOR_WORDS = {
    "черный": ("black", "黑色"),
    "черная": ("black", "黑色"),
    "черное": ("black", "黑色"),
    "black": ("black", "黑色"),
}

MATERIAL_WORDS = {
    "текстиль": ("textile", "布料"),
    "textile": ("textile", "布料"),
}

ATTRIBUTE_WORDS = {
    "школьный": ("school backpack", "书包"),
    "школьная": ("school backpack", "书包"),
    "school": ("school backpack", "书包"),
    "ноутбук": ("laptop backpack", "电脑包"),
    "laptop": ("laptop backpack", "电脑包"),
    "водонепроницаемый": ("waterproof", "防水"),
    "водонепроницаемая": ("waterproof", "防水"),
    "waterproof": ("waterproof", "防水"),
    "женский": ("women", "女"),
    "женская": ("women", "女"),
    "мужской": ("men", "男"),
    "мужская": ("men", "男"),
    "детский": ("kids", "儿童"),
    "детская": ("kids", "儿童"),
}


def generate_china_queries(product: KaspiProduct) -> ChinaSearchQueries:
    query = SearchQueryBuilder().build(
        product_title=product.title,
        product_url=product.url,
        category=product.category,
    )
    if query.english_query:
        return _queries_from_query_lists(
            english_queries=[query.english_query, *query.english_alternative_queries],
            chinese_queries=[query.chinese_query, *query.chinese_alternative_queries],
        )

    fingerprint = build_product_fingerprint(product)
    return _queries_from_query_lists(
        english_queries=list(fingerprint.search_queries_en),
        chinese_queries=list(fingerprint.search_queries_zh),
    )


def generate_china_search_links(title: str, category: str | None = None) -> ChinaSearchQueries:
    query = SearchQueryBuilder().build(product_title=title, category=category)
    return _queries_from_query_lists(
        english_queries=[query.english_query, *query.english_alternative_queries],
        chinese_queries=[query.chinese_query, *query.chinese_alternative_queries],
    )


def _queries_from_query_lists(
    english_queries: list[str],
    chinese_queries: list[str],
) -> ChinaSearchQueries:
    english_queries = _unique_queries(english_queries) or ["wholesale product"]
    chinese_queries = _unique_queries(chinese_queries) or ["批发 商品"]
    encoded_english_query = quote_plus(english_queries[0])
    encoded_chinese_query = quote_plus(chinese_queries[0])

    return ChinaSearchQueries(
        english_queries=english_queries,
        chinese_queries=chinese_queries,
        aliexpress_url=f"https://www.aliexpress.com/wholesale?SearchText={encoded_english_query}",
        alibaba_url=f"https://www.alibaba.com/trade/search?SearchText={encoded_english_query}",
        url_1688=f"https://s.1688.com/selloffer/offer_search.htm?keywords={encoded_chinese_query}",
    )


def _build_queries(title: str, category: str | None = None) -> ChinaSearchQueries:
    parts = _extract_query_parts(title=title, category=category)
    english_queries = _build_english_queries(parts, title)
    chinese_queries = _build_chinese_queries(parts)
    encoded_english_query = quote_plus(english_queries[0])
    encoded_chinese_query = quote_plus(chinese_queries[0])

    return ChinaSearchQueries(
        english_queries=english_queries,
        chinese_queries=chinese_queries,
        aliexpress_url=f"https://www.aliexpress.com/wholesale?SearchText={encoded_english_query}",
        alibaba_url=f"https://www.alibaba.com/trade/search?SearchText={encoded_english_query}",
        url_1688=f"https://s.1688.com/selloffer/offer_search.htm?keywords={encoded_chinese_query}",
    )


def _build_english_queries(parts: dict[str, str | list[str]], title: str) -> list[str]:
    color = str(parts["color_en"])
    material = str(parts["material_en"])
    category = str(parts["category_en"])
    attributes = list(parts["attributes_en"])
    queries: list[str] = []

    if category == "backpack" and color == "black":
        queries.extend(
            [
                "black textile backpack" if material == "textile" else "black backpack",
                "black school backpack",
                "black casual backpack",
                "black laptop backpack",
            ]
        )
    elif category:
        base_parts = [color, material, category]
        queries.append(" ".join(part for part in base_parts if part))

        for attribute in attributes:
            if attribute.endswith(category):
                queries.append(" ".join(part for part in [color, attribute] if part))
            else:
                queries.append(" ".join(part for part in [color, attribute, category] if part))

    for english, _ in _mapped_terms_from_title(title):
        if english and english not in queries:
            queries.append(english)

    if category and category not in queries:
        queries.append(category)

    if not queries:
        queries.append(_fallback_english_query(title))

    return _unique_queries(queries)


def _build_chinese_queries(parts: dict[str, str | list[str]]) -> list[str]:
    color = str(parts["color_cn"])
    category = str(parts["category_cn"])
    attributes = list(parts["attributes_cn"])
    queries: list[str] = []

    if category == "双肩包" and color == "黑色":
        queries.extend(
            [
                "黑色 双肩包",
                "黑色 书包",
                "黑色 电脑包",
                "黑色 休闲背包",
            ]
        )
    elif category:
        queries.append(" ".join(part for part in [color, category] if part))

        for attribute in attributes:
            queries.append(" ".join(part for part in [color, attribute, category] if part))

    if category and category not in queries:
        queries.append(category)

    if not queries:
        queries.append("批发 商品")

    return _unique_queries(queries)


def _extract_query_parts(title: str, category: str | None = None) -> dict[str, str | list[str]]:
    source = f"{title} {category or ''}".lower().replace("ё", "е")
    tokens = re.findall(r"[a-zа-я0-9]+|[\u4e00-\u9fff]+", source)
    color_en = ""
    color_cn = ""
    material_en = ""
    material_cn = ""
    category_en = ""
    category_cn = ""
    attributes_en: list[str] = []
    attributes_cn: list[str] = []

    for token in tokens:
        if token in COLOR_WORDS and not color_en:
            color_en, color_cn = COLOR_WORDS[token]

        if token in MATERIAL_WORDS and not material_en:
            material_en, material_cn = MATERIAL_WORDS[token]

        if token in CATEGORY_WORDS and not category_en:
            category_en, category_cn = CATEGORY_WORDS[token]

        if token in ATTRIBUTE_WORDS:
            attribute_en, attribute_cn = ATTRIBUTE_WORDS[token]
            if attribute_en not in attributes_en:
                attributes_en.append(attribute_en)
            if attribute_cn not in attributes_cn:
                attributes_cn.append(attribute_cn)

    if not category_en and "рюкзак" in source:
        category_en, category_cn = "backpack", "双肩包"

    if not category_en and "сумк" in source:
        category_en, category_cn = "bag", "包"

    if not color_en and "черн" in source:
        color_en, color_cn = "black", "黑色"

    if not material_en and "текстил" in source:
        material_en, material_cn = "textile", "布料"

    return {
        "color_en": color_en,
        "color_cn": color_cn,
        "material_en": material_en,
        "material_cn": material_cn,
        "category_en": category_en,
        "category_cn": category_cn,
        "attributes_en": attributes_en,
        "attributes_cn": attributes_cn,
    }


def _mapped_terms_from_title(title: str) -> list[tuple[str, str]]:
    normalized = title.lower().replace("ё", "е")
    result: list[tuple[str, str]] = []

    for ru_word, pair in TERM_MAPPING.items():
        if ru_word in normalized:
            result.append(pair)

    return result


def _fallback_english_query(title: str) -> str:
    mapped = [english for english, _ in _mapped_terms_from_title(title) if english]
    if mapped:
        return " ".join(mapped[:4])

    latin_tokens = re.findall(r"[a-z]+", title.lower())
    if latin_tokens:
        return " ".join(latin_tokens[:4])

    return "wholesale product"


def _unique_queries(queries: list[str]) -> list[str]:
    unique: list[str] = []

    for query in queries:
        normalized = re.sub(r"\s+", " ", query).strip()
        if normalized and normalized not in unique:
            unique.append(normalized)

    return unique
