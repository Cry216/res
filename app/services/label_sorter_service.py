from __future__ import annotations

import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from os import getenv
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, LargeZipFile, ZipFile, ZipInfo

from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.errors import PdfReadError


MM_TO_PDF_POINTS = 72.0 / 25.4
SUPPORTED_PAGE_SIZES_MM: dict[str, tuple[float, float]] = {
    "120x75": (120.0, 75.0),
    "75x120": (75.0, 120.0),
}
MAX_ARCHIVE_MEMBERS = 5_000
MEBIBYTE = 1024 * 1024
DEFAULT_LABEL_SORTER_MAX_PDFS = 500
DEFAULT_LABEL_SORTER_MAX_ZIP_MB = 100
DEFAULT_LABEL_SORTER_MAX_UNCOMPRESSED_MB = 256
DEFAULT_LABEL_SORTER_MAX_SINGLE_PDF_MB = 20

_TRACKING_NUMBER_RE = re.compile(r"^(?:W[-_])?(\d+)$", flags=re.IGNORECASE)


class LabelSorterError(Exception):
    """Base error for user-correctable label sorting failures."""


class UnsupportedPageSizeError(LabelSorterError):
    pass


class InvalidLabelArchiveError(LabelSorterError):
    pass


class UnsafeZipPathError(InvalidLabelArchiveError):
    pass


class NoPdfLabelsError(LabelSorterError):
    pass


class TrackingNumberNotFoundError(LabelSorterError):
    pass


class InvalidLabelPdfError(LabelSorterError):
    pass


class LabelSorterLimitError(InvalidLabelArchiveError):
    def __init__(
        self,
        message: str,
        *,
        reason: str,
        pdf_count: int = 0,
        uncompressed_size_bytes: int = 0,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.pdf_count = pdf_count
        self.uncompressed_size_bytes = uncompressed_size_bytes


@dataclass(frozen=True, slots=True)
class LabelSorterLimits:
    max_pdfs: int
    max_zip_bytes: int
    max_uncompressed_bytes: int
    max_single_pdf_bytes: int


@dataclass(frozen=True, slots=True)
class LabelSortResult:
    pdf_count: int
    page_count: int
    page_size: str
    tracking_numbers: tuple[int, ...]


def get_label_sorter_limits() -> LabelSorterLimits:
    return LabelSorterLimits(
        max_pdfs=_positive_env_int(
            "LABEL_SORTER_MAX_PDFS",
            DEFAULT_LABEL_SORTER_MAX_PDFS,
        ),
        max_zip_bytes=(
            _positive_env_int(
                "LABEL_SORTER_MAX_ZIP_MB",
                DEFAULT_LABEL_SORTER_MAX_ZIP_MB,
            )
            * MEBIBYTE
        ),
        max_uncompressed_bytes=(
            _positive_env_int(
                "LABEL_SORTER_MAX_UNCOMPRESSED_MB",
                DEFAULT_LABEL_SORTER_MAX_UNCOMPRESSED_MB,
            )
            * MEBIBYTE
        ),
        max_single_pdf_bytes=(
            _positive_env_int(
                "LABEL_SORTER_MAX_SINGLE_PDF_MB",
                DEFAULT_LABEL_SORTER_MAX_SINGLE_PDF_MB,
            )
            * MEBIBYTE
        ),
    )


def extract_tracking_number(filename: str | Path) -> int:
    """Extract the numeric tracking number from a supported PDF filename."""
    path = Path(filename)
    if path.suffix.lower() != ".pdf":
        raise TrackingNumberNotFoundError(f"Not a PDF filename: {path.name}")

    match = _TRACKING_NUMBER_RE.fullmatch(path.stem)
    if not match:
        raise TrackingNumberNotFoundError(
            f"Tracking number not found in filename: {path.name}"
        )
    return int(match.group(1))


def sort_label_files(paths: list[Path] | tuple[Path, ...]) -> list[Path]:
    """Return label PDF paths in numeric tracking-number order."""
    return sorted(
        paths,
        key=lambda path: (extract_tracking_number(path.name), path.name.casefold()),
    )


def normalize_page_size(page_size: str) -> str:
    normalized = re.sub(r"\s+", "", page_size.lower()).replace("*", "x")
    normalized = normalized.replace("mm", "")
    if normalized not in SUPPORTED_PAGE_SIZES_MM:
        raise UnsupportedPageSizeError(f"Unsupported page size: {page_size}")
    return normalized


def page_size_points(page_size: str) -> tuple[float, float]:
    normalized = normalize_page_size(page_size)
    width_mm, height_mm = SUPPORTED_PAGE_SIZES_MM[normalized]
    return width_mm * MM_TO_PDF_POINTS, height_mm * MM_TO_PDF_POINTS


def extract_label_pdfs(
    zip_path: Path,
    destination: Path,
    *,
    limits: LabelSorterLimits | None = None,
) -> list[Path]:
    """Safely extract only PDF members from a ZIP archive."""
    limits = limits or get_label_sorter_limits()
    destination = destination.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    extracted_paths: list[Path] = []

    try:
        with ZipFile(zip_path) as archive:
            members = archive.infolist()
            if len(members) > MAX_ARCHIVE_MEMBERS:
                raise InvalidLabelArchiveError("ZIP archive contains too many files")

            pdf_members: list[tuple[ZipInfo, Path]] = []
            total_size = 0
            for member in members:
                relative_path = _safe_zip_member_path(member)
                if member.is_dir():
                    continue
                total_size += max(0, member.file_size)
                if relative_path.suffix.lower() != ".pdf":
                    continue
                pdf_members.append((member, relative_path))

            pdf_count = len(pdf_members)
            if pdf_count > limits.max_pdfs:
                raise LabelSorterLimitError(
                    "ZIP archive contains too many PDF files",
                    reason="max_pdfs",
                    pdf_count=pdf_count,
                    uncompressed_size_bytes=total_size,
                )
            if total_size > limits.max_uncompressed_bytes:
                raise LabelSorterLimitError(
                    "ZIP archive is too large after extraction",
                    reason="max_uncompressed_bytes",
                    pdf_count=pdf_count,
                    uncompressed_size_bytes=total_size,
                )
            oversized_pdf = next(
                (
                    member
                    for member, _ in pdf_members
                    if member.file_size > limits.max_single_pdf_bytes
                ),
                None,
            )
            if oversized_pdf is not None:
                raise LabelSorterLimitError(
                    f"PDF file is too large: {oversized_pdf.filename}",
                    reason="max_single_pdf_bytes",
                    pdf_count=pdf_count,
                    uncompressed_size_bytes=total_size,
                )

            seen_targets: set[Path] = set()
            for member, relative_path in pdf_members:
                target = (destination / relative_path).resolve()
                try:
                    target.relative_to(destination)
                except ValueError as exc:
                    raise UnsafeZipPathError(
                        f"ZIP member escapes extraction directory: {member.filename}"
                    ) from exc
                if target in seen_targets:
                    raise InvalidLabelArchiveError(
                        f"ZIP archive contains a duplicate PDF path: {member.filename}"
                    )
                seen_targets.add(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
                extracted_paths.append(target)
    except LabelSorterError:
        raise
    except (BadZipFile, LargeZipFile, RuntimeError, OSError) as exc:
        raise InvalidLabelArchiveError("Unable to read ZIP archive") from exc

    if not extracted_paths:
        raise NoPdfLabelsError("ZIP archive contains no PDF files")
    return extracted_paths


def build_combined_pdf(
    pdf_paths: list[Path] | tuple[Path, ...],
    output_path: Path,
    *,
    page_size: str = "120x75",
) -> LabelSortResult:
    """Sort label PDFs and fit their pages onto fixed-size thermal pages."""
    normalized_size = normalize_page_size(page_size)
    target_width, target_height = page_size_points(normalized_size)
    sorted_paths = sort_label_files(pdf_paths)
    writer = PdfWriter()
    page_count = 0

    for pdf_path in sorted_paths:
        try:
            with pdf_path.open("rb") as source_file:
                reader = PdfReader(source_file, strict=False)
                if reader.is_encrypted and reader.decrypt("") == 0:
                    raise InvalidLabelPdfError(
                        f"Password-protected PDF is not supported: {pdf_path.name}"
                    )
                for source_page in reader.pages:
                    _append_fitted_page(
                        writer,
                        source_page,
                        target_width=target_width,
                        target_height=target_height,
                    )
                    page_count += 1
        except LabelSorterError:
            raise
        except (PdfReadError, OSError, ValueError, TypeError, KeyError) as exc:
            raise InvalidLabelPdfError(
                f"Unable to read label PDF: {pdf_path.name}"
            ) from exc

    if page_count == 0:
        raise InvalidLabelPdfError("Label PDFs contain no pages")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with output_path.open("wb") as output_file:
            writer.write(output_file)
    except OSError as exc:
        raise InvalidLabelPdfError("Unable to write combined PDF") from exc

    tracking_numbers = tuple(extract_tracking_number(path.name) for path in sorted_paths)
    return LabelSortResult(
        pdf_count=len(sorted_paths),
        page_count=page_count,
        page_size=normalized_size,
        tracking_numbers=tracking_numbers,
    )


def sort_labels_archive(
    zip_path: Path,
    output_path: Path,
    *,
    page_size: str = "120x75",
    limits: LabelSorterLimits | None = None,
) -> LabelSortResult:
    """Extract, sort, and combine all label PDFs from a ZIP archive."""
    limits = limits or get_label_sorter_limits()
    try:
        zip_size_bytes = zip_path.stat().st_size
    except OSError as exc:
        raise InvalidLabelArchiveError("Unable to read ZIP archive") from exc
    if zip_size_bytes > limits.max_zip_bytes:
        raise LabelSorterLimitError(
            "ZIP archive is too large",
            reason="max_zip_bytes",
        )

    with tempfile.TemporaryDirectory(prefix="label-sorter-extract-") as temp_dir:
        pdf_paths = extract_label_pdfs(zip_path, Path(temp_dir), limits=limits)
        return build_combined_pdf(pdf_paths, output_path, page_size=page_size)


def _positive_env_int(name: str, default: int) -> int:
    try:
        value = int(getenv(name, str(default)).strip())
    except ValueError:
        return default
    return value if value > 0 else default


def _safe_zip_member_path(member: ZipInfo) -> Path:
    raw_name = member.filename.replace("\\", "/")
    posix_path = PurePosixPath(raw_name)
    mode = member.external_attr >> 16
    if (
        not posix_path.parts
        or posix_path.is_absolute()
        or any(part in {"..", ""} for part in posix_path.parts)
        or any(":" in part for part in posix_path.parts)
        or stat.S_ISLNK(mode)
    ):
        raise UnsafeZipPathError(f"Unsafe ZIP member path: {member.filename}")
    return Path(*posix_path.parts)


def _append_fitted_page(
    writer: PdfWriter,
    source_page: PageObject,
    *,
    target_width: float,
    target_height: float,
) -> None:
    if source_page.rotation:
        source_page.transfer_rotation_to_content()

    source_box = source_page.cropbox
    source_width = float(source_box.width)
    source_height = float(source_box.height)
    if source_width <= 0 or source_height <= 0:
        raise InvalidLabelPdfError("Label PDF contains a page with invalid dimensions")

    scale = min(target_width / source_width, target_height / source_height)
    offset_x = (target_width - source_width * scale) / 2.0
    offset_y = (target_height - source_height * scale) / 2.0
    translate_x = offset_x - float(source_box.left) * scale
    translate_y = offset_y - float(source_box.bottom) * scale

    target_page = PageObject.create_blank_page(
        width=target_width,
        height=target_height,
    )
    target_page.merge_transformed_page(
        source_page,
        (scale, 0.0, 0.0, scale, translate_x, translate_y),
        expand=False,
    )
    writer.add_page(target_page)
