from __future__ import annotations

import re

from app.services.image_similarity import calculate_image_similarity, download_image_bytes


TEXT_FALLBACK_REASON = "совпадает тип товара и цвет, фото нужно проверить"
LOW_SIMILARITY_REASON = "низкая похожесть, нужна ручная проверка"


async def score_candidate_match(kaspi_product, candidate) -> tuple[int, str]:
    kaspi_title = _value(kaspi_product, "title") or ""
    candidate_title = _value(candidate, "title") or ""
    category = _value(kaspi_product, "category")
    candidate_price = _value(candidate, "price")

    image_similarity = await _score_images(
        _value(kaspi_product, "image_url"),
        _value(candidate, "image_url"),
    )
    text_points, text_details = _calculate_text_points(
        kaspi_title=kaspi_title,
        candidate_title=candidate_title,
        category=category,
        price=candidate_price,
    )

    if image_similarity is None:
        score = _text_fallback_score(text_points)
        return score, _build_text_reason(score, text_details)

    image_points = round(image_similarity * 0.5)
    score = min(image_points + text_points, 95)

    return score, _build_image_reason(
        score=score,
        image_similarity=image_similarity,
        details=text_details,
    )


def calculate_text_similarity(
    kaspi_title: str,
    candidate_title: str,
    category: str | None,
    price: str | None = None,
) -> tuple[int, str]:
    text_points, details = _calculate_text_points(
        kaspi_title=kaspi_title,
        candidate_title=candidate_title,
        category=category,
        price=price,
    )
    score = _text_fallback_score(text_points)
    return score, _build_text_reason(score, details)


async def _score_images(kaspi_image_url: str | None, candidate_image_url: str | None) -> int | None:
    if not kaspi_image_url or not candidate_image_url:
        return None

    kaspi_image = await download_image_bytes(kaspi_image_url)
    if not kaspi_image:
        return None

    candidate_image = await download_image_bytes(candidate_image_url)
    if not candidate_image:
        return None

    return calculate_image_similarity(kaspi_image, candidate_image)


def _text_fallback_score(text_points: int) -> int:
    return min(round(text_points * 1.7), 85)


def _calculate_text_points(
    *,
    kaspi_title: str,
    candidate_title: str,
    category: str | None,
    price: str | None,
) -> tuple[int, dict[str, bool | int]]:
    kaspi_text = f"{kaspi_title} {category or ''}"
    kaspi_features = _extract_features(kaspi_text)
    candidate_features = _extract_features(candidate_title)

    category_points, category_matches = _category_points(kaspi_features, candidate_features)
    color_matches = bool(kaspi_features["colors"] & candidate_features["colors"])
    material_matches = bool(kaspi_features["materials"] & candidate_features["materials"])
    attribute_matches = bool(kaspi_features["attributes"] & candidate_features["attributes"])
    title_points = _title_overlap_points(kaspi_title, candidate_title)
    data_quality_points = _data_quality_points(price=price, candidate_title=candidate_title)
    attribute_points = _attribute_points(
        color_matches=color_matches,
        material_matches=material_matches,
        attribute_matches=attribute_matches,
    )
    score = category_points + attribute_points + title_points + data_quality_points

    return min(score, 50), {
        "category_matches": category_matches,
        "color_matches": color_matches,
        "material_matches": material_matches,
        "attribute_matches": attribute_matches,
        "has_price": bool(price),
        "title_points": title_points,
    }


def _category_points(
    left: dict[str, set[str]],
    right: dict[str, set[str]],
) -> tuple[int, bool]:
    overlap = left["categories"] & right["categories"]
    if overlap:
        return 20, True

    bag_like = {"backpack", "bag"}
    if left["categories"] & bag_like and right["categories"] & bag_like:
        return 15, True

    return 0, False


def _title_overlap_points(kaspi_title: str, candidate_title: str) -> int:
    kaspi_tokens = _normalized_tokens(kaspi_title)
    candidate_tokens = _normalized_tokens(candidate_title)

    if not kaspi_tokens or not candidate_tokens:
        return 0

    overlap = kaspi_tokens & candidate_tokens
    ratio = (2 * len(overlap)) / (len(kaspi_tokens) + len(candidate_tokens))

    return min(10, round(ratio * 10))


def _attribute_points(
    *,
    color_matches: bool,
    material_matches: bool,
    attribute_matches: bool,
) -> int:
    score = 0

    if color_matches:
        score += 6

    if material_matches:
        score += 4

    if attribute_matches:
        score += 5

    return min(score, 15)


def _data_quality_points(*, price: str | None, candidate_title: str) -> int:
    score = 0

    if price:
        score += 3

    if len(candidate_title.strip()) >= 10:
        score += 1

    if _normalized_tokens(candidate_title):
        score += 1

    return min(score, 5)


def _build_image_reason(
    *,
    score: int,
    image_similarity: int,
    details: dict[str, bool | int],
) -> str:
    if image_similarity >= 70 and details["category_matches"]:
        return "высокая похожесть по фото и категории"

    if details["category_matches"] and (details["color_matches"] or details["material_matches"]):
        return "совпадает тип товара и цвет, фото нужно проверить"

    if details["has_price"] and details["category_matches"]:
        return "есть цена и похожая категория, но дизайн может отличаться"

    if score >= 45:
        return "есть частичное совпадение, но фото и характеристики нужно проверить"

    return LOW_SIMILARITY_REASON


def _build_text_reason(score: int, details: dict[str, bool | int]) -> str:
    if details["category_matches"] and (details["color_matches"] or details["material_matches"]):
        return "совпадает тип товара и цвет, фото нужно проверить"

    if details["has_price"] and details["category_matches"]:
        return "есть цена и похожая категория, но дизайн может отличаться"

    if score >= 45:
        return "похожая категория, но дизайн может отличаться"

    return LOW_SIMILARITY_REASON


def _extract_features(text: str) -> dict[str, set[str]]:
    normalized = _normalize_text(text)
    categories: set[str] = set()
    colors: set[str] = set()
    materials: set[str] = set()
    attributes: set[str] = set()

    category_groups = {
        "backpack": [
            "рюкзак",
            "backpack",
            "bagpack",
            "school bag",
            "laptop bag",
            "mochila",
            "plecak",
            "rucksack",
            "knapsack",
            "双肩包",
            "书包",
            "电脑包",
        ],
        "bag": ["сумка", "bag", "包"],
        "phone_case": ["чехол", "phone case", "手机壳"],
        "shoes": ["обувь", "кроссовки", "shoes", "sneakers", "鞋"],
        "toy": ["игрушка", "toy", "玩具"],
        "watch": ["часы", "watch", "手表"],
        "headphones": ["наушники", "headphones", "earbuds", "耳机"],
    }
    color_groups = {
        "black": ["черн", "чёрн", "black", "czarny", "negro", "黑色"],
        "white": ["бел", "white", "blanco", "biały", "白色"],
        "red": ["красн", "red", "rojo", "czerwony", "红色"],
        "blue": ["син", "голуб", "blue", "azul", "niebieski", "蓝色"],
        "green": ["зелен", "green", "verde", "zielony", "绿色"],
        "gray": ["сер", "grey", "gray", "gris", "szary", "灰色"],
        "beige": ["беж", "beige", "米色"],
        "brown": ["корич", "brown", "marron", "brązowy", "棕色"],
        "pink": ["роз", "pink", "rosa", "różowy", "粉色"],
        "yellow": ["желт", "yellow", "amarillo", "żółty", "黄色"],
    }
    material_groups = {
        "textile": ["текстиль", "textile", "fabric", "cloth", "polyester", "nylon", "布料"],
        "leather": ["кожа", "leather", "pu", "экокожа", "皮革"],
        "plastic": ["пластик", "plastic", "abs", "пвх", "pvc", "塑料"],
        "metal": ["металл", "metal", "steel", "aluminum", "金属"],
        "silicone": ["силикон", "silicone", "硅胶"],
        "cotton": ["хлопок", "cotton", "棉"],
    }
    attribute_groups = {
        "school": ["школь", "school", "student", "ученик", "书包"],
        "laptop": ["ноутбук", "laptop", "computer", "компьютер", "电脑包"],
        "travel": ["travel", "турист", "дорож", "旅行"],
        "waterproof": ["водонепроница", "waterproof", "防水"],
    }

    _collect_feature_matches(normalized, category_groups, categories)
    _collect_feature_matches(normalized, color_groups, colors)
    _collect_feature_matches(normalized, material_groups, materials)
    _collect_feature_matches(normalized, attribute_groups, attributes)

    return {
        "categories": categories,
        "colors": colors,
        "materials": materials,
        "attributes": attributes,
    }


def _collect_feature_matches(text: str, groups: dict[str, list[str]], target: set[str]) -> None:
    for feature, keywords in groups.items():
        if any(keyword in text for keyword in keywords):
            target.add(feature)


def _normalized_tokens(text: str) -> set[str]:
    normalized = _normalize_text(text)
    replacements = {
        "рюкзак": "backpack",
        "рюкзаки": "backpack",
        "backpack": "backpack",
        "bagpack": "backpack",
        "mochila": "backpack",
        "plecak": "backpack",
        "rucksack": "backpack",
        "knapsack": "backpack",
        "сумка": "bag",
        "сумки": "bag",
        "bag": "bag",
        "черный": "black",
        "черная": "black",
        "черное": "black",
        "чёрный": "black",
        "чёрная": "black",
        "чёрное": "black",
        "czarny": "black",
        "negro": "black",
        "black": "black",
        "текстиль": "textile",
        "textile": "textile",
        "fabric": "textile",
        "cloth": "textile",
        "школьный": "school",
        "школьная": "school",
        "school": "school",
        "ноутбук": "laptop",
        "laptop": "laptop",
        "computer": "laptop",
    }
    phrase_replacements = {
        "school bag": "backpack",
        "laptop bag": "backpack",
        "双肩包": "backpack",
        "书包": "backpack",
        "电脑包": "backpack",
        "黑色": "black",
    }
    tokens = set(re.findall(r"[a-zа-я0-9]+|[\u4e00-\u9fff]+", normalized))
    mapped = {replacements.get(token, token) for token in tokens}

    for phrase, mapped_token in phrase_replacements.items():
        if phrase in normalized:
            mapped.add(mapped_token)

    return {token for token in mapped if len(token) >= 3}


def _normalize_text(text: str) -> str:
    return (text or "").lower().replace("ё", "е")


def _value(source, attribute: str):
    if isinstance(source, dict):
        return source.get(attribute)

    return getattr(source, attribute, None)
