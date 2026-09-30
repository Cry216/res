from __future__ import annotations

import json
from datetime import datetime, timezone

from app.domain.negotiation_memory import (
    NEGOTIATION_FACT_FIELDS,
    merge_negotiation_memory,
    parse_negotiation_memory,
    serialize_negotiation_memory,
)
from app.services.negotiation_memory_service import (
    extract_negotiation_memory,
    plan_missing_negotiation_fields,
)


def test_negotiation_memory_parses_and_serializes_all_structured_fields() -> None:
    payload = {
        "unit_price": 5.25,
        "currency": "CNY",
        "quantity_context": "100 pieces",
        "lead_time": "7 days",
        "unit_weight": "0.4 kg",
        "direct_kazakhstan_shipping": False,
        "china_forwarder_shipping": True,
        "domestic_shipping_cost": "30 CNY",
        "international_shipping_cost": None,
        "box_dimensions": {"length_cm": 50, "width_cm": 40, "height_cm": 30},
        "pieces_per_box": 20,
        "carton_weight": "8.5 kg",
        "material": "stainless steel",
        "customization_available": True,
        "unanswered_fields": ["international_shipping_cost"],
        "evidence": {
            "unit_price": [
                {
                    "value": 5.25,
                    "source": "supplier_message",
                    "text": "100个单价5.25元",
                    "confidence": 0.96,
                    "observed_at": "2026-06-27T09:00:00Z",
                }
            ]
        },
        "confidence": {
            "unit_price": 0.96,
            "currency": 0.96,
            "direct_kazakhstan_shipping": 0.91,
        },
        "updated_at": "2026-06-27T09:00:00Z",
    }

    memory = parse_negotiation_memory(json.dumps(payload, ensure_ascii=False))
    serialized = serialize_negotiation_memory(memory)

    assert set(NEGOTIATION_FACT_FIELDS).issubset(serialized)
    assert serialized["direct_kazakhstan_shipping"] is False
    assert serialized["china_forwarder_shipping"] is True
    assert serialized["box_dimensions"] == {"length_cm": 50, "width_cm": 40, "height_cm": 30}
    assert serialized["unanswered_fields"] == ["international_shipping_cost"]
    assert serialized["evidence"]["unit_price"][0]["text"] == "100个单价5.25元"
    assert serialized["confidence"]["unit_price"] == 0.96
    assert serialized["updated_at"] == "2026-06-27T09:00:00+00:00"
    assert serialized["conflicts"] == {}
    assert parse_negotiation_memory(serialized) == memory


def test_merge_adds_only_high_confidence_facts_to_empty_fields() -> None:
    merged_at = datetime(2026, 6, 27, 10, 0, tzinfo=timezone.utc)
    existing = {
        "unanswered_fields": ["unit_price", "lead_time", "material"],
        "updated_at": "2026-06-27T08:00:00Z",
    }
    incoming = {
        "unit_price": "5.20",
        "currency": "CNY",
        "material": "304 steel",
        "confidence": {"unit_price": 0.95, "currency": 0.95, "material": 0.45},
        "evidence": {
            "unit_price": [{"value": "5.20", "text": "单价5.2元", "confidence": 0.95}],
            "material": [{"value": "304 steel", "text": "可能是304", "confidence": 0.45}],
        },
    }

    merged = merge_negotiation_memory(existing, incoming, merged_at=merged_at)

    assert merged.unit_price == "5.20"
    assert merged.currency == "CNY"
    assert merged.material is None
    assert merged.lead_time is None
    assert merged.unanswered_fields == ["lead_time", "material"]
    assert merged.confidence == {"unit_price": 0.95, "currency": 0.95}
    assert merged.evidence["material"][0].value == "304 steel"
    assert merged.updated_at == merged_at


def test_merge_preserves_conflicting_values_and_their_evidence() -> None:
    merged_at = datetime(2026, 6, 27, 11, 0, tzinfo=timezone.utc)
    existing = {
        "unit_price": 5.2,
        "currency": "CNY",
        "confidence": {"unit_price": 0.92, "currency": 0.92},
        "evidence": {
            "unit_price": [
                {"value": 5.2, "source": "supplier_message", "text": "first quote", "confidence": 0.92}
            ]
        },
        "updated_at": "2026-06-27T09:00:00Z",
    }
    incoming = {
        "unit_price": 5.8,
        "currency": None,
        "confidence": {"unit_price": 0.97},
        "evidence": {
            "unit_price": [
                {"value": 5.8, "source": "supplier_message", "text": "second quote", "confidence": 0.97}
            ]
        },
        "updated_at": "2026-06-27T10:00:00Z",
    }

    merged = merge_negotiation_memory(existing, incoming, merged_at=merged_at)

    assert merged.unit_price == 5.2
    assert merged.currency == "CNY"
    assert {entry.value for entry in merged.evidence["unit_price"]} == {5.2, 5.8}
    assert len(merged.conflicts["unit_price"]) == 1
    conflict = merged.conflicts["unit_price"][0]
    assert conflict.kept_value == 5.2
    assert conflict.conflicting_value == 5.8
    assert conflict.kept_confidence == 0.92
    assert conflict.conflicting_confidence == 0.97
    assert conflict.detected_at == merged_at

    merged_again = merge_negotiation_memory(merged, incoming, merged_at=merged_at)
    assert len(merged_again.conflicts["unit_price"]) == 1
    assert len(merged_again.evidence["unit_price"]) == 2


def test_unknown_incoming_fields_do_not_clear_known_facts() -> None:
    existing = {
        "lead_time": "7 days",
        "china_forwarder_shipping": True,
        "confidence": 0.9,
        "updated_at": "2026-06-27T09:00:00Z",
    }

    merged = merge_negotiation_memory(
        existing,
        {
            "lead_time": None,
            "china_forwarder_shipping": None,
            "unanswered_fields": ["international_shipping_cost"],
        },
        merged_at=datetime(2026, 6, 27, 12, 0, tzinfo=timezone.utc),
    )

    assert merged.lead_time == "7 days"
    assert merged.china_forwarder_shipping is True
    assert merged.international_shipping_cost is None
    assert merged.unanswered_fields == ["international_shipping_cost"]


def test_task_81_facts_are_extracted_without_repeating_known_questions() -> None:
    extracted_at = datetime(2026, 6, 27, 13, 0, tzinfo=timezone.utc)
    memory = extract_negotiation_memory(
        [
            {"text": "43元一个。"},
            {"text": "我们不能直接发到哈萨克斯坦，但是可以发到你们中国货代仓库。"},
            {"text": "20个，3-5天左右，单个重量大约300克。"},
        ],
        own_messages=[{"text": "Нужно 20 штук."}],
        extracted_at=extracted_at,
    )

    assert memory.unit_price == 43
    assert memory.currency == "CNY"
    assert memory.quantity_context == "20 pieces"
    assert memory.lead_time == "3-5 days"
    assert memory.unit_weight == "300 g"
    assert memory.direct_kazakhstan_shipping is False
    assert memory.china_forwarder_shipping is True
    assert memory.updated_at == extracted_at

    known_fields = {
        "unit_price",
        "currency",
        "quantity_context",
        "lead_time",
        "unit_weight",
        "direct_kazakhstan_shipping",
        "china_forwarder_shipping",
    }
    for field in known_fields:
        assert memory.confidence[field] >= 0.7
        assert memory.evidence[field]

    plan = plan_missing_negotiation_fields(memory)

    assert plan.missing_fields == (
        "box_dimensions",
        "pieces_per_box",
        "domestic_shipping_cost",
    )
    assert memory.unanswered_fields == list(plan.missing_fields)
    assert "unit_price" not in plan.missing_fields
    assert "lead_time" not in plan.missing_fields
    assert "unit_weight" not in plan.missing_fields
    assert "direct_kazakhstan_shipping" not in plan.missing_fields
    assert [question.field for question in plan.questions] == list(plan.missing_fields)


def test_translated_english_supplier_text_extracts_task_81_facts() -> None:
    memory = extract_negotiation_memory(
        [
            {
                "text": "好的",
                "translated_text": (
                    "The unit price is 43 RMB per piece. We cannot ship directly to Kazakhstan, "
                    "but we can ship to a freight forwarder warehouse in China. "
                    "Lead time for 20 pieces is about 3-5 days. Unit weight is about 300 g."
                ),
            }
        ],
        extracted_at=datetime(2026, 6, 27, 13, 5, tzinfo=timezone.utc),
    )

    assert memory.unit_price == 43
    assert memory.currency == "CNY"
    assert memory.quantity_context == "20 pieces"
    assert memory.lead_time == "3-5 days"
    assert memory.unit_weight == "300 g"
    assert memory.direct_kazakhstan_shipping is False
    assert memory.china_forwarder_shipping is True
    assert memory.evidence["unit_price"][0].source == "supplier_message_translation"


def test_translated_russian_supplier_text_extracts_task_81_facts() -> None:
    memory = extract_negotiation_memory(
        [
            {
                "translated_text": (
                    "Цена за штуку — 43 юаня. Напрямую в Казахстан не отправляем, "
                    "но можем отправить на китайский склад форвардера. "
                    "Срок для 20 штук — 3-5 дней. Вес одной штуки — 300 г."
                )
            }
        ],
        extracted_at=datetime(2026, 6, 27, 13, 7, tzinfo=timezone.utc),
    )

    assert memory.unit_price == 43
    assert memory.currency == "CNY"
    assert memory.quantity_context == "20 pieces"
    assert memory.lead_time == "3-5 days"
    assert memory.unit_weight == "300 g"
    assert memory.direct_kazakhstan_shipping is False
    assert memory.china_forwarder_shipping is True


def test_extractor_recognizes_remaining_carton_and_domestic_shipping_facts() -> None:
    memory = extract_negotiation_memory(
        [
            {"text": "43元一个。"},
            {"text": "不能直接发到哈萨克斯坦，可以发到中国货代仓库。"},
            {"text": "20个大概3-5天，单个重量大约300克。"},
            {"text": "外箱尺寸50×40×30厘米，每箱装20件，发到中国货代仓库运费12元。"},
        ],
        extracted_at=datetime(2026, 6, 27, 13, 10, tzinfo=timezone.utc),
    )

    assert memory.box_dimensions == "50 x 40 x 30 cm"
    assert memory.pieces_per_box == 20
    assert memory.domestic_shipping_cost == "12 CNY"
    assert plan_missing_negotiation_fields(memory).missing_fields == ()


def test_common_chinese_packaging_reply_variants_are_extracted_deterministically() -> None:
    cases = (
        ("包装尺寸30*20*12cm，毛重0.8公斤，每箱40件，今日发货，运费按下单系统计算。", 40),
        ("包装尺寸30×20×12cm，毛重0.8kg，每箱40个，今天发货，运费按实际下单时系统计算。", 40),
    )

    for reply, expected_quantity in cases:
        memory = extract_negotiation_memory([{"text": reply}])

        assert memory.box_dimensions == "30 x 20 x 12 cm"
        assert memory.carton_weight == "0.8 kg"
        assert memory.pieces_per_box == expected_quantity
        assert memory.lead_time == "today"
        assert memory.domestic_shipping_cost == "system-calculated at checkout"


def test_conflicting_extracted_fact_produces_safe_clarification() -> None:
    memory = extract_negotiation_memory(
        [
            {"text": "20个的单价是43元。"},
            {"text": "更正一下，20个的单价是45元。"},
        ],
        extracted_at=datetime(2026, 6, 27, 13, 15, tzinfo=timezone.utc),
    )

    plan = plan_missing_negotiation_fields(memory)

    assert memory.unit_price == 43
    assert {entry.value for entry in memory.evidence["unit_price"]} == {43, 45}
    assert plan.conflicting_fields == ("unit_price",)
    clarification = next(question for question in plan.questions if question.field == "unit_price")
    assert clarification.reason == "conflict"
    assert "43" in clarification.prompt_zh
    assert "45" in clarification.prompt_zh
    assert "请确认" in clarification.prompt_zh
