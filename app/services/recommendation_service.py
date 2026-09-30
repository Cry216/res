from __future__ import annotations

from app.schemas.analysis import VerdictResult
from app.schemas.product import CandidateProduct, KaspiProduct


CAN_TEST = "✅ Можно тестировать"
MANUAL_CHECK = "⚠️ Нужна ручная проверка"
NOT_RECOMMENDED = "❌ Не стоит тестировать"


def build_recommendation(
    product: KaspiProduct,
    candidates: list[CandidateProduct],
    margin_summary: str,
) -> VerdictResult:
    if product.availability == "нет в наличии":
        return VerdictResult(
            verdict=MANUAL_CHECK,
            reason="товар Kaspi может быть недоступен, сначала проверь спрос и наличие",
        )

    if not candidates:
        return VerdictResult(
            verdict=MANUAL_CHECK,
            reason="автоматические карточки из Китая не найдены, нужны ручные ссылки для проверки",
        )

    best_candidate = max(candidates, key=lambda candidate: candidate.similarity_score)

    if "недостаточно данных" in margin_summary:
        return VerdictResult(
            verdict=MANUAL_CHECK,
            reason="не хватает цены Kaspi или цены кандидата для расчёта маржи",
        )

    if best_candidate.similarity_score < 25 and "отрицательной" in margin_summary:
        return VerdictResult(
            verdict=NOT_RECOMMENDED,
            reason="низкая похожесть и слабая экономика по первичной оценке",
        )

    if "отрицательной" in margin_summary:
        return VerdictResult(
            verdict=NOT_RECOMMENDED,
            reason="предварительная экономика не выглядит прибыльной",
        )

    if best_candidate.similarity_score >= 60:
        return VerdictResult(
            verdict=CAN_TEST,
            reason="есть кандидат с высокой похожестью и положительной предварительной маржей",
        )

    return VerdictResult(
        verdict=MANUAL_CHECK,
        reason="похожесть средняя, перед закупкой нужно сверить фото, размеры и материал",
    )
