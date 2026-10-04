from __future__ import annotations

import re
import tempfile
import logging
from pathlib import Path
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, FSInputFile, Message

from app.bot.product_result_formatter import NO_RESULTS_MESSAGE, format_product_results
from app.bot.product_result_keyboard import product_results_keyboard
from app.bot.product_search_state import (
    clear_pending_product_search,
    get_pending_product_search,
    get_product_search_result,
    remember_pending_product_search,
    remember_product_search_result,
)
from app.bot.formatters import (
    format_analysis_result,
    format_batch_summary,
    format_history,
    format_manual_candidate_comparison,
    format_manual_margin_summary,
    format_search_links_message,
)
from app.bot.keyboards import analysis_actions_keyboard, pending_product_search_keyboard
from app.bot.state import (
    get_last_analysis,
    get_last_search_queries,
    remember_analysis,
    remember_candidate_results,
    remember_photo,
    remember_photo_reply_message,
    remember_search_queries,
)
from app.core.config import settings
from app.schemas.analysis import AnalysisResult
from app.schemas.product import CandidateProduct, KaspiProduct
from app.services.export_service import export_last_analyses_csv, load_recent_analysis_rows
from app.services.feedback_service import FeedbackService
from app.services.local_owner_log_service import local_owner_log_service
from app.services.search.url_validator import validate_candidate_url
from app.services.search_query_builder import SearchQueryBuilder, SearchQueryResult
from app.services.search_service import SearchLimitExceeded, SearchService

router = Router()
logger = logging.getLogger(__name__)

MAX_BATCH_LINKS = 10
KASPI_PRODUCT_URL_RE = re.compile(
    r"https?://(?:www\.)?kaspi\.kz/shop/p/[^\s<>]+",
    flags=re.IGNORECASE,
)
CANDIDATE_PRODUCT_URL_RE = re.compile(
    r"(?:https?://)?(?:[^\s<>/]+\.)?(?:aliexpress\.com|aliexpress\.us)/item/[^\s<>]+"
    r"|(?:https?://)?(?:[^\s<>/]+\.)?alibaba\.com/product-detail/[^\s<>]+"
    r"|(?:https?://)?(?:[^\s<>/]+\.)?1688\.com/offer/[^\s<>]+",
    flags=re.IGNORECASE,
)
MAX_CANDIDATE_LINKS = 5
ANY_URL_RE = re.compile(r"https?://[^\s<>]+", flags=re.IGNORECASE)
IMAGE_URL_RE = re.compile(r"https?://[^\s<>]+\.(?:jpg|jpeg|png|webp)(?:\?[^\s<>]*)?$", flags=re.IGNORECASE)

START_MESSAGE = (
    "Добро пожаловать! Я помогу работать с закупками на 1688.\n"
    "Введите /help, чтобы посмотреть доступные команды."
)

HELP_MESSAGE = (
    "Основное:\n"
    "/new — создать новую 1688 задачу\n"
    "/my — показать мои задачи\n"
    "/list — список всех задач\n"
    "/status — за какими заявками бот следит сейчас\n"
    "/ping — проверить, что бот работает\n\n"
    "1688:\n"
    "/connect — подключить свой аккаунт 1688\n"
    "/first <id> — отправить поставщику первое сообщение\n"
    "/data <id> — записать данные в заявку (количество, сроки, условия)\n"
    "/check <id> — проверить новый ответ поставщика\n"
    "/draft <id> — посмотреть черновик ответа\n"
    "/reply <id> — отправить черновик поставщику\n"
    "/summary <id> — краткая сводка по задаче\n"
    "/watch <id> — включить авто-проверку\n"
    "/stop <id> — остановить авто-проверку\n"
    "/watch_1688_status — статус авто-проверок\n\n"
    "Накладные:\n"
    "/labels — инструкция по сортировке накладных\n"
    "/sort_labels — обработать ZIP с накладными\n"
    "/sort_labels 75x120 — обработать ZIP в портретном формате"
)

INVALID_LINK_MESSAGE = (
    "❌ Отправь публичную ссылку на товар Kaspi.\n\n"
    "Пример:\n"
    "https://kaspi.kz/shop/p/..."
)

BATCH_LIMIT_MESSAGE = (
    "⚠️ За один раз лучше отправлять до 10 товаров, чтобы анализ был стабильным.\n"
    "Отправь первые 10 ссылок."
)


@router.message(CommandStart())
async def start_handler(message: Message) -> None:
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="start",
        feature="core",
        command="/start",
        status="success",
    )
    await message.answer(START_MESSAGE)


@router.message(Command("help"))
async def help_handler(message: Message) -> None:
    await message.answer(HELP_MESSAGE)


@router.message(Command("ping"))
async def ping_handler(message: Message, bot: Bot) -> None:
    me = await bot.get_me()
    print("[TRACE] ping handler reached", flush=True)
    await message.answer(f"Я на связи (@{me.username})")


@router.message(Command("history"))
async def history_handler(message: Message) -> None:
    rows = await load_recent_analysis_rows(_telegram_id_from_message(message))

    if not rows:
        await message.answer("История проверок будет доступна после подключения истории анализов.")
        return

    await message.answer(format_history(rows[:5]))


@router.message(Command("export"))
async def export_handler(message: Message) -> None:
    export_result = await export_last_analyses_csv(_telegram_id_from_message(message))

    if not export_result.file_path:
        await message.answer(export_result.message or "Экспорт будет доступен после подключения истории анализов.")
        return

    try:
        await message.answer_document(
            FSInputFile(export_result.file_path),
            caption="📁 Отчёт по последним проверкам",
        )
    finally:
        export_result.file_path.unlink(missing_ok=True)


@router.message(F.photo)
async def product_photo_handler(message: Message) -> None:
    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="kaspi_photo_received",
        feature="kaspi_analysis",
        command="photo",
        status="received",
    )
    if not remember_photo_reply_message(message.chat.id, message.message_id):
        return

    if message.photo:
        remember_photo(message.chat.id, message.photo[-1].file_id)

    pending = get_pending_product_search(_telegram_id_from_message(message))
    if pending:
        await _send_pending_product_search_with_user_photo(message, pending)
        return

    await _send_product_photo_search(message)


@router.message(F.text)
async def kaspi_link_handler(message: Message) -> None:
    text = message.text or ""

    # Guard: never treat slash commands as product search text.
    # Commands should be handled by dedicated Command() handlers in earlier
    # routers.  If a command reaches here it means no handler matched;
    # triggering product search for it is always wrong.
    if text.strip().startswith("/"):
        command_word = text.strip().split()[0] if text.strip() else ""
        logger.info("[PRODUCT_SEARCH] skipped_command_text=true command=%s", command_word)
        print(f"[PRODUCT_SEARCH] skipped_command_text=true command={command_word}", flush=True)
        return

    candidate_urls = _extract_candidate_product_urls(text)
    if candidate_urls:
        await _send_manual_candidate_comparison(message, candidate_urls[:MAX_CANDIDATE_LINKS])
        return

    urls = _extract_public_kaspi_product_urls(text)

    if not urls:
        generic_url = _extract_first_url(text)
        if generic_url:
            await _send_product_link_search(message, generic_url)
            return

        await _send_product_text_search(message, text)
        return

    if len(urls) > MAX_BATCH_LINKS:
        await message.answer(BATCH_LIMIT_MESSAGE)
        return

    if len(urls) == 1:
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="kaspi_link_received",
            feature="kaspi_analysis",
            command="text",
            status="received",
            kaspi_url=urls[0],
        )
        await _send_kaspi_product_search(message, urls[0])
        return

    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="kaspi_link_received",
        feature="kaspi_analysis",
        command="text_batch",
        status="received",
        metadata={"count": len(urls)},
    )
    await _send_batch_analysis(message, urls)


@router.callback_query(F.data.startswith("product_more:"))
async def product_show_more_callback(callback: CallbackQuery) -> None:
    await callback.answer()
    if not callback.data or not callback.message:
        return

    _, job_id_value, start_value = callback.data.split(":", maxsplit=2)
    result = get_product_search_result(int(job_id_value))
    if not result:
        await callback.message.answer("Этот результат поиска уже неактуален — запустите поиск заново.")
        return

    start_index = int(start_value)
    await callback.message.answer(
        format_product_results(result.candidates, start_index=start_index),
        reply_markup=product_results_keyboard(
            job_id=result.job_id,
            candidates=result.candidates,
            start_index=start_index,
        ),
        disable_web_page_preview=True,
    )


@router.callback_query(F.data.startswith("product_bad:"))
async def product_bad_match_callback(callback: CallbackQuery) -> None:
    if not callback.data:
        await callback.answer()
        return

    _, job_id_value, index_value = callback.data.split(":", maxsplit=2)
    result = get_product_search_result(int(job_id_value))
    if not result:
        await callback.answer("Результат поиска уже неактуален.", show_alert=False)
        return

    index = int(index_value)
    if index < 0 or index >= len(result.candidates):
        await callback.answer("Этого товара больше нет в списке.", show_alert=False)
        return

    candidate = result.candidates[index]
    saved = await FeedbackService().save_bad_match(
        telegram_id=_telegram_id_from_callback(callback),
        username=callback.from_user.username if callback.from_user else None,
        job_id=result.job_id,
        product_url=candidate.url,
    )
    await callback.answer("Спасибо, учёл!" if saved else "Не получилось сохранить, попробуйте ещё раз.", show_alert=False)


@router.callback_query(F.data == "check_another_product")
async def check_another_product_callback(callback: CallbackQuery) -> None:
    await callback.answer()

    if callback.message:
        await callback.message.answer("Отправь новую публичную ссылку Kaspi.")


@router.callback_query(F.data == "show_search_links")
async def show_search_links_callback(callback: CallbackQuery) -> None:
    await callback.answer()

    if callback.message:
        search_queries = get_last_search_queries(callback.message.chat.id)
        await callback.message.answer(format_search_links_message(search_queries))


@router.callback_query(F.data == "add_photo")
async def add_photo_callback(callback: CallbackQuery) -> None:
    await callback.answer()

    if callback.message:
        await callback.message.answer(
            "📸 Пришли фото товара, затем публичную ссылку Kaspi. "
            "Перед закупкой всё равно сравни фото, размеры и материал."
        )


@router.callback_query(F.data == "show_margin")
async def show_margin_callback(callback: CallbackQuery) -> None:
    await callback.answer()

    if callback.message:
        await callback.message.answer(
            "Маржа = цена продажи Kaspi − закупка в Китае − доставка − комиссия − риск возврата."
        )


@router.callback_query(F.data.startswith("pending_search:"))
async def pending_product_search_callback(callback: CallbackQuery) -> None:
    await callback.answer()
    if not callback.data or not callback.message:
        return

    action = callback.data.split(":", maxsplit=1)[1]
    telegram_id = _telegram_id_from_callback(callback)

    if action == "cancel":
        clear_pending_product_search(telegram_id)
        await callback.message.answer("Поиск отменён. Отправьте новую ссылку Kaspi или фото товара.")
        return

    pending = get_pending_product_search(telegram_id)
    if not pending:
        await callback.message.answer("Сессия поиска уже не активна. Отправьте ссылку Kaspi ещё раз.")
        return

    if action == "kaspiphoto":
        if not pending.product.image_url:
            await callback.message.answer("У этого товара не удалось найти фото Kaspi. Запускаю поиск по названию.")
            await _send_pending_product_search_without_user_photo(
                callback.message,
                pending,
                force_text=True,
            )
            return

        await _send_pending_product_search_without_user_photo(
            callback.message,
            pending,
            force_text=False,
        )
        return

    if action == "skip":
        await _send_pending_product_search_without_user_photo(
            callback.message,
            pending,
            force_text=False,
        )


async def _send_product_photo_search(message: Message) -> None:
    if not message.photo:
        await message.answer("Пришлите фото товара, ссылку на товар или его название.")
        return

    await message.answer("Ищу похожие товары по фото…")
    photo = message.photo[-1]
    temp_path: Path | None = None

    try:
        telegram_file = await message.bot.get_file(photo.file_id)
        if not telegram_file.file_path:
            await message.answer(NO_RESULTS_MESSAGE)
            return

        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".jpg")
        temp_path = Path(temp_file.name)
        temp_file.close()
        await message.bot.download_file(telegram_file.file_path, destination=temp_path)

        result = await SearchService().search(
            telegram_id=_telegram_id_from_message(message),
            username=message.from_user.username if message.from_user else None,
            input_type="photo",
            input_value=f"telegram_photo:{photo.file_id}",
            image_url=_telegram_file_url(telegram_file.file_path),
            image_file_path=str(temp_path),
        )
    except SearchLimitExceeded as exc:
        await message.answer(
            f"Дневной лимит поисков исчерпан ({exc.status.used}/{exc.status.limit}). Попробуйте завтра."
        )
        return
    except Exception:
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="kaspi_analysis_error",
            feature="kaspi_analysis",
            status="error",
            sanitized_error="search_failed",
        )
        await message.answer(NO_RESULTS_MESSAGE)
        return
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)

    await _send_product_search_result(message, result)
    await message.answer("Для более точного поиска можно отправить ссылку Kaspi вместе с фото товара.")


async def _send_product_link_search(message: Message, url: str) -> None:
    await message.answer("Ищу похожие товары…")
    try:
        result = await SearchService().search(
            telegram_id=_telegram_id_from_message(message),
            username=message.from_user.username if message.from_user else None,
            input_type="link",
            input_value=url,
            image_url=url if _looks_like_image_url(url) else None,
        )
    except SearchLimitExceeded as exc:
        await message.answer(
            f"Дневной лимит поисков исчерпан ({exc.status.used}/{exc.status.limit}). Попробуйте завтра."
        )
        return
    except Exception:
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="kaspi_analysis_error",
            feature="kaspi_analysis",
            status="error",
            kaspi_url=url,
            sanitized_error="search_failed",
        )
        await message.answer(NO_RESULTS_MESSAGE)
        return

    await _send_product_search_result(message, result)


async def _send_product_text_search(message: Message, text: str) -> None:
    raw_query = text.strip()
    if not raw_query:
        await message.answer("Пришлите фото товара, ссылку на товар или его название.")
        return

    query = SearchQueryBuilder().build(product_title=raw_query)
    _debug_search_pipeline(
        "text_search_query_built",
        detected_category=query.detected_category,
        brand=query.brand,
        english_query=query.english_query,
        chinese_query=query.chinese_query,
        search_mode="text_fallback",
    )
    await message.answer("Ищу по названию. Для точного соответствия пришлите ещё и фото товара.")
    try:
        result = await SearchService().search(
            telegram_id=_telegram_id_from_message(message),
            username=message.from_user.username if message.from_user else None,
            input_type="text",
            input_value=query.english_query,
            source_title=raw_query,
            source_category=query.detected_category,
            source_brand=query.brand,
        )
    except SearchLimitExceeded as exc:
        await message.answer(
            f"Дневной лимит поисков исчерпан ({exc.status.used}/{exc.status.limit}). Попробуйте завтра."
        )
        return
    except Exception:
        await message.answer(NO_RESULTS_MESSAGE)
        return

    await _send_product_search_result(message, result)


async def _send_product_search_result(message: Message, result) -> None:
    remember_product_search_result(_telegram_id_from_message(message), result)
    if not result.top_candidates:
        await local_owner_log_service.log_audit_from_message(
            message,
            event_type="kaspi_analysis_success",
            feature="kaspi_analysis",
            status="no_results",
            metadata={"candidate_count": len(getattr(result, "candidates", []) or [])},
        )
        await message.answer(NO_RESULTS_MESSAGE)
        return

    await local_owner_log_service.log_audit_from_message(
        message,
        event_type="kaspi_analysis_success",
        feature="kaspi_analysis",
        status="success",
        metadata={"candidate_count": len(getattr(result, "candidates", []) or [])},
    )
    await message.answer(
        format_product_results(result.candidates),
        reply_markup=product_results_keyboard(
            job_id=result.job_id,
            candidates=result.candidates,
        ),
        disable_web_page_preview=True,
    )


async def _send_kaspi_product_search(message: Message, url: str) -> None:
    telegram_id = _telegram_id_from_message(message)
    logger.info("kaspi_url_received telegram_id=%s", telegram_id)
    await message.answer("Читаю карточку Kaspi...")

    from app.parsers.kaspi_parser import parse_kaspi_product

    product = await parse_kaspi_product(url)
    logger.info(
        "kaspi_product_parsed telegram_id=%s parse_status=%s title_found=%s price_found=%s",
        telegram_id,
        product.parse_status,
        bool(product.title),
        product.price_kzt is not None,
    )
    logger.info("kaspi_image_url_found telegram_id=%s found=%s", telegram_id, bool(product.image_url))

    query = SearchQueryBuilder().build(
        product_title=product.title,
        product_url=product.url or url,
        category=product.category,
    )
    remember_pending_product_search(telegram_id, product=product, query=query)
    _debug_search_pipeline(
        "pending_search_session_created",
        detected_category=query.detected_category,
        brand=query.brand,
        english_query=query.english_query,
        chinese_query=query.chinese_query,
        search_mode="pending",
    )

    await message.answer(
        _format_pending_product_summary(product),
        reply_markup=pending_product_search_keyboard(has_kaspi_photo=bool(product.image_url)),
        disable_web_page_preview=True,
    )


async def _send_pending_product_search_with_user_photo(message: Message, pending) -> None:
    if not message.photo:
        return

    telegram_id = _telegram_id_from_message(message)
    username = message.from_user.username if message.from_user else None
    photo = message.photo[-1]
    temp_path: Path | None = None
    await message.answer("Фото получено. Ищу по фото и данным из Kaspi...")
    _debug_search_pipeline(
        "user_photo_received_for_pending_search",
        using_user_photo=True,
        using_kaspi_photo=False,
        detected_category=pending.query.detected_category,
        brand=pending.query.brand,
        english_query=pending.query.english_query,
        chinese_query=pending.query.chinese_query,
        search_mode="user_photo",
    )

    try:
        telegram_file = await message.bot.get_file(photo.file_id)
        if not telegram_file.file_path:
            await message.answer(NO_RESULTS_MESSAGE)
            return

        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".jpg")
        temp_path = Path(temp_file.name)
        temp_file.close()
        await message.bot.download_file(telegram_file.file_path, destination=temp_path)

        result = await _run_search_service_for_kaspi(
            telegram_id=telegram_id,
            username=username,
            product=pending.product,
            input_type="photo",
            input_value=f"telegram_photo:{photo.file_id}",
            image_url=_telegram_file_url(telegram_file.file_path),
            image_file_path=str(temp_path),
            query=pending.query,
            search_mode="user_photo",
            using_user_photo=True,
            using_kaspi_photo=False,
        )
    except SearchLimitExceeded as exc:
        await message.answer(
            f"Дневной лимит поисков исчерпан ({exc.status.used}/{exc.status.limit}). Попробуйте завтра."
        )
        return
    except Exception as exc:
        logger.info("search_service_failed_for_pending_photo telegram_id=%s error=%s", telegram_id, exc.__class__.__name__)
        await _send_kaspi_manual_links_fallback(message, pending.product)
        return
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)

    clear_pending_product_search(telegram_id)
    await _send_kaspi_search_result_or_fallback(message, pending.product, result)


async def _send_pending_product_search_without_user_photo(message: Message, pending, *, force_text: bool) -> None:
    telegram_id = _telegram_id_from_message(message)
    username = message.from_user.username if message.from_user else None
    use_kaspi_photo = bool(pending.product.image_url and not force_text)
    search_mode = "kaspi_photo" if use_kaspi_photo else "text_fallback"
    await message.answer("Запускаю поиск...")

    try:
        result = await _run_search_service_for_kaspi(
            telegram_id=telegram_id,
            username=username,
            product=pending.product,
            input_type="link" if use_kaspi_photo else "text",
            input_value=(pending.product.url if use_kaspi_photo else pending.query.english_query) or pending.query.english_query,
            image_url=pending.product.image_url if use_kaspi_photo else None,
            query=pending.query,
            search_mode=search_mode,
            using_user_photo=False,
            using_kaspi_photo=use_kaspi_photo,
        )
    except SearchLimitExceeded as exc:
        await message.answer(
            f"Дневной лимит поисков исчерпан ({exc.status.used}/{exc.status.limit}). Попробуйте завтра."
        )
        return
    except Exception as exc:
        logger.info("search_service_failed_for_pending_kaspi telegram_id=%s error=%s", telegram_id, exc.__class__.__name__)
        await _send_kaspi_manual_links_fallback(message, pending.product)
        return

    clear_pending_product_search(telegram_id)
    await _send_kaspi_search_result_or_fallback(message, pending.product, result)


async def _send_kaspi_search_result_or_fallback(message: Message, product: KaspiProduct, result) -> None:
    logger.info(
        "search_service_candidates_count telegram_id=%s count=%s",
        _telegram_id_from_message(message),
        len(result.top_candidates),
    )
    if _real_candidate_count(result) == 0:
        await _send_kaspi_manual_links_fallback(message, product)
        return

    logger.info("fallback_manual_links_used telegram_id=%s used=false", _telegram_id_from_message(message))
    await _send_product_search_result(message, result)


async def _run_search_service_for_kaspi(
    *,
    telegram_id: int,
    username: str | None,
    product: KaspiProduct,
    input_type: str,
    input_value: str,
    image_url: str | None,
    image_file_path: str | None = None,
    query: SearchQueryResult | None = None,
    search_mode: str = "kaspi_photo",
    using_user_photo: bool = False,
    using_kaspi_photo: bool = False,
):
    query = query or SearchQueryBuilder().build(
        product_title=product.title,
        product_url=product.url,
        category=product.category,
    )
    logger.info(
        "search_service_started_for_kaspi telegram_id=%s input_type=%s image=%s",
        telegram_id,
        input_type,
        bool(image_url or image_file_path),
    )
    _debug_search_pipeline(
        "search_service_started_for_kaspi",
        using_user_photo=using_user_photo,
        using_kaspi_photo=using_kaspi_photo,
        detected_category=query.detected_category,
        brand=query.brand,
        english_query=query.english_query,
        chinese_query=query.chinese_query,
        search_mode=search_mode,
    )
    service = SearchService()
    search_context = {
        "telegram_id": telegram_id,
        "username": username,
        "source_title": product.title,
        "source_price": float(product.price_kzt) if product.price_kzt is not None else None,
        "source_currency": "KZT" if product.price_kzt is not None else None,
        "source_url": product.url,
        "source_category": query.detected_category,
        "source_brand": query.brand,
    }
    if image_url or image_file_path:
        return await service.search(
            input_type=input_type,
            input_value=input_value,
            image_url=image_url,
            image_file_path=image_file_path,
            **search_context,
        )

    return await service.search_by_text(query=query.english_query or input_value, **search_context)


async def _send_kaspi_manual_links_fallback(message: Message, product: KaspiProduct) -> None:
    logger.info("fallback_manual_links_used telegram_id=%s used=true", _telegram_id_from_message(message))
    try:
        from app.services.china_search import generate_china_queries

        search_queries = generate_china_queries(product)
        remember_search_queries(message.chat.id, search_queries)
        await message.answer(format_search_links_message(search_queries), disable_web_page_preview=True)
    except Exception:
        await _send_single_analysis(message, product.url)


async def _send_single_analysis(message: Message, url: str) -> None:
    await message.answer("🔎 Анализирую товар и ищу кандидатов в Китае...")
    result = await _run_analysis_safely(message, url)

    if not result:
        await message.answer("⚠️ Не удалось проверить товар. Попробуй ещё раз или отправь другую ссылку Kaspi.")
        return

    remember_search_queries(message.chat.id, result.search_queries)
    _remember_analysis(message, result)
    await message.answer(
        format_analysis_result(result),
        reply_markup=analysis_actions_keyboard(),
        disable_web_page_preview=True,
    )


async def _send_batch_analysis(message: Message, urls: list[str]) -> None:
    await message.answer(
        f"📦 Нашёл {len(urls)} ссылок Kaspi.\n"
        "Начинаю пакетную проверку..."
    )
    results: list[AnalysisResult] = []
    failed_count = 0

    for index, url in enumerate(urls, start=1):
        await message.answer(f"🔎 Проверяю товар {index}/{len(urls)}...")
        result = await _run_analysis_safely(message, url)

        if not result:
            failed_count += 1
            await message.answer("⚠️ Этот товар не удалось проверить. Продолжаю со следующими ссылками.")
            continue

        results.append(result)
        remember_search_queries(message.chat.id, result.search_queries)
        _remember_analysis(message, result)
        await message.answer(format_analysis_result(result), disable_web_page_preview=True)

    await message.answer(format_batch_summary(results, failed_count))


async def _send_manual_candidate_comparison(message: Message, urls: list[str]) -> None:
    last_result = await _get_last_analysis_for_message(message)
    if not last_result:
        await message.answer("Сначала отправь ссылку Kaspi, потом ссылки на товары из Китая для сравнения.")
        return

    await message.answer("🔎 Сравниваю ссылки с последним Kaspi товаром...")

    from app.services.candidate_detail_parser import parse_candidate_product_url
    from app.services.margin_calculator import estimate_margin
    from app.services.recommendation_service import build_recommendation

    parsed_candidates: list[CandidateProduct] = []
    for url in urls[:MAX_CANDIDATE_LINKS]:
        parsed_candidates.append(await parse_candidate_product_url(url))

    scored_candidates = await _score_manual_candidates(last_result.product, parsed_candidates)
    scored_candidates = sorted(scored_candidates, key=lambda candidate: candidate.similarity_score, reverse=True)
    best_margin_summary = estimate_margin(
        last_result.product.price_kzt,
        scored_candidates[0].price if scored_candidates else None,
    )
    recommendation = build_recommendation(last_result.product, scored_candidates, best_margin_summary)

    manual_result = AnalysisResult(
        product=last_result.product,
        candidates=scored_candidates,
        search_queries=last_result.search_queries,
        margin_summary=format_manual_margin_summary(last_result.product, scored_candidates),
        verdict=recommendation.verdict,
        verdict_reason=recommendation.reason,
        candidates_found=bool(scored_candidates),
        analysis_id=last_result.analysis_id,
        collector_results=last_result.collector_results,
    )
    _remember_analysis(message, manual_result)
    remember_candidate_results(_telegram_id_from_message(message), scored_candidates)

    await message.answer(
        format_manual_candidate_comparison(manual_result, MAX_CANDIDATE_LINKS),
        disable_web_page_preview=True,
    )


async def _score_manual_candidates(
    product: KaspiProduct,
    candidates: list[CandidateProduct],
) -> list[CandidateProduct]:
    from app.services.matching_service import score_candidate_match

    scored: list[CandidateProduct] = []
    for candidate in candidates:
        try:
            score, reason = await score_candidate_match(product, candidate)
        except Exception:
            score, reason = 0, "низкая похожесть, нужна ручная проверка"

        if candidate.parse_status in {"blocked", "login_required"}:
            score = 0
            reason = candidate.reason or "страница товара требует ручной проверки"

        scored.append(
            CandidateProduct(
                marketplace=candidate.marketplace,
                title=candidate.title,
                price=candidate.price,
                product_url=candidate.product_url,
                image_url=candidate.image_url,
                rating=getattr(candidate, "rating", None),
                orders=getattr(candidate, "orders", None),
                source_query=getattr(candidate, "source_query", None),
                extraction_method=getattr(candidate, "extraction_method", None),
                similarity_score=score,
                reason=reason or candidate.reason,
                parse_status=candidate.parse_status,
                is_mock=getattr(candidate, "is_mock", False),
                source_mode=getattr(candidate, "source_mode", None),
                provider_name=getattr(candidate, "provider_name", None),
            )
        )

    return scored


async def _run_analysis_safely(message: Message, url: str) -> AnalysisResult | None:
    telegram_id = _telegram_id_from_message(message)
    username = message.from_user.username if message.from_user else None

    try:
        from app.services.analysis_orchestrator import run_product_analysis

        return await run_product_analysis(
            telegram_id=telegram_id,
            username=username,
            kaspi_url=url,
        )
    except Exception:
        try:
            return await _run_analysis_without_history(url)
        except Exception:
            return None


async def _run_analysis_without_history(url: str) -> AnalysisResult:
    from app.parsers.kaspi_parser import infer_title_from_url, parse_kaspi_product
    from app.schemas.product import (
        CandidateProduct,
        ChinaSearchQueries as ChinaSearchQueriesSchema,
        KaspiProduct,
    )
    from app.services.candidate_finder import find_candidate_products_with_status
    from app.services.china_search import generate_china_queries
    from app.services.margin_calculator import estimate_margin
    from app.services.recommendation_service import build_recommendation

    try:
        parsed_product = await parse_kaspi_product(url)
        product = _product_schema_from_object(parsed_product, KaspiProduct)
    except Exception as exc:
        product = KaspiProduct(
            url=url,
            title=infer_title_from_url(url),
            price_kzt=None,
            image_url=None,
            category=None,
            product_code=None,
            availability="неизвестно",
            parse_status=f"fallback_error:{exc.__class__.__name__}",
            confidence=20,
        )

    search_queries = _search_queries_schema_from_object(
        generate_china_queries(product),
        ChinaSearchQueriesSchema,
    )
    search_result = await find_candidate_products_with_status(product)
    candidates = [_candidate_schema_from_object(candidate, CandidateProduct) for candidate in search_result.candidates]
    margin_summary = estimate_margin(product.price_kzt, candidates[0].price if candidates else None)
    recommendation = build_recommendation(product, candidates, margin_summary)

    return AnalysisResult(
        product=product,
        candidates=candidates,
        search_queries=search_queries,
        margin_summary=margin_summary,
        verdict=recommendation.verdict,
        verdict_reason=recommendation.reason,
        candidates_found=bool(candidates),
        analysis_id=None,
        collector_results=search_result.collector_results,
    )


def _remember_analysis(message: Message, result: AnalysisResult) -> None:
    remember_analysis(_telegram_id_from_message(message), result)


def _format_pending_product_summary(product: KaspiProduct) -> str:
    title = product.title or "Товар Kaspi"
    price = f"{product.price_kzt:,}".replace(",", " ") + " ₸" if product.price_kzt is not None else "не удалось определить"
    category = product.category or "не определена"
    return (
        f"✅ Товар найден: {title}\n\n"
        f"Цена: {price}\n"
        f"Категория: {category}\n\n"
        "Для более точного поиска отправьте фото товара крупным планом.\n"
        "Так бот сможет искать по визуальному сходству, а не только по названию.\n\n"
        "Можете также нажать:\n"
        "🔎 Искать по фото из Kaspi"
    )


def _debug_search_pipeline(event: str, **values) -> None:
    if not settings.debug_search_pipeline:
        return

    safe_values = " ".join(f"{key}={value}" for key, value in values.items())
    logger.info("%s %s", event, safe_values)


async def _get_last_analysis_for_message(message: Message) -> AnalysisResult | None:
    telegram_id = _telegram_id_from_message(message)
    cached_result = get_last_analysis(telegram_id)
    if cached_result:
        return cached_result

    try:
        from app.db.repositories import get_last_analyses_by_telegram_id
        from app.services.china_search import generate_china_queries
        from app.services.margin_calculator import estimate_margin

        rows = await get_last_analyses_by_telegram_id(telegram_id, limit=1)
        if not rows:
            return None

        row = rows[0]
        product = KaspiProduct(
            url=row.kaspi_url,
            title=row.kaspi_title,
            price_kzt=row.kaspi_price_kzt,
            image_url=row.kaspi_image_url,
            category=row.category,
            product_code=None,
            availability=row.availability,
            parse_status="history",
            confidence=0,
        )
        candidates = [
            CandidateProduct(
                marketplace=candidate.marketplace,
                title=candidate.title,
                price=candidate.price,
                product_url=candidate.product_url,
                image_url=candidate.image_url,
                similarity_score=candidate.similarity_score,
                reason=candidate.reason or "",
            )
            for candidate in list(row.candidates or [])
        ]
        result = AnalysisResult(
            product=product,
            candidates=candidates,
            search_queries=generate_china_queries(product),
            margin_summary=row.margin_summary
            or estimate_margin(product.price_kzt, candidates[0].price if candidates else None),
            verdict=row.verdict or "⚠️ Нужна ручная проверка",
            verdict_reason="последний сохранённый Kaspi товар",
            candidates_found=bool(candidates),
            analysis_id=row.id,
        )
        remember_analysis(telegram_id, result)
        return result
    except Exception:
        return None


def _product_schema_from_object(product: object, schema_class: type) -> object:
    return schema_class(
        url=getattr(product, "url", ""),
        title=getattr(product, "title", None),
        price_kzt=getattr(product, "price_kzt", None),
        image_url=getattr(product, "image_url", None),
        category=getattr(product, "category", None),
        product_code=getattr(product, "product_code", None),
        availability=getattr(product, "availability", None),
        parse_status=getattr(product, "parse_status", "unknown"),
        confidence=getattr(product, "confidence", 0),
    )


def _candidate_schema_from_object(candidate: object, schema_class: type) -> object:
    return schema_class(
        marketplace=getattr(candidate, "marketplace", ""),
        title=getattr(candidate, "title", ""),
        price=getattr(candidate, "price", None),
        product_url=getattr(candidate, "product_url", ""),
        image_url=getattr(candidate, "image_url", None),
        rating=getattr(candidate, "rating", None),
        orders=getattr(candidate, "orders", None),
        source_query=getattr(candidate, "source_query", None),
        extraction_method=getattr(candidate, "extraction_method", None),
        similarity_score=getattr(candidate, "similarity_score", 0),
        reason=getattr(candidate, "reason", ""),
        parse_status=getattr(candidate, "parse_status", "ok"),
        is_mock=getattr(candidate, "is_mock", False),
        source_mode=getattr(candidate, "source_mode", None),
        provider_name=getattr(candidate, "provider_name", None),
    )


def _search_queries_schema_from_object(search_queries: object, schema_class: type) -> object:
    return schema_class(
        english_queries=list(getattr(search_queries, "english_queries", []) or []),
        chinese_queries=list(getattr(search_queries, "chinese_queries", []) or []),
        aliexpress_url=getattr(search_queries, "aliexpress_url", ""),
        alibaba_url=getattr(search_queries, "alibaba_url", ""),
        url_1688=getattr(search_queries, "url_1688", ""),
    )


def _telegram_id_from_message(message: Message) -> int:
    if message.from_user:
        return message.from_user.id

    return message.chat.id


def _real_candidate_count(result) -> int:
    value = getattr(result, "real_candidate_count", None)
    if value is not None:
        return int(value)

    return len(getattr(result, "candidates", []) or [])


def _telegram_id_from_callback(callback: CallbackQuery) -> int:
    if callback.from_user:
        return callback.from_user.id

    if callback.message:
        return callback.message.chat.id

    return 0


def _telegram_file_url(file_path: str) -> str:
    return f"https://api.telegram.org/file/bot{settings.bot_token}/{quote(file_path, safe='/')}"


def _extract_first_url(text: str) -> str | None:
    match = ANY_URL_RE.search(text.strip())
    if not match:
        return None

    return match.group(0).rstrip(").,]")


def _looks_like_image_url(url: str) -> bool:
    return bool(IMAGE_URL_RE.match(url.strip()))


def _extract_public_kaspi_product_urls(text: str) -> list[str]:
    urls: list[str] = []

    for match in KASPI_PRODUCT_URL_RE.finditer(text.strip()):
        urls.append(match.group(0).rstrip(").,]"))

    return urls


def _extract_candidate_product_urls(text: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    for match in CANDIDATE_PRODUCT_URL_RE.finditer(text.strip()):
        url = match.group(0).rstrip(").,]")
        if not url.lower().startswith(("http://", "https://")):
            url = f"https://{url}"
        is_valid, _ = validate_candidate_url(url)
        if not is_valid:
            continue
        normalized = url.lower().rstrip("/")
        if normalized in seen:
            continue
        seen.add(normalized)
        urls.append(url)
        if len(urls) >= MAX_CANDIDATE_LINKS:
            break

    return urls
