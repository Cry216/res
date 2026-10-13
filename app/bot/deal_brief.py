from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

from app.domain.negotiation_memory import parse_negotiation_memory
from app.services.negotiation_brain_service import (
    build_canonical_draft_guard_plan,
    draft_has_owner_answer_part,
    owner_topic_hint_key,
    owner_topic_label_ru,
    supplier_question_topics_waiting_owner_data,
)
from app.services.security.sanitizer import sanitize_text


_FACT_LABELS_RU = {
    "unit_price": "Цена за единицу",
    "total_price": "Общая стоимость заказа",
    "quantity_context": "Количество для расчёта",
    "payment_terms": "Условия оплаты",
    "trade_terms": "Условия поставки / Incoterms",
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
    "available_sizes": "Доступные размеры",
    "available_colors": "Доступные цвета",
    "size_chart": "Таблица размеров",
    "production_cycle": "Производственный цикл",
    "individual_pair_box": "Отдельная коробка для каждой пары",
    "stock_status": "Наличие товара",
    "customization_available": "Кастомизация",
    "freight_calculation": "Расчёт стоимости доставки",
    "protective_packaging": "Защитная упаковка для международной перевозки",
    "transit_time": "Срок доставки",
    "shipping_method": "Способ доставки",
    "packaging_details": "Детали упаковки",
    "transit_warehouse_logistics": "Доставка через склад/карго в Китае",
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
    (("1件", "一件"), "возможность заказа одной единицы"),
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

# Removed on purpose: the apology-inducing sentence must never re-enter the
# brief as supplier content (see _format_canonical_1688_deal_brief).
_INTERNAL_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


def format_1688_deal_brief(outcome: object, *, include_event_header: bool = True) -> str:
    """Render a buyer-facing brief from the final guarded reply-check read model."""

    canonical_state = _canonical_state_payload(getattr(outcome, "canonical_state", None))
    if canonical_state:
        return _format_canonical_1688_deal_brief(
            outcome,
            canonical_state,
            include_event_header=include_event_header,
        )

    task_id = _integer(getattr(outcome, "task_id", 0))
    translation = _text(getattr(outcome, "translation_ru", None), limit=700)
    change_summary = _text(getattr(outcome, "summary_ru", None), limit=500) or _text(
        getattr(outcome, "reasoning_summary", None), limit=500
    )
    known_lines = _known_fact_lines(
        getattr(outcome, "known_facts", None),
        getattr(outcome, "analysis_facts", None),
    )
    missing_lines = _missing_fact_lines(getattr(outcome, "missing_fields", None))
    risk_lines = _risk_lines(getattr(outcome, "risk_notes", None))
    recommendation = _text(getattr(outcome, "recommended_next_step_ru", None), limit=500)
    draft_zh = _text(getattr(outcome, "suggested_reply_zh", None), limit=800)
    exact_preview_ru = (
        _text(getattr(outcome, "draft_preview_ru", None), limit=800)
        if getattr(outcome, "draft_preview_status", None) == "persisted_exact"
        else ""
    )
    if exact_preview_ru:
        draft_heading = "Точный перевод следующего сообщения:"
        draft_ru = exact_preview_ru
    else:
        draft_heading = "Смысл следующего сообщения:"
        draft_ru = _semantic_draft_explanation_ru(
            draft_zh=getattr(outcome, "suggested_reply_zh", None),
            fields=getattr(outcome, "draft_explanation_fields", None),
            recommendation=getattr(outcome, "recommended_next_step_ru", None),
        )

    # UX-стандарт: пустых секций нет, эмодзи-словарь фиксирован.
    sections: list[str] = []
    if include_event_header:
        sections.append(f"🔔 Поставщик ответил — заявка #{task_id}")
    if translation:
        sections.append("🌐 Ответ поставщика:\n" + translation)
    if change_summary:
        sections.append("🧠 Что изменилось:\n" + change_summary)
    if known_lines:
        sections.append("Что удалось узнать:\n" + known_lines)
    if missing_lines:
        sections.append("Что ещё нужно уточнить:\n" + missing_lines)
    if risk_lines:
        sections.append("⚠️ Риски:\n" + risk_lines)
    if recommendation:
        sections.append("Рекомендуемое действие:\n" + recommendation)
    if draft_ru:
        sections.append(f"{draft_heading}\n{draft_ru}")
    if draft_zh:
        sections.append("Следующее сообщение поставщику (кит.):\n" + draft_zh)
    body = "\n\n".join(section for section in sections if section)
    read_only_note = _text(getattr(outcome, "read_only_note", None), limit=300)
    note = f"\n\n{read_only_note}" if read_only_note else ""
    approval = (
        f"{note}\n\n⏸ Пока ничего не отправлено.\n"
        f"▶️ Отправить после проверки: /reply {task_id}"
    )
    return _fit_telegram(body, suffix=approval)


def _format_canonical_1688_deal_brief(
    outcome: object,
    state: Mapping[str, Any],
    *,
    include_event_header: bool,
) -> str:
    """Format the v2 state verbatim; no extraction or requirement resolution lives here."""

    task_id = _integer(state.get("task_id") or getattr(outcome, "task_id", 0))
    observations = [
        item for item in _sequence(state.get("observations")) if isinstance(item, Mapping)
    ]
    supplier_observations = [
        item
        for item in observations
        if item.get("actor") == "supplier"
        and item.get("validity", "active") == "active"
        and item.get("source_kind") != "browser_translation_fallback"
    ]
    supplier_raw, translations, untranslated_count = _canonical_supplier_brief_rows(
        supplier_observations=supplier_observations,
        observations=observations,
    )

    facts = [item for item in _sequence(state.get("supplier_facts")) if isinstance(item, Mapping)]
    known_lines = [
        line
        for item in facts
        if item.get("status") == "confirmed"
        and (line := _canonical_fact_line(item))
    ]
    canonical = parse_negotiation_memory(state)
    guard_plan = build_canonical_draft_guard_plan(canonical)
    deferred_fields = set(guard_plan.deferred_fields)
    deferred_lines = [
        line
        for item in facts
        if str(item.get("semantic_key") or "") in deferred_fields
        and (line := _canonical_fact_line(item))
    ]
    requirements_by_id = {
        requirement.requirement_id: requirement for requirement in canonical.requirements
    }
    not_asked_keys = [
        requirements_by_id[requirement_id].semantic_key
        for requirement_id in guard_plan.actionable_requirement_ids
        if requirement_id in requirements_by_id
        and requirements_by_id[requirement_id].origin == "original_buyer_requirement"
        and requirements_by_id[requirement_id].status == "not_asked"
    ]
    unresolved_keys = [
        semantic_key
        for semantic_key in guard_plan.actionable_fields
        if semantic_key not in set(not_asked_keys)
    ]
    risk_values = _unique_texts(state.get("risks") if isinstance(state.get("risks"), Sequence) else ())
    supplier_questions = [
        _text(item.get("raw_text"), limit=1200)
        for item in _sequence(state.get("supplier_questions"))
        if isinstance(item, Mapping) and _text(item.get("raw_text"), limit=1200)
    ]
    buyer_response_required = bool(state.get("buyer_response_required"))
    recommendation = _text(state.get("recommendation"), limit=700)
    authoritative_draft_zh = _authoritative_draft_text(getattr(outcome, "suggested_reply_zh", None))
    if authoritative_draft_zh:
        draft_zh = authoritative_draft_zh
        exact_preview_ru = (
            _text(getattr(outcome, "draft_preview_ru", None), limit=900)
            if getattr(outcome, "draft_preview_status", None) == "persisted_exact"
            else ""
        )
        if exact_preview_ru:
            draft_heading = "Точный перевод следующего сообщения:"
            draft_ru = exact_preview_ru
        else:
            draft_heading = "Смысл следующего сообщения:"
            state_pending = state.get("pending_draft")
            state_pending_ru = (
                _text(state_pending.get("russian"), limit=900)
                if isinstance(state_pending, Mapping) and draft_has_owner_answer_part(draft_zh)
                else ""
            )
            draft_ru = state_pending_ru or _semantic_draft_explanation_ru(
                draft_zh=draft_zh,
                fields=(
                    getattr(outcome, "draft_explanation_fields", None)
                    or guard_plan.actionable_fields
                ),
                recommendation=state.get("recommendation"),
            )

    sections = []
    if include_event_header:
        sections.append(f"🔔 Поставщик ответил — заявка #{task_id}")
    supplier_content_missing = not supplier_raw
    if supplier_content_missing:
        sections.append(
            "💬 Сообщение поставщика: пока не прочитал ни одного сообщения — чат ещё не прочитан."
        )
    else:
        sections.extend(
            (
            "💬 Сообщение поставщика (кит.):\n"
            + "\n".join(
                f"{index}. 🇨🇳 {value}"
                for index, value in enumerate(supplier_raw, start=1)
            ),
            "🌐 Перевод:\n"
            + "\n".join(
                f"{index}. 🇷🇺 {value}"
                for index, value in enumerate(translations, start=1)
            ),
            )
        )
    if untranslated_count:
        sections.append(f"⚠️ Ожидают перевода: {_messages_plural_ru(untranslated_count)}.")
    if known_lines:
        sections.append(
            "Что удалось узнать:\n"
            + "\n".join(f"- {value}" for value in known_lines)
        )
    sections.append(
        "Что ещё нужно уточнить:\n"
        + (
            "\n".join(f"- {_canonical_requirement_label(value)}." for value in unresolved_keys)
            if unresolved_keys
            else "- Ничего по уже заданным вопросам."
        )
    )
    if deferred_lines:
        sections.append(
            "Обещано после упаковки:\n"
            + "\n".join(f"- {value}" for value in deferred_lines)
        )
    if not_asked_keys:
        sections.append(
            "Ещё не спрашивали:\n"
            + "\n".join(f"- {_canonical_requirement_label(value)}." for value in not_asked_keys)
        )
    if risk_values:
        sections.append("⚠️ Риски:\n" + "\n".join(f"- {value}" for value in risk_values))
    if supplier_questions:
        question_lines = "\n".join(f"- {value}" for value in supplier_questions)
        response_note = (
            "Требуется твой ответ. Автоматический ответ не сформирован."
            if buyer_response_required
            else "Твой ответ не требуется."
        )
        sections.append(f"💬 Вопрос поставщика:\n{question_lines}\n{response_note}")
    waiting_owner_topics = supplier_question_topics_waiting_owner_data(canonical)
    if waiting_owner_topics:
        waiting_lines = "\n".join(
            f"- {owner_topic_label_ru(key)} — пришли данные: "
            f"/data {task_id} {owner_topic_hint_key(key)}=<значение>"
            for key in waiting_owner_topics
        )
        sections.append(f"Поставщик ждёт от тебя:\n{waiting_lines}")
    if recommendation:
        sections.append("Моя рекомендация:\n" + recommendation)
    if supplier_content_missing:
        sections.append(
            "Что дальше:\n"
            "Сначала перечитаю чат поставщика. Первым сообщением отправлю только нейтральный "
            "уточняющий вопрос — без извинений и упоминаний перевода."
        )
    if authoritative_draft_zh:
        state_pending_for_translation = state.get("pending_draft")
        pending_russian = ""
        if isinstance(state_pending_for_translation, Mapping):
            pending_russian = _text(state_pending_for_translation.get("russian"), limit=900)
            pending_chinese = _text(state_pending_for_translation.get("chinese"), limit=2000)
            if (
                not pending_russian
                or not pending_chinese
                or _normalized_supplier_text_key(pending_chinese)
                != _normalized_supplier_text_key(draft_zh)
            ):
                pending_russian = ""
        if draft_ru:
            sections.append(draft_heading + "\n" + draft_ru)
        sections.append("✍️ Черновик ответа (кит.):\n" + draft_zh)
        if pending_russian:
            sections.append("🌐 Перевод черновика:\n" + pending_russian)
    elif bool(getattr(outcome, "draft_already_sent", False)):
        sections.append(
            "✍️ Черновик поставщику:\n"
            "Этот вопрос уже отправлен — ожидаем ответа поставщика."
        )
    else:
        sections.append(
            "✍️ Черновик поставщику:\n"
            "Свежего черновика пока нет — запусти /check, "
            "и я покажу черновик после обновления."
        )
    body = "\n\n".join(sections)
    read_only_note = _text(getattr(outcome, "read_only_note", None), limit=300)
    note = f"\n\n{read_only_note}" if read_only_note else ""
    approval = (
        f"{note}\n\n⏸ Пока ничего не отправлено.\n"
        f"▶️ Отправить после проверки: /reply {task_id}"
        if authoritative_draft_zh and not supplier_content_missing
        else note
    )
    return _fit_telegram(body, suffix=approval)


def _authoritative_draft_text(value: object) -> str:
    """Keep explicitly supplied pending Chinese byte-for-byte for display."""

    return value if isinstance(value, str) and value else ""


def draft_matches_sent_outbound_text(draft_zh: object, sent_zh: object) -> bool:
    """Normalized equality: an already-sent outbound text must never be re-offered."""

    draft_text = _text(draft_zh, limit=2000)
    sent_text = _text(sent_zh, limit=2000)
    if not draft_text or not sent_text:
        return False
    return _normalized_supplier_text_key(draft_text) == _normalized_supplier_text_key(sent_text)


def _canonical_state_payload(value: object) -> Mapping[str, Any]:
    if hasattr(value, "to_dict") and callable(value.to_dict):
        value = value.to_dict()
    payload = _mapping(value)
    try:
        schema_version = int(payload.get("schema_version") or 0)
    except (TypeError, ValueError):
        return {}
    return payload if schema_version >= 2 else {}


def _canonical_supplier_translations(
    *,
    supplier_observations: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Present one translation per supplier original from canonical evidence."""

    fallback_by_original: dict[str, list[Mapping[str, Any]]] = {}
    for item in observations:
        if (
            item.get("actor") != "supplier"
            or item.get("validity", "active") != "active"
            or item.get("source_kind") != "browser_translation_fallback"
        ):
            continue
        parent_id = _canonical_internal_identifier(item.get("translation_for_observation_id"))
        if parent_id:
            fallback_by_original.setdefault(parent_id, []).append(item)

    translations: list[str] = []
    for original in supplier_observations:
        translated = ""
        if original.get("translation_status") not in {"unavailable", "failed"}:
            translated = _text(original.get("translation_ru"), limit=1200)
        if not translated:
            original_id = _canonical_internal_identifier(original.get("id"))
            if not original_id:
                original_id = _canonical_internal_identifier(original.get("observation_id"))
            for fallback in fallback_by_original.get(original_id, []):
                translated = _text(fallback.get("raw_text"), limit=1200)
                if translated:
                    break
        # Neutral bracket marker only.  The former sentence here read as
        # supplier speech and the reply LLM phrased apologies from it.
        translations.append(translated or "[перевод недоступен]")
    return translations


# 1688 renders this exact RU notice as a chat-shaped system bubble for message
# types the web client cannot display (reader-side marker: controller_1688
# CHAT_READER_UI_PLACEHOLDER_EXACT_MARKERS).  Key matches the reader's
# normalized form: casefold + whitespace collapse + strip.
CHAT_UI_PLACEHOLDER_TEXT_KEYS = frozenset(
    {
        "тип сообщения, который временно не поддерживается",
    }
)


def _normalized_supplier_text_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", " ", normalized).casefold().strip()


def _canonical_supplier_brief_rows(
    *,
    supplier_observations: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[str], int]:
    """Paired supplier rows: deduped, placeholder-free, translated only.

    Stored state may still carry pre-hotfix garbage (duplicate greetings, UI
    placeholder bubbles, untranslated rows).  Rows are healed at render time:
    the same normalized text renders once (first occurrence wins) and an
    original is listed only together with its stored translation, until the
    translation is stored.  The count of distinct untranslated originals is
    returned so the brief can surface them instead of dropping silently.
    """

    all_translations = _canonical_supplier_translations(
        supplier_observations=supplier_observations,
        observations=observations,
    )
    rows: list[str] = []
    row_translations: list[str] = []
    seen_keys: set[str] = set()
    untranslated_keys: set[str] = set()
    for original, translated in zip(supplier_observations, all_translations):
        raw_text = _text(original.get("raw_text"), limit=1200) or "Сообщение недоступно."
        text_key = _normalized_supplier_text_key(raw_text)
        if not text_key or text_key in CHAT_UI_PLACEHOLDER_TEXT_KEYS:
            continue
        if text_key in seen_keys:
            continue
        if not translated or translated == "[перевод недоступен]":
            untranslated_keys.add(text_key)
            continue
        seen_keys.add(text_key)
        rows.append(raw_text)
        row_translations.append(translated)
    return rows, row_translations, len(untranslated_keys)


def _messages_plural_ru(count: int) -> str:
    """Russian noun plural for message counts: 1 сообщение, 2 сообщения, 5 сообщений."""

    if count % 10 == 1 and count % 100 != 11:
        return f"{count} сообщение"
    if count % 10 in {2, 3, 4} and count % 100 not in {12, 13, 14}:
        return f"{count} сообщения"
    return f"{count} сообщений"


def _canonical_internal_identifier(value: object) -> str:
    """Normalize a canonical join key without display redaction or truncation."""

    if value is None or isinstance(value, (bytes, bytearray, memoryview)):
        return ""
    try:
        return str(value).strip()
    except Exception:
        return ""


def _canonical_fact_line(fact: Mapping[str, Any]) -> str:
    semantic_key = str(fact.get("semantic_key") or "").strip()
    value = fact.get("normalized_value")
    if semantic_key == "supplier_to_consolidation_warehouse" and fact.get("status") == "confirmed":
        return "Продавец отвечает за доставку товара до консолидационного/экспедиторского склада."
    if semantic_key == "lead_time" and isinstance(value, Mapping):
        details: list[str] = []
        if value.get("usual_dispatch") == "same_day":
            details.append("обычно в день заказа")
        maximum_hours = value.get("maximum_hours")
        if maximum_hours is not None:
            details.append(f"заявленный предел — до {maximum_hours} часов")
        maximum_days = value.get("maximum_days")
        if maximum_days is not None:
            details.append(f"заявленный предел — до {maximum_days} дней")
        return "Срок отправки: " + ", ".join(details) + "." if details else ""
    if semantic_key == "unit_price" and isinstance(value, Mapping):
        amount = value.get("amount")
        currency = value.get("currency")
        unit = "за пару" if value.get("unit") == "pair" else "за единицу"
        quantity = value.get("quantity_context")
        quantity_note = ""
        if isinstance(quantity, Mapping) and quantity.get("amount") is not None:
            quantity_note = f" при объёме {quantity['amount']} пар"
        return f"Цена: {amount} {currency} {unit}{quantity_note}."
    if semantic_key == "currency":
        return f"Валюта: {_value_text(value)}."
    if semantic_key == "quantity_context" and isinstance(value, Mapping):
        amount = value.get("amount")
        unit = value.get("unit")
        if amount is not None and unit == "pair":
            return f"Объём расчёта: {amount} пар."
    if semantic_key == "domestic_shipping_cost" and isinstance(value, Mapping):
        if value.get("cost") == "free" and value.get("scope") == "china_domestic":
            destinations = ", ".join(str(item) for item in value.get("destinations", ()))
            return f"Доставка по Китаю: бесплатно в {destinations}."
    if semantic_key == "stock_status" and value == "in_stock":
        return "Наличие товара: товар в наличии."
    if (
        fact.get("status") == "partially_answered"
        and isinstance(value, Mapping)
        and value.get("state") == "deferred"
    ):
        label = _buyer_safe_label(
            semantic_key,
            labels=_FACT_LABELS_RU,
            neutral="Дополнительный факт",
        )
        return f"{label}: поставщик предоставит данные после упаковки."
    label = _buyer_safe_label(
        semantic_key,
        labels=_FACT_LABELS_RU,
        neutral="Дополнительный факт",
    )
    return f"{label}: {_value_text(value)}."


def _canonical_requirement_label(semantic_key: str) -> str:
    label = _buyer_safe_label(
        semantic_key,
        labels=_MISSING_LABELS_RU,
        neutral="Дополнительный параметр",
    )
    return label[:1].upper() + label[1:]


def _buyer_safe_label(
    semantic_key: str,
    *,
    labels: Mapping[str, str],
    neutral: str,
) -> str:
    key = str(semantic_key or "").strip()
    label = labels.get(key)
    if label:
        return label
    if not key or _INTERNAL_KEY_RE.fullmatch(key):
        return neutral
    return key


def _unique_texts(values: object) -> list[str]:
    if isinstance(values, (str, bytes, bytearray)):
        values = (values,)
    result: list[str] = []
    for value in values if isinstance(values, Sequence) or hasattr(values, "__iter__") else ():
        text = _text(value, limit=1200)
        if text and text not in result:
            result.append(text)
    return result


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
    # UX-стандарт: пустых секций нет — без данных возвращаем пустую строку.
    return "\n".join(lines)


def _missing_fact_lines(fields: object) -> str:
    rendered = _field_labels(fields, limit=10)
    return "\n".join(f"- {label}" for label in rendered)


def _risk_lines(risks: object) -> str:
    values = _strings(risks, limit=6, item_limit=260)
    if not values:
        return "Явных рисков в новом ответе не найдено."
    return "\n".join(f"- {value}" for value in values)


def _semantic_draft_explanation_ru(
    *,
    draft_zh: object,
    fields: object,
    recommendation: object,
) -> str:
    """Derive semantic meaning only from the current authoritative Chinese draft."""

    return _draft_explanation_ru(
        draft_zh=draft_zh,
        fields=fields,
        recommendation=recommendation,
    )


def _draft_explanation_ru(*, draft_zh: object, fields: object, recommendation: object) -> str:
    safe_draft = _text(draft_zh, limit=800)
    if not safe_draft:
        return ""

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
    # UX-стандарт: пустых секций нет — без объяснения возвращаем пустую строку.
    return ""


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
        label = _buyer_safe_label(
            field,
            labels=_MISSING_LABELS_RU,
            neutral="Дополнительный параметр",
        )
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
