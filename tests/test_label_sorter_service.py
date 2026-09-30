from __future__ import annotations

from pathlib import Path
from zipfile import ZipFile

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

from app.services.label_sorter_service import (
    LabelSorterLimitError,
    LabelSorterLimits,
    MM_TO_PDF_POINTS,
    NoPdfLabelsError,
    UnsafeZipPathError,
    extract_label_pdfs,
    extract_tracking_number,
    get_label_sorter_limits,
    sort_label_files,
    sort_labels_archive,
)


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("W_977860346.pdf", 977860346),
        ("977860346.pdf", 977860346),
        ("W-977860346.pdf", 977860346),
        ("w_0000123.PDF", 123),
    ],
)
def test_extract_tracking_number_from_supported_filenames(
    filename: str,
    expected: int,
) -> None:
    assert extract_tracking_number(filename) == expected


def test_sort_label_files_uses_numeric_tracking_order(tmp_path: Path) -> None:
    paths = [
        tmp_path / "W_100.pdf",
        tmp_path / "W_20.pdf",
        tmp_path / "3.pdf",
    ]

    assert [path.name for path in sort_label_files(paths)] == [
        "3.pdf",
        "W_20.pdf",
        "W_100.pdf",
    ]


def test_builds_combined_pdf_in_sorted_file_order(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    _write_marker_pdf(source_dir / "W_30.pdf", marker=30)
    _write_marker_pdf(source_dir / "W_10.pdf", marker=10)
    _write_marker_pdf(source_dir / "W_20.pdf", marker=20)
    archive_path = tmp_path / "labels.zip"
    with ZipFile(archive_path, "w") as archive:
        for filename in ("W_30.pdf", "W_10.pdf", "W_20.pdf"):
            archive.write(source_dir / filename, arcname=filename)

    output_path = tmp_path / "sorted.pdf"
    result = sort_labels_archive(archive_path, output_path)

    reader = PdfReader(output_path)
    page_data = [page.get_contents().get_data() for page in reader.pages]
    assert result.tracking_numbers == (10, 20, 30)
    assert [
        b"10 1 2 3 re" in page_data[0],
        b"20 1 2 3 re" in page_data[1],
        b"30 1 2 3 re" in page_data[2],
    ] == [True, True, True]


@pytest.mark.parametrize(
    ("page_size", "expected_mm"),
    [
        ("120x75", (120.0, 75.0)),
        ("75x120", (75.0, 120.0)),
    ],
)
def test_output_page_size_matches_requested_millimetres(
    tmp_path: Path,
    page_size: str,
    expected_mm: tuple[float, float],
) -> None:
    source_pdf = tmp_path / "W_123.pdf"
    _write_marker_pdf(source_pdf, marker=123, width=300, height=200)
    archive_path = tmp_path / "labels.zip"
    with ZipFile(archive_path, "w") as archive:
        archive.write(source_pdf, arcname=source_pdf.name)

    output_path = tmp_path / f"sorted-{page_size}.pdf"
    sort_labels_archive(archive_path, output_path, page_size=page_size)

    page = PdfReader(output_path).pages[0]
    assert float(page.mediabox.width) == pytest.approx(
        expected_mm[0] * MM_TO_PDF_POINTS,
        abs=0.001,
    )
    assert float(page.mediabox.height) == pytest.approx(
        expected_mm[1] * MM_TO_PDF_POINTS,
        abs=0.001,
    )


def test_source_page_is_scaled_proportionally_and_centered(tmp_path: Path) -> None:
    source_pdf = tmp_path / "W_123.pdf"
    _write_marker_pdf(source_pdf, marker=123, width=200, height=100)
    archive_path = tmp_path / "labels.zip"
    with ZipFile(archive_path, "w") as archive:
        archive.write(source_pdf, arcname=source_pdf.name)

    output_path = tmp_path / "sorted.pdf"
    sort_labels_archive(archive_path, output_path, page_size="120x75")

    page = PdfReader(output_path).pages[0]
    matrices = [
        operands
        for operands, operator in page.get_contents().operations
        if operator == b"cm"
    ]
    assert matrices
    scale_x, _, _, scale_y, translate_x, translate_y = map(float, matrices[0])
    target_width = 120.0 * MM_TO_PDF_POINTS
    target_height = 75.0 * MM_TO_PDF_POINTS
    expected_scale = min(target_width / 200.0, target_height / 100.0)

    assert scale_x == pytest.approx(expected_scale)
    assert scale_y == pytest.approx(expected_scale)
    assert translate_x == pytest.approx((target_width - 200.0 * expected_scale) / 2.0)
    assert translate_y == pytest.approx((target_height - 100.0 * expected_scale) / 2.0)


@pytest.mark.parametrize(
    "unsafe_name",
    ["../W_123.pdf", "folder/../../W_123.pdf", "C:/W_123.pdf"],
)
def test_zip_extraction_rejects_unsafe_paths(
    tmp_path: Path,
    unsafe_name: str,
) -> None:
    source_pdf = tmp_path / "W_123.pdf"
    _write_marker_pdf(source_pdf, marker=123)
    archive_path = tmp_path / "unsafe.zip"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr(unsafe_name, source_pdf.read_bytes())

    with pytest.raises(UnsafeZipPathError):
        extract_label_pdfs(archive_path, tmp_path / "extracted")


def test_zip_with_no_pdfs_is_rejected(tmp_path: Path) -> None:
    archive_path = tmp_path / "empty-labels.zip"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("readme.txt", "no labels")

    with pytest.raises(NoPdfLabelsError):
        extract_label_pdfs(archive_path, tmp_path / "extracted")


def test_zip_with_more_than_500_pdfs_is_rejected(tmp_path: Path) -> None:
    archive_path = tmp_path / "too-many-labels.zip"
    with ZipFile(archive_path, "w") as archive:
        for index in range(501):
            archive.writestr(f"W_{index}.pdf", b"")

    with pytest.raises(LabelSorterLimitError) as exc_info:
        extract_label_pdfs(archive_path, tmp_path / "extracted")

    assert exc_info.value.reason == "max_pdfs"
    assert exc_info.value.pdf_count == 501


def test_oversized_single_pdf_is_rejected(tmp_path: Path) -> None:
    archive_path = tmp_path / "oversized-pdf.zip"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("W_1.pdf", b"x" * 1_025)

    limits = LabelSorterLimits(
        max_pdfs=500,
        max_zip_bytes=1024 * 1024,
        max_uncompressed_bytes=1024 * 1024,
        max_single_pdf_bytes=1_024,
    )
    with pytest.raises(LabelSorterLimitError) as exc_info:
        extract_label_pdfs(
            archive_path,
            tmp_path / "extracted",
            limits=limits,
        )

    assert exc_info.value.reason == "max_single_pdf_bytes"


def test_oversized_total_uncompressed_zip_is_rejected(tmp_path: Path) -> None:
    archive_path = tmp_path / "oversized-uncompressed.zip"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("W_1.pdf", b"x" * 768)
        archive.writestr("W_2.pdf", b"y" * 768)

    limits = LabelSorterLimits(
        max_pdfs=500,
        max_zip_bytes=1024 * 1024,
        max_uncompressed_bytes=1_024,
        max_single_pdf_bytes=1_024,
    )
    with pytest.raises(LabelSorterLimitError) as exc_info:
        extract_label_pdfs(
            archive_path,
            tmp_path / "extracted",
            limits=limits,
        )

    assert exc_info.value.reason == "max_uncompressed_bytes"
    assert exc_info.value.uncompressed_size_bytes == 1_536


def test_label_sorter_limit_defaults(monkeypatch) -> None:
    for variable in (
        "LABEL_SORTER_MAX_PDFS",
        "LABEL_SORTER_MAX_ZIP_MB",
        "LABEL_SORTER_MAX_UNCOMPRESSED_MB",
        "LABEL_SORTER_MAX_SINGLE_PDF_MB",
    ):
        monkeypatch.delenv(variable, raising=False)

    limits = get_label_sorter_limits()

    assert limits == LabelSorterLimits(
        max_pdfs=500,
        max_zip_bytes=100 * 1024 * 1024,
        max_uncompressed_bytes=256 * 1024 * 1024,
        max_single_pdf_bytes=20 * 1024 * 1024,
    )


def _write_marker_pdf(
    path: Path,
    *,
    marker: int,
    width: float = 200,
    height: float = 100,
) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=width, height=height)
    content = DecodedStreamObject()
    content.set_data(f"q\n0 0 0 rg\n{marker} 1 2 3 re\nf\nQ\n".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)
    with path.open("wb") as output:
        writer.write(output)
