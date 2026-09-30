from __future__ import annotations

import re
from dataclasses import dataclass, field


KNOWN_BRANDS = {
    "adidas",
    "apple",
    "asus",
    "bosch",
    "dyson",
    "honor",
    "hp",
    "huawei",
    "jbl",
    "lenovo",
    "lg",
    "merrell",
    "nike",
    "philips",
    "puma",
    "reebok",
    "samsung",
    "sony",
    "xiaomi",
}

COLOR_WORDS = {
    "black": ("black", "黑色"),
    "черный": ("black", "黑色"),
    "чёрный": ("black", "黑色"),
    "черная": ("black", "黑色"),
    "чёрная": ("black", "黑色"),
    "черное": ("black", "黑色"),
    "чёрное": ("black", "黑色"),
    "черные": ("black", "黑色"),
    "чёрные": ("black", "黑色"),
    "chernyi": ("black", "黑色"),
    "cherniy": ("black", "黑色"),
    "white": ("white", "白色"),
    "белый": ("white", "白色"),
    "белая": ("white", "白色"),
    "red": ("red", "红色"),
    "красный": ("red", "红色"),
    "blue": ("blue", "蓝色"),
    "синий": ("blue", "蓝色"),
    "green": ("green", "绿色"),
    "зеленый": ("green", "绿色"),
    "grey": ("gray", "灰色"),
    "gray": ("gray", "灰色"),
    "серый": ("gray", "灰色"),
    "brown": ("brown", "棕色"),
    "коричневый": ("brown", "棕色"),
}


@dataclass(frozen=True, slots=True)
class SearchQueryResult:
    detected_category: str | None
    english_query: str
    english_alternative_queries: list[str]
    chinese_query: str
    chinese_alternative_queries: list[str]
    debug_reason: str
    brand: str | None = None
    color: str | None = None
    attributes: list[str] = field(default_factory=list)
    risk_flags: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class CategoryRule:
    name: str
    keywords: tuple[str, ...]
    default_english_item: str
    default_chinese_item: str
    english_alternatives: tuple[str, ...]
    chinese_alternatives: tuple[str, ...]
    item_keywords: tuple[tuple[tuple[str, ...], str, str], ...] = ()

    def match_item(self, haystack: str) -> tuple[str, str]:
        for keywords, english_item, chinese_item in self.item_keywords:
            if any(keyword in haystack for keyword in keywords):
                return english_item, chinese_item
        return self.default_english_item, self.default_chinese_item


CATEGORY_RULES = (
    CategoryRule(
        name="shoes",
        keywords=(
            "кроссовки",
            "аяқ киім",
            "обувь",
            "ботинки",
            "туфли",
            "сандалии",
            "shoes",
            "sneakers",
            "boots",
        ),
        default_english_item="sneakers",
        default_chinese_item="运动鞋",
        english_alternatives=("hiking shoes", "trail sneakers", "outdoor shoes"),
        chinese_alternatives=("运动鞋", "徒步鞋", "男士 运动鞋"),
        item_keywords=(
            (("ботинки", "boots"), "boots", "靴子"),
            (("сандалии", "sandals"), "sandals", "凉鞋"),
            (("туфли",), "shoes", "皮鞋"),
            (("hiking", "trekking", "trail", "турист", "поход"), "hiking shoes", "徒步鞋"),
        ),
    ),
    CategoryRule(
        name="backpack_bags",
        keywords=("рюкзак", "сумка", "портфель", "backpack", "bag"),
        default_english_item="backpack",
        default_chinese_item="双肩包",
        english_alternatives=("school backpack", "laptop backpack", "casual backpack"),
        chinese_alternatives=("双肩包", "电脑背包", "书包"),
        item_keywords=(
            (("сумка", "bag"), "bag", "包"),
            (("портфель", "briefcase"), "briefcase", "公文包"),
            (("ноутбук", "laptop"), "laptop backpack", "电脑背包"),
            (("школь", "school"), "school backpack", "书包"),
        ),
    ),
    CategoryRule(
        name="clothing",
        keywords=(
            "футболка",
            "худи",
            "кофта",
            "куртка",
            "штаны",
            "платье",
            "одежда",
            "t-shirt",
            "hoodie",
            "jacket",
            "pants",
            "dress",
        ),
        default_english_item="apparel",
        default_chinese_item="服装",
        english_alternatives=("casual wear", "fashion apparel", "clothes"),
        chinese_alternatives=("服装", "休闲服", "衣服"),
        item_keywords=(
            (("футболка", "t-shirt", "tshirt"), "t-shirt", "T恤"),
            (("худи", "hoodie"), "hoodie", "卫衣"),
            (("кофта", "sweatshirt"), "sweatshirt", "卫衣"),
            (("куртка", "jacket"), "jacket", "夹克"),
            (("штаны", "pants", "trousers"), "pants", "裤子"),
            (("платье", "dress"), "dress", "连衣裙"),
        ),
    ),
    CategoryRule(
        name="electronics",
        keywords=(
            "наушники",
            "телефон",
            "зарядка",
            "кабель",
            "power bank",
            "earbuds",
            "phone",
            "charger",
            "cable",
        ),
        default_english_item="electronics accessory",
        default_chinese_item="电子配件",
        english_alternatives=("electronics accessory", "phone accessory", "mobile accessory"),
        chinese_alternatives=("电子配件", "手机配件", "数码配件"),
        item_keywords=(
            (("наушники", "earbuds", "headphones"), "earbuds", "耳机"),
            (("телефон", "phone case", "чехол"), "phone case", "手机壳"),
            (("зарядка", "charger"), "charger", "充电器"),
            (("кабель", "cable"), "charging cable", "数据线"),
            (("power bank", "пауэрбанк"), "power bank", "充电宝"),
        ),
    ),
    CategoryRule(
        name="home_kitchen",
        keywords=("посуда", "кастрюля", "сковорода", "лампа", "органайзер", "kitchen", "pan", "lamp"),
        default_english_item="kitchen product",
        default_chinese_item="厨房用品",
        english_alternatives=("home product", "kitchen product", "household item"),
        chinese_alternatives=("厨房用品", "家居用品", "收纳"),
        item_keywords=(
            (("кастрюля", "pot"), "cooking pot", "锅"),
            (("сковорода", "pan"), "frying pan", "锅"),
            (("лампа", "lamp"), "lamp", "灯"),
            (("органайзер", "organizer"), "organizer", "收纳"),
            (("посуда",), "kitchenware", "厨房用品"),
        ),
    ),
    CategoryRule(
        name="toys",
        keywords=("игрушка", "конструктор", "lego", "toy"),
        default_english_item="toy",
        default_chinese_item="玩具",
        english_alternatives=("kids toy", "building blocks", "educational toy"),
        chinese_alternatives=("玩具", "积木", "儿童玩具"),
        item_keywords=(
            (("конструктор", "lego", "blocks"), "building blocks", "积木"),
        ),
    ),
)


class SearchQueryBuilder:
    def build(
        self,
        *,
        product_title: str | None,
        product_url: str | None = None,
        category: str | None = None,
        brand: str | None = None,
        color: str | None = None,
        attributes: list[str] | None = None,
    ) -> SearchQueryResult:
        title = _clean_query_text(product_title or "")
        attributes = [item for item in (attributes or []) if item]
        haystack = _normalize_haystack(" ".join([title, category or "", product_url or "", *attributes]))
        category_rule = _detect_category_rule(haystack)
        detected_brand = brand or _detect_brand(title)
        detected_color, chinese_color = _detect_color(" ".join([title, category or "", *attributes]))
        if color:
            detected_color = color
            chinese_color = COLOR_WORDS.get(color.lower(), (color, ""))[1]

        if not category_rule:
            fallback_query = _clean_query_text(" ".join(part for part in [detected_brand, detected_color, title] if part))
            fallback_query = fallback_query or "product"
            return SearchQueryResult(
                detected_category=None,
                english_query=fallback_query,
                english_alternative_queries=_unique_queries([title, fallback_query]),
                chinese_query=fallback_query,
                chinese_alternative_queries=[],
                debug_reason="unknown_category_used_cleaned_title",
                brand=detected_brand,
                color=detected_color,
                attributes=attributes,
                risk_flags=["unknown_category"],
            )

        english_item, chinese_item = category_rule.match_item(haystack)
        english_parts = [detected_brand, detected_color, english_item]
        english_query = _clean_query_text(" ".join(part for part in english_parts if part))
        chinese_query = _clean_query_text(" ".join(part for part in [chinese_color, chinese_item] if part))

        english_alternatives = _build_english_alternatives(
            category_rule=category_rule,
            color=detected_color,
            brand=detected_brand,
            item=english_item,
        )
        chinese_alternatives = _build_chinese_alternatives(
            category_rule=category_rule,
            chinese_color=chinese_color,
            chinese_item=chinese_item,
        )

        return SearchQueryResult(
            detected_category=category_rule.name,
            english_query=english_query,
            english_alternative_queries=english_alternatives,
            chinese_query=chinese_query,
            chinese_alternative_queries=chinese_alternatives,
            debug_reason=f"matched_category:{category_rule.name}; item:{english_item}",
            brand=detected_brand,
            color=detected_color,
            attributes=attributes,
            risk_flags=[],
        )


def _detect_category_rule(haystack: str) -> CategoryRule | None:
    for rule in CATEGORY_RULES:
        if any(keyword in haystack for keyword in rule.keywords):
            return rule
    return None


def _detect_brand(title: str) -> str | None:
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9+-]*", title or "")
    for token in tokens:
        if token.lower() in KNOWN_BRANDS:
            return _brand_display(token)

    for token in tokens:
        normalized = token.lower()
        if len(token) >= 3 and normalized not in _non_brand_tokens():
            if token[:1].isupper() or normalized in KNOWN_BRANDS:
                return _brand_display(token)
    return None


def _brand_display(value: str) -> str:
    for brand in KNOWN_BRANDS:
        if value.lower() == brand:
            if brand in {"hp", "lg", "jbl"}:
                return brand.upper()
            return brand[:1].upper() + brand[1:]
    return value


def _detect_color(text: str) -> tuple[str | None, str | None]:
    haystack = _normalize_haystack(text)
    for keyword, color_pair in COLOR_WORDS.items():
        if keyword in haystack:
            return color_pair
    return None, None


def _build_english_alternatives(
    *,
    category_rule: CategoryRule,
    color: str | None,
    brand: str | None,
    item: str,
) -> list[str]:
    alternatives: list[str] = []
    for alternative in category_rule.english_alternatives:
        alternatives.append(_clean_query_text(alternative))
        alternatives.append(_clean_query_text(" ".join(part for part in [color, alternative] if part)))

    if brand:
        alternatives.append(_clean_query_text(" ".join(part for part in [color, item] if part)))

    return _unique_queries(alternatives)


def _build_chinese_alternatives(
    *,
    category_rule: CategoryRule,
    chinese_color: str | None,
    chinese_item: str,
) -> list[str]:
    alternatives: list[str] = []
    for alternative in category_rule.chinese_alternatives:
        alternatives.append(_clean_query_text(alternative))
        alternatives.append(_clean_query_text(" ".join(part for part in [chinese_color, alternative] if part)))

    if chinese_item and chinese_color:
        alternatives.append(_clean_query_text(f"男士 {chinese_color} {chinese_item}"))

    return _unique_queries(alternatives)


def _clean_query_text(value: str) -> str:
    text = re.sub(r"[\|,;]+", " ", value or "")
    text = re.sub(r"\bkaspi\.kz\b", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip(" -")
    return text


def _normalize_haystack(value: str) -> str:
    return _clean_query_text(value).lower().replace("ё", "е")


def _unique_queries(values: list[str]) -> list[str]:
    unique: list[str] = []
    for value in values:
        cleaned = _clean_query_text(value)
        if cleaned and cleaned not in unique:
            unique.append(cleaned)
    return unique


def _non_brand_tokens() -> set[str]:
    tokens = {
        "black",
        "white",
        "red",
        "blue",
        "green",
        "gray",
        "grey",
        "sneakers",
        "shoes",
        "boots",
        "backpack",
        "bag",
        "hoodie",
        "jacket",
        "pants",
        "dress",
        "phone",
        "charger",
        "cable",
    }
    for rule in CATEGORY_RULES:
        tokens.update(keyword for keyword in rule.keywords if re.fullmatch(r"[a-z -]+", keyword))
    return tokens
