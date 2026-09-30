from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

from app.bot import label_sorter
from app.services.label_sorter_service import LabelSortResult


class FakeBot:
    def __init__(self) -> None:
        self.get_file_calls = 0
        self.download_file_calls = 0

    async def get_file(self, file_id: str) -> SimpleNamespace:
        self.get_file_calls += 1
        assert file_id == "zip-file-id"
        return SimpleNamespace(file_path="documents/labels.zip")

    async def download_file(self, file_path: str, destination: Path) -> None:
        self.download_file_calls += 1
        assert file_path == "documents/labels.zip"
        destination.write_bytes(b"fake zip")


class FakeMessage:
    def __init__(
        self,
        *,
        caption: str,
        with_document: bool = True,
        file_size: int | None = None,
    ) -> None:
        self.caption = caption
        self.text = None
        self.document = (
            SimpleNamespace(
                file_id="zip-file-id",
                file_name="labels.zip",
                file_size=file_size,
            )
            if with_document
            else None
        )
        self.bot = FakeBot()
        self.answers: list[str] = []
        self.sent_documents: list[dict[str, object]] = []

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append(text)

    async def answer_document(self, document, **kwargs: object) -> None:
        self.sent_documents.append(
            {
                "filename": document.filename,
                "content": Path(document.path).read_bytes(),
                **kwargs,
            }
        )


def test_sort_labels_handler_returns_requested_orientation(monkeypatch) -> None:
    def fake_sort_labels_archive(
        zip_path: Path,
        output_path: Path,
        *,
        page_size: str,
    ) -> LabelSortResult:
        assert zip_path.read_bytes() == b"fake zip"
        assert page_size == "75x120"
        output_path.write_bytes(b"%PDF-sorted")
        return LabelSortResult(
            pdf_count=3,
            page_count=3,
            page_size=page_size,
            tracking_numbers=(10, 20, 30),
        )

    monkeypatch.setattr(label_sorter, "sort_labels_archive", fake_sort_labels_archive)
    message = FakeMessage(caption="/sort_labels 75x120")

    asyncio.run(label_sorter.sort_labels_handler(message))

    assert message.answers == []
    assert message.sent_documents == [
        {
            "filename": "sorted_labels_75x120.pdf",
            "content": b"%PDF-sorted",
            "caption": "Готово: 3 PDF, 3 стр. Размер 75x120 мм.",
        }
    ]


def test_sort_labels_command_without_document_returns_instruction() -> None:
    message = FakeMessage(caption="/sort_labels", with_document=False)

    asyncio.run(label_sorter.sort_labels_handler(message))

    assert message.answers == [label_sorter.SORT_LABELS_INSTRUCTION]
    assert message.sent_documents == []


def test_labels_command_returns_zip_instruction_without_processing() -> None:
    message = FakeMessage(caption="/labels")

    asyncio.run(label_sorter.labels_handler(message))

    assert message.answers == [label_sorter.SORT_LABELS_INSTRUCTION]
    assert "ZIP" in message.answers[0]
    assert "/sort_labels" in message.answers[0]
    assert "120x75" in message.answers[0]
    assert "75x120" in message.answers[0]
    assert message.bot.get_file_calls == 0
    assert message.bot.download_file_calls == 0
    assert message.sent_documents == []


def test_sort_labels_handler_rejects_second_concurrent_job(monkeypatch, caplog) -> None:
    started = threading.Event()
    release = threading.Event()

    def blocking_sort_labels_archive(
        zip_path: Path,
        output_path: Path,
        *,
        page_size: str,
    ) -> LabelSortResult:
        started.set()
        assert release.wait(timeout=2)
        output_path.write_bytes(b"%PDF-sorted")
        return LabelSortResult(
            pdf_count=1,
            page_count=1,
            page_size=page_size,
            tracking_numbers=(1,),
        )

    monkeypatch.setattr(
        label_sorter,
        "sort_labels_archive",
        blocking_sort_labels_archive,
    )
    first_message = FakeMessage(caption="/sort_labels")
    second_message = FakeMessage(caption="/sort_labels")

    async def run_concurrently() -> None:
        first_job = asyncio.create_task(label_sorter.sort_labels_handler(first_message))
        try:
            assert await asyncio.to_thread(started.wait, 1)
            await label_sorter.sort_labels_handler(second_message)
        finally:
            release.set()
            await first_job

    asyncio.run(run_concurrently())

    assert second_message.answers == [label_sorter.SORT_LABELS_BUSY_MESSAGE]
    assert second_message.bot.get_file_calls == 0
    assert second_message.bot.download_file_calls == 0
    assert "label_sorter_job_rejected_busy" in caplog.text


def test_oversized_telegram_zip_is_rejected_before_download(caplog) -> None:
    max_zip_bytes = label_sorter.get_label_sorter_limits().max_zip_bytes
    message = FakeMessage(
        caption="/sort_labels",
        file_size=max_zip_bytes + 1,
    )

    asyncio.run(label_sorter.sort_labels_handler(message))

    assert message.answers == [label_sorter.SORT_LABELS_LIMIT_MESSAGE]
    assert message.bot.get_file_calls == 0
    assert message.bot.download_file_calls == 0
    assert "label_sorter_job_rejected_limit" in caplog.text
