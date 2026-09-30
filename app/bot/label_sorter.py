from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from pathlib import Path

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import FSInputFile, Message

from app.services.label_sorter_service import (
    InvalidLabelArchiveError,
    InvalidLabelPdfError,
    LabelSorterLimitError,
    NoPdfLabelsError,
    TrackingNumberNotFoundError,
    UnsafeZipPathError,
    UnsupportedPageSizeError,
    get_label_sorter_limits,
    normalize_page_size,
    sort_labels_archive,
)


router = Router(name="label_sorter")
logger = logging.getLogger(__name__)
LABEL_SORTER_JOB_LOCK = asyncio.Lock()

DEFAULT_PAGE_SIZE = "120x75"
SORT_LABELS_BUSY_MESSAGE = "Сейчас уже обрабатывается другой архив. Попробуйте чуть позже."
SORT_LABELS_LIMIT_MESSAGE = "Архив превышает допустимые лимиты по размеру или количеству PDF."
SORT_LABELS_INSTRUCTION = (
    "Загрузите ZIP с PDF-накладными и укажите в подписи /sort_labels. "
    "Размер по умолчанию: 120x75 мм. Также можно: /sort_labels 75x120."
)


@router.message(Command("labels"))
async def labels_handler(message: Message) -> None:
    await message.answer(SORT_LABELS_INSTRUCTION)


@router.message(Command("sort_labels"))
async def sort_labels_handler(message: Message) -> None:
    try:
        page_size = _page_size_from_message(message)
    except UnsupportedPageSizeError:
        await message.answer("Поддерживаемые размеры: 120x75 и 75x120 мм.")
        return

    document = message.document
    if document is None:
        await message.answer(SORT_LABELS_INSTRUCTION)
        return
    if not document.file_name or Path(document.file_name).suffix.lower() != ".zip":
        await message.answer("Нужен ZIP-архив с PDF-накладными.")
        return

    limits = get_label_sorter_limits()
    zip_size_bytes = _document_file_size(document)
    if zip_size_bytes is not None and zip_size_bytes > limits.max_zip_bytes:
        logger.warning(
            "label_sorter_job_rejected_limit reason=max_zip_bytes "
            "pdf_count=0 zip_size_bytes=%s duration_seconds=0.000",
            zip_size_bytes,
        )
        await message.answer(SORT_LABELS_LIMIT_MESSAGE)
        return

    if LABEL_SORTER_JOB_LOCK.locked():
        logger.warning(
            "label_sorter_job_rejected_busy pdf_count=0 zip_size_bytes=%s "
            "duration_seconds=0.000",
            zip_size_bytes or 0,
        )
        await message.answer(SORT_LABELS_BUSY_MESSAGE)
        return

    await LABEL_SORTER_JOB_LOCK.acquire()
    started_at = time.perf_counter()
    pdf_count = 0
    status = "failed"
    logger.info(
        "label_sorter_job_started pdf_count=0 zip_size_bytes=%s duration_seconds=0.000",
        zip_size_bytes or 0,
    )

    try:
        telegram_file = await message.bot.get_file(document.file_id)
        if not telegram_file.file_path:
            status = "download_failed"
            await message.answer("Не удалось скачать ZIP-архив. Попробуйте ещё раз.")
            return

        with tempfile.TemporaryDirectory(prefix="telegram-label-sorter-") as temp_dir:
            work_dir = Path(temp_dir)
            archive_path = work_dir / "labels.zip"
            output_name = f"sorted_labels_{page_size}.pdf"
            output_path = work_dir / output_name
            await message.bot.download_file(
                telegram_file.file_path,
                destination=archive_path,
            )
            zip_size_bytes = archive_path.stat().st_size
            result = await asyncio.to_thread(
                sort_labels_archive,
                archive_path,
                output_path,
                page_size=page_size,
            )
            pdf_count = result.pdf_count
            await message.answer_document(
                FSInputFile(output_path, filename=output_name),
                caption=(
                    f"Готово: {result.pdf_count} PDF, {result.page_count} стр. "
                    f"Размер {result.page_size} мм."
                ),
            )
            status = "succeeded"
    except LabelSorterLimitError as exc:
        status = "rejected_limit"
        pdf_count = exc.pdf_count
        logger.warning(
            "label_sorter_job_rejected_limit reason=%s pdf_count=%s "
            "zip_size_bytes=%s duration_seconds=%.3f",
            exc.reason,
            pdf_count,
            zip_size_bytes or 0,
            time.perf_counter() - started_at,
        )
        await message.answer(SORT_LABELS_LIMIT_MESSAGE)
    except UnsafeZipPathError:
        await message.answer("ZIP-архив содержит небезопасные пути и отклонён.")
    except NoPdfLabelsError:
        await message.answer("В ZIP-архиве нет PDF-файлов.")
    except TrackingNumberNotFoundError as exc:
        await message.answer(
            "Не удалось определить номер накладной из имени PDF: "
            f"{_error_filename(exc)}"
        )
    except InvalidLabelArchiveError:
        await message.answer("Не удалось открыть ZIP-архив.")
    except InvalidLabelPdfError:
        await message.answer("Не удалось обработать один из PDF-файлов.")
    except Exception:
        logger.exception("label_sorter_failed")
        await message.answer("Не удалось отсортировать накладные. Попробуйте ещё раз.")
    finally:
        logger.info(
            "label_sorter_job_finished status=%s pdf_count=%s "
            "zip_size_bytes=%s duration_seconds=%.3f",
            status,
            pdf_count,
            zip_size_bytes or 0,
            time.perf_counter() - started_at,
        )
        LABEL_SORTER_JOB_LOCK.release()


def _page_size_from_message(message: Message) -> str:
    command_text = (message.caption or message.text or "").strip()
    parts = command_text.split()
    if len(parts) < 2:
        return DEFAULT_PAGE_SIZE
    return normalize_page_size(parts[1])


def _error_filename(exc: Exception) -> str:
    message = str(exc)
    _, separator, filename = message.rpartition(": ")
    return filename if separator else "неизвестный файл"


def _document_file_size(document: object) -> int | None:
    raw_size = getattr(document, "file_size", None)
    if raw_size is None:
        return None
    try:
        size = int(raw_size)
    except (TypeError, ValueError):
        return None
    return max(0, size)
