from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.schemas.product import KaspiProduct


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

TRANSLITERATED_WORDS = {
    "rjukzak": "рюкзак",
    "ryukzak": "рюкзак",
    "rukzak": "рюкзак",
    "sumka": "сумка",
    "tekstil": "текстиль",
    "textile": "текстиль",
    "chernyi": "черный",
    "cherniy": "черный",
    "chernyj": "черный",
    "chjornyj": "черный",
    "chernaya": "черная",
    "chernaja": "черная",
    "chernoe": "черное",
    "belyi": "белый",
    "beliy": "белый",
    "krasnyi": "красный",
    "krasnyj": "красный",
    "sinii": "синий",
    "sinij": "синий",
    "shkolnyj": "школьный",
    "shkolnyi": "школьный",
    "shkolnyy": "школьный",
    "noutbuk": "ноутбук",
    "laptop": "ноутбук",
    "vodonepronicaemyj": "водонепроницаемый",
    "vodonepronicaemyi": "водонепроницаемый",
    "vodonepronitsaemyj": "водонепроницаемый",
    "muzhskoj": "мужской",
    "muzhskoi": "мужской",
    "zhenskij": "женский",
    "zhenskii": "женский",
    "detskij": "детский",
    "detskii": "детский",
}

CATEGORY_KEYWORDS = {
    "рюкзак": "Рюкзаки",
    "backpack": "Рюкзаки",
    "сумка": "Сумки",
    "bag": "Сумки",
    "ноутбук": "Сумки и рюкзаки для ноутбуков",
    "laptop": "Сумки и рюкзаки для ноутбуков",
}
CITY_NAMES = (
    "Алматы",
    "Астана",
    "Нур-Султан",
    "Шымкент",
    "Караганда",
    "Актобе",
    "Тараз",
    "Павлодар",
    "Усть-Каменогорск",
    "Семей",
    "Атырау",
    "Костанай",
    "Кызылорда",
    "Актау",
    "Уральск",
    "Петропавловск",
    "Туркестан",
    "Кокшетау",
    "Талдыкорган",
    "Экибастуз",
)


async def parse_kaspi_product(url: str) -> KaspiProduct:
    fallback_title = infer_title_from_url(url)
    fallback_category = infer_category(fallback_title, url)
    product_code = extract_product_code_from_url(url)

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(12.0),
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            },
        ) as client:
            response = await client.get(url)

        if response.status_code >= 400:
            return _fallback_product(
                url=url,
                title=fallback_title,
                category=fallback_category,
                product_code=product_code,
                parse_status=f"http_error_{response.status_code}",
            )

        soup = BeautifulSoup(response.text, "html.parser")
        parsed_title = _extract_title(soup)
        title = parsed_title or fallback_title
        price_kzt = _extract_price_kzt(soup)
        image_url = _extract_image_url(soup, str(response.url))
        category = _extract_category(soup) or infer_category(title, url) or fallback_category
        page_product_code = _extract_product_code_from_text(soup) or product_code
        availability = _extract_availability(soup)

        return KaspiProduct(
            url=str(response.url),
            title=title,
            price_kzt=price_kzt,
            image_url=image_url,
            category=category,
            product_code=page_product_code,
            availability=availability,
            parse_status="ok" if parsed_title else "fallback_title",
            confidence=_calculate_confidence(
                title_was_parsed=parsed_title is not None,
                price_found=price_kzt is not None,
                image_found=image_url is not None,
                category_found=category is not None,
            ),
        )
    except Exception as exc:
        return _fallback_product(
            url=url,
            title=fallback_title,
            category=fallback_category,
            product_code=product_code,
            parse_status=f"fallback_error:{exc.__class__.__name__}",
        )


def infer_title_from_url(url: str) -> str:
    parsed = urlparse(url)
    path_parts = [part for part in parsed.path.split("/") if part]
    slug = ""

    if "p" in path_parts:
        product_index = path_parts.index("p")
        if product_index + 1 < len(path_parts):
            slug = path_parts[product_index + 1]

    if not slug and path_parts:
        slug = path_parts[-1]

    slug = unquote(slug).lower()
    tokens = [token for token in re.split(r"[-_\s]+", slug) if token]
    readable_words: list[str] = []

    for token in tokens:
        if token.isdigit() and len(token) >= 5:
            continue

        word = _humanize_slug_token(token)
        if word and not (word.isdigit() and len(word) >= 5):
            readable_words.append(word)

    readable = " ".join(readable_words).strip()

    if not readable:
        return "Товар Kaspi"

    return readable[:1].upper() + readable[1:]


def extract_product_code_from_url(url: str) -> str | None:
    parsed = urlparse(url)
    path_parts = [part for part in parsed.path.split("/") if part]
    candidates: list[str] = []

    for part in path_parts:
        candidates.extend(re.findall(r"\d{6,}", part))

    return candidates[-1] if candidates else None


def infer_category(title: str | None, url: str = "") -> str | None:
    haystack = f"{title or ''} {url}".lower().replace("ё", "е")

    for keyword, category in CATEGORY_KEYWORDS.items():
        if keyword in haystack:
            return category

    return None


def _fallback_product(
    *,
    url: str,
    title: str,
    category: str | None,
    product_code: str | None,
    parse_status: str,
) -> KaspiProduct:
    return KaspiProduct(
        url=url,
        title=title,
        price_kzt=None,
        image_url=None,
        category=category,
        product_code=product_code,
        availability="неизвестно",
        parse_status=parse_status,
        confidence=35 if title != "Товар Kaspi" else 20,
    )


def _extract_title(soup: BeautifulSoup) -> str | None:
    candidates = [
        _meta_content(soup, "og:title"),
        _meta_content(soup, "twitter:title"),
        soup.title.string if soup.title and soup.title.string else None,
        _text_from_first(
            soup,
            [
                "h1",
                "[itemprop='name']",
                "[data-testid='product-title']",
                ".item__heading",
                ".product__title",
                "[class*='product-title']",
            ],
        ),
    ]

    for candidate in candidates:
        cleaned = _clean_title(candidate)
        if cleaned:
            return cleaned

    return None


def _extract_price_kzt(soup: BeautifulSoup) -> int | None:
    for data in _iter_json_ld(soup):
        price = _extract_price_from_json_ld(data)
        if price:
            return price

    meta_candidates = [
        _meta_content(soup, "product:price:amount"),
        _meta_content(soup, "price:amount"),
        _meta_content(soup, "og:price:amount"),
        _meta_content(soup, "price"),
        _meta_content(soup, "product:price"),
    ]

    for candidate in meta_candidates:
        price = _parse_price(candidate or "")
        if price:
            return price

    selectors = [
        "[itemprop='price']",
        "[data-testid*='price']",
        "[class*='price']",
        "[class*='Price']",
    ]

    for selector in selectors:
        for element in soup.select(selector):
            price = _parse_price(element.get("content", "") or element.get_text(" ", strip=True))
            if price:
                return price

    return _parse_price(soup.get_text(" ", strip=True))


def _extract_image_url(soup: BeautifulSoup, base_url: str) -> str | None:
    candidates = [
        _meta_content(soup, "og:image"),
        _meta_content(soup, "og:image:secure_url"),
        _meta_content(soup, "twitter:image"),
        _meta_content(soup, "twitter:image:src"),
        _meta_content(soup, "image"),
        _meta_content(soup, "image_src"),
    ]

    for data in _iter_json_ld(soup):
        candidates.extend(_extract_images_from_json_ld(data))

    image_link = soup.find("link", rel=lambda value: value and "image_src" in value)
    if image_link:
        candidates.append(image_link.get("href"))

    for image in soup.select(
        "img[src], img[data-src], img[data-original], img[data-lazy-src], img[srcset], "
        "img[data-srcset], source[srcset], source[data-srcset], "
        "img[class*='product'], img[class*='gallery']"
    ):
        candidates.append(
            image.get("src")
            or image.get("data-src")
            or image.get("data-original")
            or image.get("data-lazy-src")
            or _first_srcset_url(image.get("srcset") or image.get("data-srcset"))
        )

    candidates.extend(_extract_image_urls_from_scripts(soup))
    normalized_candidates = [_absolute_url(candidate.strip(), base_url) for candidate in candidates if candidate]
    preferred_candidates = [url for url in normalized_candidates if _is_likely_product_image(url)]

    if preferred_candidates:
        return preferred_candidates[0]

    for candidate in normalized_candidates:
        if not _is_low_value_image(candidate):
            return candidate

    return None


def _extract_images_from_json_ld(data: Any) -> list[str]:
    if not isinstance(data, dict):
        return []

    image = data.get("image")
    if isinstance(image, str):
        return [image]

    if isinstance(image, list):
        return [item for item in image if isinstance(item, str)]

    if isinstance(image, dict):
        url = image.get("url") or image.get("contentUrl")
        return [url] if isinstance(url, str) else []

    return []


def _first_srcset_url(srcset: str | None) -> str | None:
    if not srcset:
        return None

    return srcset.split(",", 1)[0].strip().split(" ", 1)[0]


def _extract_category(soup: BeautifulSoup) -> str | None:
    meta_category = _meta_content(soup, "product:category") or _meta_content(soup, "category")
    if meta_category:
        return _normalize_space(meta_category)

    breadcrumb_selectors = [
        "[itemprop='itemListElement']",
        ".breadcrumbs a",
        "[class*='breadcrumb'] a",
        "nav a",
    ]

    for selector in breadcrumb_selectors:
        breadcrumbs = [
            _normalize_space(element.get_text(" ", strip=True))
            for element in soup.select(selector)
            if _normalize_space(element.get_text(" ", strip=True))
        ]
        filtered = [item for item in breadcrumbs if item.lower() not in {"kaspi", "главная"}]
        if len(filtered) >= 2:
            return filtered[-1]

    return None


def _extract_product_code_from_text(soup: BeautifulSoup) -> str | None:
    text = soup.get_text(" ", strip=True)
    patterns = [
        r"Код\s+товара[:\s]+(\d{5,})",
        r"Артикул[:\s]+(\d{5,})",
        r"productId[\"':\s]+(\d{5,})",
    ]

    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return match.group(1)

    return None


def _extract_availability(soup: BeautifulSoup) -> str:
    text = soup.get_text(" ", strip=True).lower().replace("ё", "е")

    if any(phrase in text for phrase in ("нет в наличии", "товар закончился", "недоступен")):
        return "нет в наличии"

    return "неизвестно"


def _iter_json_ld(soup: BeautifulSoup) -> Iterable[Any]:
    for script in soup.find_all("script", type=lambda value: value and "ld+json" in value):
        raw = script.string or script.get_text()
        if not raw:
            continue

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue

        yield from _flatten_json_ld(data)


def _flatten_json_ld(data: Any) -> Iterable[Any]:
    if isinstance(data, dict):
        yield data
        graph = data.get("@graph")
        if isinstance(graph, list):
            for item in graph:
                yield from _flatten_json_ld(item)
    elif isinstance(data, list):
        for item in data:
            yield from _flatten_json_ld(item)


def _extract_price_from_json_ld(data: Any) -> int | None:
    if not isinstance(data, dict):
        return None

    offers = data.get("offers")
    offer_items = offers if isinstance(offers, list) else [offers]

    for offer in offer_items:
        if not isinstance(offer, dict):
            continue

        for key in ("price", "lowPrice", "highPrice"):
            price = _parse_price(str(offer.get(key) or ""))
            if price:
                return price

    for key in ("price", "lowPrice", "highPrice"):
        price = _parse_price(str(data.get(key) or ""))
        if price:
            return price

    return None


def _meta_content(soup: BeautifulSoup, key: str) -> str | None:
    for attribute in ("property", "name", "itemprop"):
        element = soup.find("meta", attrs={attribute: key})
        if element and element.get("content"):
            return str(element["content"])

    return None


def _text_from_first(soup: BeautifulSoup, selectors: Iterable[str]) -> str | None:
    for selector in selectors:
        element = soup.select_one(selector)
        if element:
            text = element.get_text(" ", strip=True)
            if text:
                return text

    return None


def _clean_title(value: str | None) -> str | None:
    if not value:
        return None

    title = _normalize_space(value)
    title = re.sub(
        r"\s*(?:\||-|–|—|вЂ”)\s*(?:Магазин\s+на\s+)?Kaspi\.kz.*$",
        "",
        title,
        flags=re.IGNORECASE,
    )
    title = re.sub(r"\s*\|\s*Kaspi\.kz.*$", "", title, flags=re.IGNORECASE)
    title = _remove_city_suffix(title)
    title = re.sub(r"^купить\s+", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s+купить\s+.*$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s+цена.*$", "", title, flags=re.IGNORECASE)
    title = title.strip(" -|–—")

    return title or None


def _remove_city_suffix(title: str) -> str:
    city_pattern = "|".join(re.escape(city) for city in CITY_NAMES)
    title = re.sub(rf"\s+в\s+(?:{city_pattern})\s*$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s+в\s+[А-ЯЁ][а-яё-]+(?:\s+[А-ЯЁ][а-яё-]+)?\s*$", "", title)
    return _normalize_space(title)


def _parse_price(value: str) -> int | None:
    if not value:
        return None

    normalized = value.replace("\u00a0", " ")
    direct_number = re.fullmatch(r"\s*\d+(?:[.,]\d+)?\s*", normalized)
    if direct_number:
        number = float(normalized.replace(",", "."))
        if 1 <= number <= 100_000_000:
            return int(number)

    patterns = [
        r"(\d[\d\s]{2,})\s*(?:₸|тг|тенге)",
        r"(?:₸|тг|тенге)\s*(\d[\d\s]{2,})",
    ]

    for pattern in patterns:
        match = re.search(pattern, normalized, flags=re.IGNORECASE)
        if match:
            digits = re.sub(r"\D", "", match.group(1))
            if digits:
                return int(digits)

    return None


def _humanize_slug_token(token: str) -> str:
    if token.isdigit():
        return token

    if token in TRANSLITERATED_WORDS:
        return TRANSLITERATED_WORDS[token]

    if re.search(r"[а-яё]", token, flags=re.IGNORECASE):
        return token

    return token


def _absolute_url(value: str, base_url: str) -> str:
    value = value.replace("\\/", "/")
    if value.startswith("//"):
        return f"https:{value}"

    return urljoin(base_url, value)


def _extract_image_urls_from_scripts(soup: BeautifulSoup) -> list[str]:
    urls: list[str] = []
    pattern = re.compile(
        r"(?:https?:)?\\?/\\?/(?:resources\.cdn-kaspi\.kz|kaspi\.kz)[^\"'<>\\\s]+\.(?:jpg|jpeg|png|webp)(?:\?[^\"'<>\\\s]+)?",
        flags=re.IGNORECASE,
    )

    for script in soup.find_all("script"):
        raw = script.string or script.get_text()
        if not raw:
            continue

        for match in pattern.finditer(raw):
            urls.append(match.group(0).replace("\\/", "/"))

    return urls


def _is_likely_product_image(url: str) -> bool:
    lowered = url.lower()
    return "resources.cdn-kaspi.kz/img/m/p/" in lowered or "/img/m/p/" in lowered


def _is_low_value_image(url: str) -> bool:
    lowered = url.lower()
    return any(marker in lowered for marker in ("logo", "favicon", "sprite", "icon"))


def _normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _calculate_confidence(
    *,
    title_was_parsed: bool,
    price_found: bool,
    image_found: bool,
    category_found: bool,
) -> int:
    confidence = 25

    if title_was_parsed:
        confidence += 35
    else:
        confidence += 15

    if price_found:
        confidence += 20

    if image_found:
        confidence += 10

    if category_found:
        confidence += 10

    return min(confidence, 95)
