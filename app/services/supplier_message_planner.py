from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from app.services.supplier_chat.browser_diagnostics_service import normalize_1688_url

MessageStrategy = Literal[
    "single_message",
    "two_step_message",
    "draft_only",
    "block_duplicate",
    "needs_human_review",
]
SpamRisk = Literal["low", "medium", "high"]

MAX_FIRST_CONTACT_CHARS = 280


@dataclass(frozen=True, slots=True)
class ProductMessageIdentity:
    normalized_url: str
    offer_id: str | None
    source_provenance: dict[str, Any] | None = None


SUPPORTED_1688_PRODUCT_HOSTS = frozenset({"detail.1688.com"})


@dataclass(frozen=True, slots=True)
class SupplierMessagePlan:
    send_allowed: bool
    message_strategy: MessageStrategy
    split_count: int
    spam_risk: SpamRisk
    duplicate_risk: bool
    reasoning_summary: str
    messages_to_send: list[str]
    warnings: list[str]
    # UX-стандарт: статический русский перевод сообщений из messages_to_send
    # (docs/UX_STANDARD.md: «шаблоны планировщика известны → статический русский
    # перевод шаблона»). Собирается тем же планировщиком без API; пуст, если
    # китайского шаблона нет.
    messages_to_send_ru: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "send_allowed": self.send_allowed,
            "message_strategy": self.message_strategy,
            "split_count": self.split_count,
            "spam_risk": self.spam_risk,
            "duplicate_risk": self.duplicate_risk,
            "reasoning_summary": self.reasoning_summary,
            "messages_to_send": list(self.messages_to_send),
            "warnings": list(self.warnings),
            "messages_to_send_ru": list(self.messages_to_send_ru),
        }


class SupplierMessagePlanner:
    """Plans the first 1688 supplier message before browser sending starts."""

    def plan_first_contact(
        self,
        *,
        instruction: str,
        product_url: str | None = None,
        duplicate_risk: bool = False,
        force: bool = False,
        allow_two_step: bool = False,
    ) -> SupplierMessagePlan:
        clean_instruction = _clean_instruction(instruction)
        warnings: list[str] = []

        if duplicate_risk and not force:
            return SupplierMessagePlan(
                send_allowed=False,
                message_strategy="block_duplicate",
                split_count=0,
                spam_risk="high",
                duplicate_risk=True,
                reasoning_summary=(
                    "A first supplier message was already sent for this product; sending again "
                    "would look like a duplicate test message."
                ),
                messages_to_send=[],
                warnings=["Duplicate first contact blocked. Use --force only when you intentionally want to resend."],
            )

        if duplicate_risk and force:
            warnings.append("Duplicate risk exists, but --force was used.")

        if _needs_human_review(clean_instruction):
            draft = _generic_product_availability_message()
            return SupplierMessagePlan(
                send_allowed=False,
                message_strategy="needs_human_review",
                split_count=1,
                spam_risk="high",
                duplicate_risk=duplicate_risk,
                reasoning_summary="The instruction asks for a risky action or uses aggressive wording.",
                messages_to_send=[draft],
                messages_to_send_ru=[_generic_product_availability_message_ru()],
                warnings=warnings + ["Planner requires human review before contacting the supplier."],
            )

        if not clean_instruction or _is_unclear_instruction(clean_instruction):
            draft = _generic_product_availability_message()
            return SupplierMessagePlan(
                send_allowed=False,
                message_strategy="draft_only",
                split_count=1,
                spam_risk="low",
                duplicate_risk=duplicate_risk,
                reasoning_summary="The instruction is unclear, so the planner prepared a safe draft only.",
                messages_to_send=[draft],
                messages_to_send_ru=[_generic_product_availability_message_ru()],
                warnings=warnings + ["Instruction is unclear; browser sending was not started."],
            )

        if _is_greeting_only(clean_instruction):
            message = _generic_product_availability_message()
            return SupplierMessagePlan(
                send_allowed=True,
                message_strategy="single_message",
                split_count=1,
                spam_risk="low",
                duplicate_risk=duplicate_risk,
                reasoning_summary="Greeting-only first contact should still ask one useful availability question.",
                messages_to_send=[message],
                messages_to_send_ru=[_generic_product_availability_message_ru()],
                warnings=warnings,
            )

        topics = _extract_topics(clean_instruction)
        quantity = _extract_quantity(clean_instruction)
        if _has_pushy_tone(clean_instruction):
            warnings.append("Aggressive wording was softened into a polite business inquiry.")

        if not topics:
            message = _generic_product_availability_message()
            return SupplierMessagePlan(
                send_allowed=False,
                message_strategy="draft_only",
                split_count=1,
                spam_risk="low",
                duplicate_risk=duplicate_risk,
                reasoning_summary="No clear supplier questions were detected, so this is a draft only.",
                messages_to_send=[message],
                messages_to_send_ru=[_generic_product_availability_message_ru()],
                warnings=warnings + ["No clear business question detected."],
            )

        message = _build_single_message(topics, quantity)
        long_instruction = len(clean_instruction) > 500 or len(topics) >= 8
        if long_instruction or len(message) > MAX_FIRST_CONTACT_CHARS:
            message = _build_compressed_message(topics, quantity)
            warnings.append("Long instruction was compressed into one concise first-contact message.")

        spam_risk: SpamRisk = "low"
        if len(topics) >= 7 or _has_pushy_tone(clean_instruction):
            spam_risk = "medium"
        if len(clean_instruction) > 1200:
            spam_risk = "high"

        if allow_two_step and len(message) > MAX_FIRST_CONTACT_CHARS:
            messages = _split_into_two_messages(topics, quantity)
            strategy: MessageStrategy = "two_step_message"
            reasoning = "The request is complex and two messages were explicitly allowed."
        else:
            messages = [message]
            strategy = "single_message"
            reasoning = "First supplier contact; related questions are combined into one concise Chinese message."

        messages = _limit_messages(messages)
        messages_ru = _limit_messages(_build_plan_messages_ru(topics, quantity, strategy))
        return SupplierMessagePlan(
            send_allowed=True,
            message_strategy=strategy,
            split_count=len(messages),
            spam_risk=spam_risk,
            duplicate_risk=duplicate_risk,
            reasoning_summary=reasoning,
            messages_to_send=messages,
            warnings=warnings,
            messages_to_send_ru=messages_ru,
        )


def normalize_product_identity(raw_url: str) -> ProductMessageIdentity | None:
    normalized = normalize_1688_url(raw_url)
    if not normalized:
        return None

    offer_id = extract_1688_offer_id(normalized)
    if offer_id:
        normalized = f"https://detail.1688.com/offer/{offer_id}.html"

    return ProductMessageIdentity(
        normalized_url=normalized,
        offer_id=offer_id,
        source_provenance=_sanitized_1688_source_provenance(raw_url, offer_id=offer_id),
    )


def _sanitized_1688_source_provenance(raw_url: str, *, offer_id: str | None) -> dict[str, Any] | None:
    """Preserve allowlisted discovery context without changing send identity."""

    try:
        parsed = urlparse(str(raw_url or "").strip())
    except ValueError:
        return None
    if parsed.scheme.casefold() != "https" or (parsed.hostname or "").casefold() != "detail.1688.com":
        return None
    path_match = re.fullmatch(r"/offer/(\d+)\.html/?", parsed.path)
    if not path_match or not offer_id or path_match.group(1) != offer_id:
        return None

    query = parse_qs(parsed.query, keep_blank_values=False)
    allowed_query: list[tuple[str, str]] = []
    raw_offer_id = next(iter(query.get("offerId") or ()), "")
    if raw_offer_id == offer_id:
        allowed_query.append(("offerId", offer_id))

    source_context = ""
    raw_spm = next(iter(query.get("spm") or ()), "")[:200]
    if (
        re.fullmatch(r"[A-Za-z0-9._/-]+", raw_spm)
        and (raw_spm == "1688global.home" or raw_spm.startswith("1688global.home/"))
    ):
        source_context = "1688global.home"
        allowed_query.append(("spm", raw_spm))

    sanitized_raw_source_url = urlunparse(
        (
            "https",
            "detail.1688.com",
            f"/offer/{offer_id}.html",
            "",
            urlencode(allowed_query, safe="/.") if allowed_query else "",
            "",
        )
    )
    return {
        "raw_source_url": sanitized_raw_source_url,
        "global_origin": source_context == "1688global.home",
        "source_context": source_context or "detail.1688.com",
    }


def validated_1688_global_navigation_url(
    raw_url: str,
    *,
    canonical_url: str,
) -> str | None:
    """Return only an exactly re-sanitized global-origin navigation URL.

    The canonical URL remains the task/send identity.  This helper permits the
    stored discovery URL only when it resolves to that same identity and its
    query contains nothing beyond the existing global-origin allowlist.
    """

    candidate = str(raw_url or "").strip()
    canonical_identity = normalize_product_identity(canonical_url)
    candidate_identity = normalize_product_identity(candidate)
    if canonical_identity is None or candidate_identity is None:
        return None
    if canonical_identity.normalized_url != str(canonical_url or "").strip():
        return None
    if candidate_identity.normalized_url != canonical_identity.normalized_url:
        return None
    provenance = candidate_identity.source_provenance
    if not provenance or provenance.get("global_origin") is not True:
        return None
    if provenance.get("source_context") != "1688global.home":
        return None
    if provenance.get("raw_source_url") != candidate:
        return None
    return candidate


def extract_1688_offer_id(raw_url: str | None) -> str | None:
    if not raw_url:
        return None

    parsed = urlparse(raw_url)
    path_match = re.search(r"/offer/(\d+)(?:\.html)?", parsed.path)
    if path_match:
        return path_match.group(1)

    params = parse_qs(parsed.query)
    for key in ("offerId", "offer_id", "itemId", "item_id"):
        values = params.get(key)
        if values and values[0].isdigit():
            return values[0]

    return None


def parse_strict_1688_product_identity(raw_url: str | None) -> ProductMessageIdentity | None:
    """Parse the canonical product target used by the irreversible send boundary."""

    if not raw_url or raw_url != raw_url.strip():
        return None
    try:
        parsed = urlparse(raw_url)
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if parsed.scheme.casefold() != "https":
        return None
    if (parsed.hostname or "").casefold() not in SUPPORTED_1688_PRODUCT_HOSTS:
        return None
    if parsed.username is not None or parsed.password is not None or port is not None:
        return None
    if parsed.params or parsed.query or parsed.fragment:
        return None
    match = re.fullmatch(r"/offer/([0-9]+)\.html", parsed.path)
    if match is None:
        return None
    offer_id = match.group(1)
    canonical_url = f"https://detail.1688.com/offer/{offer_id}.html"
    if raw_url != canonical_url:
        return None
    return ProductMessageIdentity(normalized_url=canonical_url, offer_id=offer_id)


def _clean_instruction(instruction: str) -> str:
    return re.sub(r"\s+", " ", (instruction or "").strip())


def _generic_product_availability_message() -> str:
    return "您好，请问这个产品还可以订购吗？"


def _needs_human_review(text: str) -> bool:
    lowered = text.lower()
    review_markers = (
        "payment sent",
        "pay now",
        "confirm order",
        "place order",
        "оплат",
        "предоплат",
        "подтверждаю заказ",
        "заказ подтверждаю",
        "付款",
        "支付",
        "下单",
        "确认订单",
        "идиот",
        "дурак",
        "threat",
        "abuse",
        "威胁",
        "辱骂",
    )
    return any(marker in lowered for marker in review_markers)


def _has_pushy_tone(text: str) -> bool:
    lowered = text.lower()
    pushy_markers = (
        "срочно",
        "обязательно",
        "немедленно",
        "ультиматум",
        "must",
        "immediately",
        "asap",
        "or else",
        "必须",
        "马上",
        "立刻",
    )
    return any(marker in lowered for marker in pushy_markers)


def _is_unclear_instruction(text: str) -> bool:
    lowered = text.lower().strip()
    if len(re.sub(r"[\W_]+", "", lowered, flags=re.UNICODE)) < 3:
        return True
    unclear_markers = (
        "что-нибудь",
        "как-нибудь",
        "напиши им",
        "сделай красиво",
        "negotiate",
        "ask them",
        "message supplier",
    )
    return lowered in unclear_markers


def _is_greeting_only(text: str) -> bool:
    lowered = text.lower()
    stripped = re.sub(
        r"\b(просто|напиши|скажи|им|поставщику|say|write|send|message|supplier|only|just)\b",
        " ",
        lowered,
        flags=re.IGNORECASE,
    )
    stripped = re.sub(r"[^\w\u0400-\u04ff\u4e00-\u9fff]+", " ", stripped).strip()
    greeting_words = {"привет", "здравствуйте", "hello", "hi", "您好", "你好"}
    return bool(stripped) and all(word in greeting_words for word in stripped.split())


Topic = Literal[
    "price",
    "moq",
    "discount",
    "photos_video",
    "packaging",
    "carton",
    "carton_dimensions",
    "carton_weight",
    "pieces_per_carton",
    "transport_protection",
    "sample",
    "material",
    "colors_sizes",
    "weight",
    "custom_logo",
    "certificates",
    "warranty",
    "production_time",
    "shipping",
    "shipping_to_kazakhstan",
    "shipping_method",
    "delivery_time",
    "shipping_cost",
    "neutral_packaging",
]


_TOPIC_MARKERS: tuple[tuple[Topic, tuple[str, ...]], ...] = (
    (
        "price",
        (
            "price",
            "product cost",
            "item cost",
            "цена",
            "цену",
            "прайс",
            "стоимость товара",
            "价格",
            "报价",
        ),
    ),
    ("moq", ("moq", "minimum", "миним", "минимал", "起订", "起批")),
    ("discount", ("discount", "скид", "дешев", "long-term", "cooperation", "优惠", "合作")),
    ("photos_video", ("photo", "photos", "picture", "video", "фото", "видео", "сним", "实拍", "图片", "视频")),
    ("packaging", ("pack", "package", "упаков", "包装")),
    ("carton", ("carton", "box", "короб", "ящик", "gross", "коробк", "外箱", "毛重", "每箱")),
    (
        "carton_dimensions",
        (
            "package dimensions",
            "packaging dimensions",
            "carton dimensions",
            "box dimensions",
            "размер упаков",
            "размер короб",
            "包装尺寸",
            "外箱尺寸",
            "箱规",
        ),
    ),
    ("carton_weight", ("gross weight", "carton weight", "вес брутто", "общий вес короб", "毛重")),
    (
        "pieces_per_carton",
        ("pieces per carton", "pieces per box", "штук в короб", "количество в короб", "每箱数量", "每箱装"),
    ),
    (
        "transport_protection",
        (
            "transport protection",
            "protected during transport",
            "damage during transport",
            "damage in transit",
            "защищ",
            "повреждени",
            "защита при перевоз",
            "防护",
            "运输损坏",
            "运输破损",
            "容易损坏",
        ),
    ),
    ("sample", ("sample", "образец", "пробник", "样品")),
    ("material", ("material", "материал", "材质", "材料")),
    ("colors_sizes", ("color", "size", "цвет", "размер", "颜色", "尺寸")),
    ("weight", ("weight", "вес", "单重", "重量")),
    ("custom_logo", ("logo", "логотип", "custom", "кастом", "定制", "logo")),
    ("certificates", ("certificate", "cert", "сертифик", "деклара", "证书", "质检")),
    ("warranty", ("warranty", "guarantee", "гарант", "брак", "дефект", "质量问题", "售后")),
    ("production_time", ("production", "lead time", "срок производ", "производств", "交期", "生产周期")),
    ("shipping", ("shipping", "delivery", "freight", "достав", "доставка", "物流", "运费", "发货")),
    (
        "shipping_method",
        (
            "shipping method",
            "delivery method",
            "method of shipping",
            "способ доставки",
            "способ отправ",
            "каким способом",
            "运输方式",
            "物流方式",
            "怎么运输",
        ),
    ),
    (
        "delivery_time",
        (
            "delivery time",
            "transit time",
            "how long delivery",
            "how long does delivery",
            "срок доставки",
            "время доставки",
            "занимает доставка",
            "долго идет доставка",
            "долго идёт доставка",
            "运输时间",
            "运输时效",
            "多久到",
        ),
    ),
    (
        "shipping_cost",
        (
            "shipping cost",
            "delivery cost",
            "freight cost",
            "стоимость доставки",
            "цена доставки",
            "сколько стоит доставка",
            "сколько она стоит",
            "运费",
            "物流费用",
        ),
    ),
    ("neutral_packaging", ("neutral", "no-brand", "без бренда", "безбренд", "中性包装", "无品牌")),
)


def _extract_topics(text: str) -> list[Topic]:
    lowered = text.lower()
    topics: list[Topic] = []
    for topic, markers in _TOPIC_MARKERS:
        if any(marker.lower() in lowered for marker in markers):
            topics.append(topic)

    has_shipping_context = any(
        marker in lowered
        for marker in (
            "shipping",
            "delivery",
            "freight",
            "достав",
            "отправ",
            "物流",
            "运输",
            "运费",
            "发货",
        )
    )
    if has_shipping_context and any(
        marker in lowered for marker in ("kazakhstan", "казахстан", "қазақстан", "哈萨克斯坦")
    ):
        topics.append("shipping_to_kazakhstan")

    specific_shipping_topics = {
        "shipping_to_kazakhstan",
        "shipping_method",
        "delivery_time",
        "shipping_cost",
    }
    if "shipping" in topics and any(topic in topics for topic in specific_shipping_topics):
        topics.remove("shipping")
    if not has_shipping_context:
        topics = [topic for topic in topics if topic not in specific_shipping_topics]

    explicit_packaging_type = any(
        marker in lowered
        for marker in (
            "packaging type",
            "type of packaging",
            "what packaging",
            "how is it packed",
            "в какой упаков",
            "тип упаков",
            "как упакован",
            "什么包装",
            "包装方式",
            "如何包装",
        )
    )
    if (
        "packaging" in topics
        and any(topic in topics for topic in ("carton_dimensions", "carton_weight", "pieces_per_carton"))
        and not explicit_packaging_type
    ):
        topics.remove("packaging")
    if "carton_dimensions" in topics and "colors_sizes" in topics:
        topics.remove("colors_sizes")

    if _extract_quantity(text) and "price" not in topics:
        topics.insert(0, "price")

    return _unique_topics(topics)


def _extract_quantity(text: str) -> str | None:
    patterns = (
        r"(\d{1,7})\s*(?:pcs|pieces|piece|шт|штук|штуки|个|件)",
        r"(?:за|на|for|订购)\s*(\d{1,7})",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def _build_single_message(topics: list[Topic], quantity: str | None) -> str:
    clauses: list[str] = ["您好，我对这个产品感兴趣。"]

    pricing_questions: list[str] = []
    if "price" in topics:
        if quantity:
            pricing_questions.append(f"如果订购{quantity}个，价格是多少")
        else:
            pricing_questions.append("价格是多少")
    if "moq" in topics:
        pricing_questions.append("最小起订量是多少")
    if "discount" in topics:
        pricing_questions.append("长期合作是否可以优惠")
    if pricing_questions:
        clauses.append("请问" + "，".join(pricing_questions) + "？")

    info_items: list[str] = []
    if "photos_video" in topics:
        info_items.append("实拍图片/视频")
    if "carton_dimensions" in topics:
        info_items.append("包装尺寸")
    if "carton_weight" in topics:
        info_items.append("毛重")
    if "pieces_per_carton" in topics:
        info_items.append("每箱数量")
    if "carton" in topics and not any(
        topic in topics for topic in ("carton_dimensions", "carton_weight", "pieces_per_carton")
    ):
        info_items.append("外箱包装情况")
    if "material" in topics:
        info_items.append("材质")
    if "weight" in topics and "carton_weight" not in topics:
        info_items.append("单个重量")
    if "colors_sizes" in topics:
        info_items.append("可选颜色/尺寸")
    if "certificates" in topics:
        info_items.append("相关证书/质检资料")
    if info_items:
        clauses.append(f"可以提供{_join_cn_items(info_items)}吗？")

    final_questions: list[str] = []
    if "sample" in topics:
        final_questions.append("可以先购买样品吗")
    if "custom_logo" in topics:
        final_questions.append("是否支持定制Logo")
    if "neutral_packaging" in topics:
        final_questions.append("是否可以做中性包装")
    if "production_time" in topics:
        final_questions.append("生产周期多久")
    if "shipping" in topics:
        final_questions.append("请说明运输方式、大概时效和运费")
    if "warranty" in topics:
        final_questions.append("质量问题如何处理")
    if final_questions:
        clauses.append("另外" + "，".join(final_questions) + "？")

    if "shipping_to_kazakhstan" in topics:
        clauses.append("请问可以发货到哈萨克斯坦吗？")
    if "shipping_method" in topics:
        prefix = "如果可以，" if "shipping_to_kazakhstan" in topics else "请问"
        clauses.append(prefix + "通常使用什么运输方式？")
    if "delivery_time" in topics and "shipping_cost" in topics:
        clauses.append("大概需要多长时间，运费是多少？")
    elif "delivery_time" in topics:
        clauses.append("大概需要多长时间？")
    elif "shipping_cost" in topics:
        clauses.append("请问运费大概是多少？")

    if "packaging" in topics and "transport_protection" in topics:
        clauses.append("另外，请问产品通常使用什么包装，运输过程中防护怎么样，是否容易损坏？")
    elif "packaging" in topics:
        clauses.append("另外，请问产品通常使用什么包装？")
    elif "transport_protection" in topics:
        clauses.append("另外，请问运输过程中防护怎么样，是否容易损坏？")

    return _finalize_message("".join(clauses))


def _build_compressed_message(topics: list[Topic], quantity: str | None) -> str:
    price_part = f"订购{quantity}个的价格" if quantity else "价格"
    core_items: list[str] = []
    if "price" in topics:
        core_items.append(price_part)
    if "moq" in topics:
        core_items.append("MOQ")
    if "discount" in topics:
        core_items.append("长期合作优惠")
    if "production_time" in topics:
        core_items.append("交期")
    if "shipping" in topics:
        core_items.append("运输方式、时效和运费")
    if "shipping_to_kazakhstan" in topics:
        core_items.append("能否发货到哈萨克斯坦")
    if "shipping_method" in topics:
        core_items.append("运输方式")
    if "delivery_time" in topics:
        core_items.append("运输时效")
    if "shipping_cost" in topics:
        core_items.append("运费")

    provide_items: list[str] = []
    if "photos_video" in topics:
        provide_items.append("实拍图片/视频")
    if "packaging" in topics:
        provide_items.append("包装类型")
    if "carton_dimensions" in topics:
        provide_items.append("包装尺寸")
    if "carton_weight" in topics:
        provide_items.append("毛重")
    if "pieces_per_carton" in topics:
        provide_items.append("每箱数量")
    if "carton" in topics and not any(
        topic in topics for topic in ("carton_dimensions", "carton_weight", "pieces_per_carton")
    ):
        provide_items.append("外箱包装情况")
    if "transport_protection" in topics:
        provide_items.append("运输防护和破损风险")
    if "material" in topics:
        provide_items.append("材质")
    if "weight" in topics and "carton_weight" not in topics:
        provide_items.append("单重")
    if "colors_sizes" in topics:
        provide_items.append("颜色/尺寸")
    if "sample" in topics:
        provide_items.append("样品")
    if "custom_logo" in topics:
        provide_items.append("定制Logo")
    if "neutral_packaging" in topics:
        provide_items.append("中性包装")
    if "certificates" in topics:
        provide_items.append("证书/质检资料")
    if "warranty" in topics:
        provide_items.append("售后质量处理方式")

    message = "您好，我对这个产品感兴趣。"
    if core_items:
        message += f"请确认{_join_cn_items(core_items)}。"
    if provide_items:
        message += f"能否确认或提供{_join_cn_items(provide_items)}？"
    return _finalize_message(message)


def _split_into_two_messages(topics: list[Topic], quantity: str | None) -> list[str]:
    first_topics = [
        topic
        for topic in topics
        if topic
        in {
            "price",
            "moq",
            "discount",
            "photos_video",
            "packaging",
            "carton",
            "carton_dimensions",
            "carton_weight",
            "pieces_per_carton",
            "transport_protection",
            "sample",
        }
    ]
    second_topics = [topic for topic in topics if topic not in first_topics]
    if not second_topics:
        return [_build_compressed_message(topics, quantity)]
    return [
        _build_compressed_message(first_topics, quantity),
        _build_compressed_message(second_topics, None),
    ]


def _finalize_message(message: str) -> str:
    cleaned = re.sub(r"\s+", "", message)
    cleaned = cleaned.replace("？？", "？").replace("。。", "。")
    if not cleaned.endswith("谢谢。"):
        cleaned = cleaned.rstrip("。") + "谢谢。"
    return cleaned


def _join_cn_items(items: list[str]) -> str:
    unique = _unique_texts(items)
    if len(unique) <= 1:
        return unique[0] if unique else ""
    return "、".join(unique[:-1]) + "和" + unique[-1]


def _unique_topics(values: list[Topic]) -> list[Topic]:
    result: list[Topic] = []
    for value in values:
        if value not in result:
            result.append(value)
    return result


def _unique_texts(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result


def _limit_messages(messages: list[str]) -> list[str]:
    return [message for message in messages if message][:2]


def _build_plan_messages_ru(
    topics: list[Topic],
    quantity: str | None,
    strategy: MessageStrategy,
) -> list[str]:
    """Русский зеркальный сборщик для сообщений из plan_first_contact."""

    if strategy == "two_step_message":
        return _split_into_two_messages_ru(topics, quantity)
    return [_build_single_message_ru(topics, quantity)]


def _generic_product_availability_message_ru() -> str:
    return "Здравствуйте, этот товар ещё можно заказать?"


def _build_single_message_ru(topics: list[Topic], quantity: str | None) -> str:
    """Дословное русское зеркало _build_single_message (те же ветки и порядок)."""

    clauses: list[str] = ["Здравствуйте, я заинтересовался этим товаром."]

    pricing_questions: list[str] = []
    if "price" in topics:
        if quantity:
            pricing_questions.append(f"сколько будет стоить заказ из {quantity} шт.")
        else:
            pricing_questions.append("сколько стоит товар")
    if "moq" in topics:
        pricing_questions.append("какой минимальный заказ")
    if "discount" in topics:
        pricing_questions.append("возможна ли скидка при долгосрочном сотрудничестве")
    if pricing_questions:
        clauses.append("Подскажите, " + ", ".join(pricing_questions) + ".")

    info_items: list[str] = []
    if "photos_video" in topics:
        info_items.append("реальные фото/видео")
    if "carton_dimensions" in topics:
        info_items.append("размеры упаковки")
    if "carton_weight" in topics:
        info_items.append("вес брутто")
    if "pieces_per_carton" in topics:
        info_items.append("количество штук в коробке")
    if "carton" in topics and not any(
        topic in topics for topic in ("carton_dimensions", "carton_weight", "pieces_per_carton")
    ):
        info_items.append("состояние внешней коробки")
    if "material" in topics:
        info_items.append("материал")
    if "weight" in topics and "carton_weight" not in topics:
        info_items.append("вес одной штуки")
    if "colors_sizes" in topics:
        info_items.append("доступные цвета/размеры")
    if "certificates" in topics:
        info_items.append("сертификаты и протоколы проверки качества")
    if info_items:
        clauses.append(f"Можете предоставить {_join_ru_items(info_items)}?")

    final_questions: list[str] = []
    if "sample" in topics:
        final_questions.append("можно ли сначала купить образец")
    if "custom_logo" in topics:
        final_questions.append("делаете ли вы товары с логотипом на заказ")
    if "neutral_packaging" in topics:
        final_questions.append("возможна ли нейтральная упаковка")
    if "production_time" in topics:
        final_questions.append("какой срок производства")
    if "shipping" in topics:
        final_questions.append("опишите способы доставки, примерные сроки и стоимость доставки")
    if "warranty" in topics:
        final_questions.append("как решаются вопросы с качеством")
    if final_questions:
        clauses.append("Кроме того, " + ", ".join(final_questions) + ".")

    if "shipping_to_kazakhstan" in topics:
        clauses.append("Можете ли вы отправить товар в Казахстан?")
    if "shipping_method" in topics:
        if "shipping_to_kazakhstan" in topics:
            clauses.append("Если да — какой способ доставки вы обычно используете?")
        else:
            clauses.append("Какой способ доставки вы обычно используете?")
    if "delivery_time" in topics and "shipping_cost" in topics:
        clauses.append("Сколько займёт доставка и сколько она стоит?")
    elif "delivery_time" in topics:
        clauses.append("Сколько займёт доставка?")
    elif "shipping_cost" in topics:
        clauses.append("Сколько примерно стоит доставка?")

    if "packaging" in topics and "transport_protection" in topics:
        clauses.append(
            "Кроме того, в какую упаковку вы обычно упаковываете товар "
            "и насколько надёжно он защищён при перевозке?"
        )
    elif "packaging" in topics:
        clauses.append("Кроме того, в какую упаковку вы обычно упаковываете товар?")
    elif "transport_protection" in topics:
        clauses.append(
            "Кроме того, насколько надёжно товар защищён при перевозке и не повредится ли он?"
        )

    return _finalize_message_ru(" ".join(clauses))


def _build_compressed_message_ru(topics: list[Topic], quantity: str | None) -> str:
    """Дословное русское зеркало _build_compressed_message."""

    price_part = f"цена при заказе {quantity} шт." if quantity else "цена"
    core_items: list[str] = []
    if "price" in topics:
        core_items.append(price_part)
    if "moq" in topics:
        core_items.append("MOQ")
    if "discount" in topics:
        core_items.append("скидка при долгосрочном сотрудничестве")
    if "production_time" in topics:
        core_items.append("срок производства")
    if "shipping" in topics:
        core_items.append("способ доставки, сроки и стоимость")
    if "shipping_to_kazakhstan" in topics:
        core_items.append("возможность отправки в Казахстан")
    if "shipping_method" in topics:
        core_items.append("способ доставки")
    if "delivery_time" in topics:
        core_items.append("срок доставки")
    if "shipping_cost" in topics:
        core_items.append("стоимость доставки")

    provide_items: list[str] = []
    if "photos_video" in topics:
        provide_items.append("реальные фото/видео")
    if "packaging" in topics:
        provide_items.append("тип упаковки")
    if "carton_dimensions" in topics:
        provide_items.append("размеры упаковки")
    if "carton_weight" in topics:
        provide_items.append("вес брутто")
    if "pieces_per_carton" in topics:
        provide_items.append("количество штук в коробке")
    if "carton" in topics and not any(
        topic in topics for topic in ("carton_dimensions", "carton_weight", "pieces_per_carton")
    ):
        provide_items.append("состояние внешней коробки")
    if "transport_protection" in topics:
        provide_items.append("защита при перевозке и риск повреждения")
    if "material" in topics:
        provide_items.append("материал")
    if "weight" in topics and "carton_weight" not in topics:
        provide_items.append("вес одной штуки")
    if "colors_sizes" in topics:
        provide_items.append("цвета/размеры")
    if "sample" in topics:
        provide_items.append("образец")
    if "custom_logo" in topics:
        provide_items.append("логотип на заказ")
    if "neutral_packaging" in topics:
        provide_items.append("нейтральная упаковка")
    if "certificates" in topics:
        provide_items.append("сертификаты и протоколы проверки")
    if "warranty" in topics:
        provide_items.append("порядок решения вопросов по качеству")

    message = "Здравствуйте, я заинтересовался этим товаром."
    if core_items:
        message += f" Подтвердите, пожалуйста: {_join_ru_items(core_items)}."
    if provide_items:
        message += f" Можете подтвердить или предоставить {_join_ru_items(provide_items)}?"
    return _finalize_message_ru(message)


def _split_into_two_messages_ru(topics: list[Topic], quantity: str | None) -> list[str]:
    """Дословное русское зеркало _split_into_two_messages."""

    first_topics = [
        topic
        for topic in topics
        if topic
        in {
            "price",
            "moq",
            "discount",
            "photos_video",
            "packaging",
            "carton",
            "carton_dimensions",
            "carton_weight",
            "pieces_per_carton",
            "transport_protection",
            "sample",
        }
    ]
    second_topics = [topic for topic in topics if topic not in first_topics]
    if not second_topics:
        return [_build_compressed_message_ru(topics, quantity)]
    return [
        _build_compressed_message_ru(first_topics, quantity),
        _build_compressed_message_ru(second_topics, None),
    ]


def _finalize_message_ru(message: str) -> str:
    cleaned = re.sub(r"\s+", " ", message).strip()
    if cleaned and not cleaned.endswith((".", "!", "?")):
        cleaned += "."
    return cleaned


def _join_ru_items(items: list[str]) -> str:
    unique = _unique_texts(items)
    if len(unique) <= 1:
        return unique[0] if unique else ""
    return ", ".join(unique[:-1]) + " и " + unique[-1]
