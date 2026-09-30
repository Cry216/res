from __future__ import annotations

from app.schemas.analysis import AnalysisResult
from app.schemas.product import CandidateProduct, ChinaSearchQueries, KaspiProduct
from app.services.scoring_service import calculate_opportunity_score


def format_analysis_result(result: AnalysisResult) -> str:
    product = result.product

    return (
        "🔎 Результат анализа\n\n"
        "📦 Kaspi:\n"
        f"{product.title or 'Товар Kaspi'}\n"
        f"Цена: {_format_kaspi_price(product.price_kzt)}\n"
        f"Статус: {product.availability or 'неизвестно'}\n\n"
        f"{_format_china_section(result)}\n\n"
        "💰 Экономика:\n"
        f"{result.margin_summary}\n\n"
        "✅ Вердикт:\n"
        f"{clean_verdict(result.verdict)}\n\n"
        "⚠️ Перед закупкой проверь фото, размеры, материал и доставку."
    )


def format_blocked_fallback(result: AnalysisResult) -> str:
    links = result.search_queries

    return (
        "🇨🇳 Автоматический поиск\n"
        "Не удалось получить надёжные прямые ссылки на товары.\n\n"
        f"{_format_manual_search_links(links)}\n\n"
        "Пришли 1–5 ссылок на конкретные товары с AliExpress/Alibaba/1688, "
        "и я сравню их с Kaspi-товаром."
    )


def format_manual_candidate_comparison(
    result: AnalysisResult,
    max_candidates: int = 5,
) -> str:
    product = result.product

    return (
        "🔎 Сравнил кандидатов с Kaspi товаром\n\n"
        "📦 Kaspi:\n"
        f"{product.title or 'Товар Kaspi'}\n"
        f"Цена: {_format_kaspi_price(product.price_kzt)}\n\n"
        "🇨🇳 Кандидаты:\n\n"
        f"{format_candidates(result.candidates[:max_candidates])}\n\n"
        "💰 Экономика:\n"
        f"{result.margin_summary}\n\n"
        "✅ Вердикт:\n"
        f"{clean_verdict(result.verdict)}\n\n"
        "⚠️ Перед закупкой проверь фото, размеры, материал и доставку."
    )


def format_manual_margin_summary(product: KaspiProduct, candidates: list[CandidateProduct]) -> str:
    from app.services.margin_calculator import estimate_margin

    if not candidates:
        return estimate_margin(product.price_kzt, None)

    lines: list[str] = []
    for index, candidate in enumerate(candidates, start=1):
        lines.append(f"{index}. {candidate.marketplace}: {estimate_margin(product.price_kzt, candidate.price)}")

    return "\n".join(lines)


def format_candidates(candidates: list[CandidateProduct]) -> str:
    blocks: list[str] = []

    for index, candidate in enumerate(candidates, start=1):
        product_url = candidate.product_url or ""
        blocks.append(
            f"{index}. {candidate.marketplace}\n"
            f"📦 {candidate.title}\n"
            f"💵 Цена: {candidate.price or 'не удалось определить'}\n"
            f"🧠 Похожесть: {candidate.similarity_score}%\n"
            f"📌 Причина: {candidate.reason or 'похожа по названию и карточке товара'}\n"
            f"🔗 {product_url}"
        )

    return "\n\n".join(blocks)


def format_history(rows: list[dict]) -> str:
    lines = ["📜 Последние проверки:"]

    for index, row in enumerate(rows, start=1):
        title = _shorten(str(row.get("kaspi_title") or "Товар Kaspi"), limit=60)
        verdict = clean_verdict(str(row.get("verdict") or "Нужна ручная проверка"))
        score = row.get("opportunity_score") or 0
        lines.append(f"\n{index}. {title}\nОценка: {score}/100\nВердикт: {verdict}")

    return "\n".join(lines)


def format_batch_summary(results: list[AnalysisResult], failed_count: int) -> str:
    can_test_count = sum(1 for result in results if _verdict_bucket(result) == "can_test")
    manual_count = sum(1 for result in results if _verdict_bucket(result) == "manual")
    reject_count = sum(1 for result in results if _verdict_bucket(result) == "reject")
    best_results = sorted(
        results,
        key=lambda result: _calculate_result_score(result)[0],
        reverse=True,
    )[:3]
    failed_line = f"\nНе удалось проверить: {failed_count}\n" if failed_count else ""

    return (
        "📊 Пакетный анализ завершён\n\n"
        f"Проверено товаров: {len(results)}\n"
        f"{failed_line}\n"
        f"✅ Можно тестировать: {can_test_count}\n"
        f"⚠️ Нужна ручная проверка: {manual_count}\n"
        f"❌ Не стоит тестировать: {reject_count}\n\n"
        "🔥 Лучшие товары:\n"
        f"{_format_best_batch_results(best_results)}"
    )


def format_search_links_message(search_queries: ChinaSearchQueries | None = None) -> str:
    if not search_queries:
        return "Сначала отправь ссылку Kaspi."

    return _format_manual_search_links(search_queries)


def _format_china_section(result: AnalysisResult) -> str:
    if result.candidates:
        return "🇨🇳 Лучшие кандидаты:\n" + format_candidates(result.candidates[:3])

    return format_blocked_fallback(result)


def _format_manual_search_links(search_queries: ChinaSearchQueries) -> str:
    return (
        "🔎 Ссылки для ручного поиска:\n"
        f"AliExpress: {search_queries.aliexpress_url}\n"
        f"Alibaba: {search_queries.alibaba_url}\n"
        f"1688: {search_queries.url_1688}"
    )


def _format_best_batch_results(results: list[AnalysisResult]) -> str:
    if not results:
        return "нет данных"

    rows: list[str] = []
    for index, result in enumerate(results, start=1):
        score, _ = _calculate_result_score(result)
        title = _shorten(result.product.title or "Товар Kaspi", limit=54)
        rows.append(f"{index}. {title} — {score}/100 — {clean_verdict(result.verdict)}")

    return "\n".join(rows)


def _calculate_result_score(result: AnalysisResult) -> tuple[int, str]:
    product = result.product
    return calculate_opportunity_score(
        similarity_score=_best_similarity_score(result),
        margin_summary=result.margin_summary,
        has_kaspi_price=product.price_kzt is not None,
        has_candidates=bool(result.candidates),
        availability=product.availability,
        category=product.category,
    )


def _best_similarity_score(result: AnalysisResult) -> int | None:
    if not result.candidates:
        return None

    return max(candidate.similarity_score for candidate in result.candidates)


def _verdict_bucket(result: AnalysisResult) -> str:
    verdict = clean_verdict(result.verdict).lower().replace("ё", "е")

    if "можно тестировать" in verdict:
        return "can_test"

    if "не стоит" in verdict:
        return "reject"

    return "manual"


def _format_kaspi_price(price_kzt: int | None) -> str:
    if price_kzt is None:
        return "не удалось определить"

    return f"{price_kzt:,}".replace(",", " ") + " ₸"


def _shorten(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value

    return value[: limit - 1].rstrip() + "…"


def clean_verdict(verdict: str | None) -> str:
    if not verdict:
        return "Нужна ручная проверка"

    return verdict.removeprefix("✅ ").removeprefix("⚠️ ").removeprefix("❌ ")
