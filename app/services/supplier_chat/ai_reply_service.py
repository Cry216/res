from __future__ import annotations

from app.db.models import SupplierConversationMessage
from app.services.supplier_chat.message_templates import (
    DEFAULT_FIRST_MESSAGE_ZH,
    FOLLOW_UP_QUESTIONS_ZH,
    SAFE_CLARIFICATION_ZH,
    THANKS_PREFIX_ZH,
)
from app.services.supplier_chat.risk_analyzer import RiskResult
from app.services.supplier_chat.translation_service import TranslationResult


class AIReplyService:
    """Generates practical Chinese purchasing replies.

    The MVP is deterministic and safe by default. A real LLM provider can later
    replace this method without changing handlers or browser automation.
    """

    _TOPIC_MARKERS: dict[str, tuple[str, ...]] = {
        "moq": ("起订", "起批", "moq", "最小"),
        "price": ("价格", "报价", "元", "rmb", "cny", "优惠"),
        "photos": ("实拍", "图片", "照片", "视频"),
        "material": ("材质", "材料"),
        "colors_sizes": ("颜色", "尺寸", "规格"),
        "item_weight": ("重量", "单重", "净重"),
        "carton": ("外箱", "箱规", "毛重", "一箱", "装箱"),
        "safe_packaging": ("包装", "运输"),
        "neutral_packaging": ("中性包装", "无品牌", "贴牌"),
        "sample": ("样品", "样板"),
        "defect_policy": ("质量问题", "售后", "退换", "补发"),
        "long_term_discount": ("长期合作", "优惠", "折扣"),
    }

    def generate_reply(
        self,
        *,
        supplier_message: str,
        translation: TranslationResult,
        risk: RiskResult,
        history: list[SupplierConversationMessage] | None = None,
    ) -> str:
        if not supplier_message.strip():
            return DEFAULT_FIRST_MESSAGE_ZH

        missing_topics = self._missing_topics(supplier_message=supplier_message, history=history or [])
        if not missing_topics:
            missing_topics = ["photos", "carton", "safe_packaging", "sample", "defect_policy", "long_term_discount"]

        questions = [FOLLOW_UP_QUESTIONS_ZH[topic] for topic in missing_topics[:8]]
        lines = [THANKS_PREFIX_ZH]
        lines.extend(f"{index}. {question}" for index, question in enumerate(questions, start=1))

        if risk.level == "HIGH":
            lines.append("")
            lines.append(SAFE_CLARIFICATION_ZH)
        else:
            lines.append("")
            lines.append("我们会根据这些信息评估是否适合长期合作。谢谢。")

        return "\n".join(lines)

    def _missing_topics(
        self,
        *,
        supplier_message: str,
        history: list[SupplierConversationMessage],
    ) -> list[str]:
        combined = supplier_message.lower()
        for row in history[:10]:
            if row.direction == "supplier":
                combined += " " + (row.original_text or "").lower()
                combined += " " + (row.translated_text or "").lower()

        missing: list[str] = []
        for topic, markers in self._TOPIC_MARKERS.items():
            if not any(marker.lower() in combined for marker in markers):
                missing.append(topic)

        return missing
