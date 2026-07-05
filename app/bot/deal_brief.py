from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from app.services.security.sanitizer import sanitize_text


_FACT_LABELS_RU = {
    "unit_price": "Цена за единицу",
    "quantity_context": "Количество для расчёта",
    "moq": "Минимальный заказ",
    "discount": "Скидка",
    "packaging": "Упаковка",
    "unit_weight": "Вес единицы",
    "shipping": "Условия доставки",
    "direct_kazakhstan_shipping": "Прямая отправка в Казахстан",
    "china_forwarder_shipping": "Отправка на склад/карго в Китае",
    "domestic_shipping_cost": "Доставка по Китаю",
    "international_shipping_cost": "Международная доставка",
    "lead_time": "Срок производства/отправки",
    "box_dimensions": "Размеры коробки / упаковки",
    "pieces_per_box": "Количество в коробке",
    "carton_weight": "Вес брутто",
    "photos": "Реальные фото/видео",
    "material": "Материал",
    "customization_available": "Кастомизация",
}

_MISSING_LABELS_RU = {
    **_FACT_LABELS_RU,
    "price": "точная цена",
    "currency": "валюта цены",
    "weight": "вес",
    "production_time": "срок производства/отправки",
    "direct_international_shipping": "возможность прямой международной доставки",
}

_DRAFT_MARKERS_RU = (
    (("货代仓库", "转运仓", "中国仓库", "国内仓库"), "возможность отправки на склад/карго в Китае"),
    (("哈萨克斯坦",), "возможность прямой отправки в Казахстан"),
    (("国内运费",), "стоимость доставки по Китаю"),
    (("外箱尺寸", "箱规", "包装尺寸"), "размеры упаковки/коробки"),
    (("每箱", "一箱装"), "количество товара в коробке"),
    (("毛重", "单件重量", "每件重量", "单重"), "вес товара или коробки"),
    (("起订量", "最小起订量"), "минимальный заказ"),
    (("币种",), "валюту цены"),
    (("单价", "价格", "报价"), "точную цену"),
    (("优惠", "折扣"), "возможную скидку"),
    (("发货时间", "交期", "货期", "多久发货", "几天发货"), "срок производства/отправки"),
    (("运费", "物流方式", "物流"), "стоимость и условия доставки"),
    (("现货", "库存"), "наличие товара"),
    (("实拍", "图片", "照片", "视频"), "реальные фото или видео"),
    (("包装",), "параметры упаковки"),
)


def format_1688_deal_brief(outcome: object) -> str:
    """Render a buyer-facing brief from the final guarded reply-check read model."""

    task_id = _integer(getattr(outcome, "task_id", 0))
    translation = _text(getattr(outcome, "translation_ru", None), limit=700) or "Пока нет данных"
    change_summary = (
        _text(getattr(outcome, "summary_ru", None), limit=500)
        or _text(getattr(outcome, "reasoning_summary", None), limit=500)
        or "Пока нет данных"
    )
    known_lines = _known_fact_lines(
        getattr(outcome, "known_facts", None),
        getattr(outcome, "analysis_facts", None),
    )
    missing_lines = _missing_fact_lines(getattr(outcome, "missing_fields", None))
    risk_lines = _risk_lines(getattr(outcome, "risk_notes", None))
    recommendation = _text(getattr(outcome, "recommended_next_step_ru", None), limit=500) or "Пока нет данных"
    draft_zh = _text(getattr(outcome, "suggested_reply_zh", None), limit=800) or "Пока нет данных"
    draft_ru = _text(getattr(outcome, "draft_explanation_ru", None), limit=800) or _draft_explanation_ru(
        draft_zh=getattr(outcome, "suggested_reply_zh", None),
        fields=getattr(outcome, "draft_explanation_fields", None),
        recommendation=getattr(outcome, "recommended_next_step_ru", None),
    )

    body = (
        f"Поставщик ответил — заявка #{task_id}\n\n"
        "Ответ поставщика на русском:\n"
        f"{translation}\n\n"
        "Что изменилось:\n"
        f"{change_summary}\n\n"
        "Известно:\n"
        f"{known_lines}\n\n"
        "Неизвестно / нужно дожать:\n"
        f"{missing_lines}\n\n"
        "Риски:\n"
        f"{risk_lines}\n\n"
        "Рекомендуемое действие:\n"
        f"{recommendation}\n\n"
        "Черновик на русском:\n"
        f"{draft_ru}\n\n"
        "Сообщение поставщику на китайском:\n"
        f"{draft_zh}"
    )
    read_only_note = _text(getattr(outcome, "read_only_note", None), limit=300)
    note = f"\n\n{read_only_note}" if read_only_note else ""
    approval = f"{note}\n\nОтправить после проверки:\n/send_1688_reply {task_id}"
    return _fit_telegram(body, suffix=approval)


def _known_fact_lines(memory_facts: object, analysis_facts: object) -> str:
    memory = _mapping(memory_facts)
    analysis = _mapping(analysis_facts)
    lines: list[str] = []

    price = _first_value(memory.get("unit_price"), analysis.get("price"))
    currency = _first_value(memory.get("currency"), analysis.get("currency"))
    if _has_value(price):
        price_text = _value_text(price)
        if _has_value(currency):
            price_text = f"{price_text} {_value_text(currency)}"
        lines.append(f"- {_FACT_LABELS_RU['unit_price']}: {price_text}")

    values = (
        ("quantity_context", memory.get("quantity_context")),
        ("unit_weight", _first_value(memory.get("unit_weight"), analysis.get("weight"))),
        ("carton_weight", memory.get("carton_weight")),
        ("box_dimensions", memory.get("box_dimensions")),
        ("pieces_per_box", memory.get("pieces_per_box")),
        ("lead_time", _first_value(memory.get("lead_time"), analysis.get("production_time"))),
        ("domestic_shipping_cost", memory.get("domestic_shipping_cost")),
        ("direct_kazakhstan_shipping", memory.get("direct_kazakhstan_shipping")),
        ("china_forwarder_shipping", memory.get("china_forwarder_shipping")),
        ("international_shipping_cost", memory.get("international_shipping_cost")),
        ("moq", analysis.get("moq")),
        ("discount", analysis.get("discount")),
        ("packaging", analysis.get("packaging")),
        ("shipping", analysis.get("shipping")),
        ("photos", analysis.get("photos")),
        ("material", memory.get("material")),
        ("customization_available", memory.get("customization_available")),
    )
    for field, value in values:
        if not _has_value(value):
            continue
        lines.append(f"- {_fact_label_ru(field, value)}: {_fact_value_ru(field, value)}")
        if len(lines) >= 10:
            break
    return "\n".join(lines) if lines else "- Пока нет данных"


def _missing_fact_lines(fields: object) -> str:
    rendered = _field_labels(fields, limit=10)
    return "\n".join(f"- {label}" for label in rendered) if rendered else "- Пока нет данных"


def _risk_lines(risks: object) -> str:
    values = _strings(risks, limit=6, item_limit=260)
    if not values:
        return "Явных рисков в новом ответе не найдено."
    return "\n".join(f"- {value}" for value in values)


def _draft_explanation_ru(*, draft_zh: object, fields: object, recommendation: object) -> str:
    safe_draft = _text(draft_zh, limit=800)
    if not safe_draft:
        return "Пока нет данных"

    detected = _draft_topic_labels_from_zh(safe_draft)
    if detected:
        return "Черновик вежливо просит поставщика уточнить: " + ", ".join(detected) + "."

    labels = _field_labels(fields, limit=8)
    if labels:
        return "Черновик просит поставщика уточнить: " + ", ".join(labels) + "."

    if safe_draft == "谢谢，已记录这些信息。":
        return "Черновик благодарит поставщика и сообщает, что информация зафиксирована."

    safe_recommendation = _text(recommendation, limit=450)
    if safe_recommendation:
        return f"Черновик следует рекомендуемому действию: {safe_recommendation}"
    return "Пока нет данных"


def _draft_topic_labels_from_zh(draft: str) -> list[str]:
    labels: list[str] = []
    for markers, label in _DRAFT_MARKERS_RU:
        if label == "стоимость и условия доставки" and "国内运费" in draft:
            continue
        if label == "параметры упаковки" and any(marker in draft for marker in ("外箱尺寸", "箱规", "包装尺寸")):
            continue
        if any(marker in draft for marker in markers) and label not in labels:
            labels.append(label)
    return labels[:8]


def _field_labels(fields: object, *, limit: int) -> list[str]:
    labels: list[str] = []
    for value in _sequence(fields):
        field = _text(value, limit=240)
        if not field:
            continue
        label = _MISSING_LABELS_RU.get(field, field)
        if label not in labels:
            labels.append(label)
        if len(labels) >= limit:
            break
    return labels


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _sequence(value: object) -> Sequence[Any]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return value
    return ()


def _strings(value: object, *, limit: int, item_limit: int) -> list[str]:
    result: list[str] = []
    for item in _sequence(value):
        text = _text(item, limit=item_limit)
        if text and text not in result:
            result.append(text)
        if len(result) >= limit:
            break
    return result


def _first_value(*values: object) -> object | None:
    return next((value for value in values if _has_value(value)), None)


def _has_value(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _value_text(value: object) -> str:
    if isinstance(value, bool):
        return "да" if value else "нет"
    return _text(value, limit=220) or "Пока нет данных"


def _fact_label_ru(field: str, value: object) -> str:
    if field == "lead_time" and str(value).strip().casefold() == "today":
        return "Срок отправки"
    if field == "domestic_shipping_cost" and str(value).strip() == "system-calculated at checkout":
        return "Доставка/стоимость доставки"
    return _FACT_LABELS_RU[field]


def _fact_value_ru(field: str, value: object) -> str:
    text = _value_text(value)
    if field == "box_dimensions":
        text = re.sub(r"\s*[xX*×]\s*", "×", text)
        return re.sub(r"\s*cm$", " см", text, flags=re.IGNORECASE)
    if field in {"unit_weight", "carton_weight"}:
        text = re.sub(r"\s*kg$", " кг", text, flags=re.IGNORECASE)
        return re.sub(r"\s*g$", " г", text, flags=re.IGNORECASE)
    if field == "pieces_per_box":
        pair_match = re.fullmatch(r"(\d+)\s+pairs?", text, flags=re.IGNORECASE)
        return f"{pair_match.group(1)} пар" if pair_match else text
    if field == "lead_time" and text.casefold() == "today":
        return "сегодня"
    if field == "domestic_shipping_cost" and text == "system-calculated at checkout":
        return "рассчитывается системой при оформлении заказа"
    return text


def _text(value: object, *, limit: int) -> str:
    return sanitize_text(value, max_length=limit) or ""


def _integer(value: object) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _fit_telegram(body: str, *, suffix: str, limit: int = 3900) -> str:
    if len(body) + len(suffix) <= limit:
        return body + suffix
    available = max(0, limit - len(suffix) - 2)
    return body[:available].rstrip() + "…" + suffix
