from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Literal, Mapping

from PIL import Image, ImageDraw, ImageFont

from src.core.config import NegotiatorSettings, settings


LabelSize = Literal["58x40", "100x150", "58mmx40mm", "100mmx150mm"]

LABEL_DIMENSIONS_MM: dict[str, tuple[float, float]] = {
    "58x40": (58.0, 40.0),
    "58mmx40mm": (58.0, 40.0),
    "100x150": (100.0, 150.0),
    "100mmx150mm": (100.0, 150.0),
}

CODE128_PATTERNS = (
    "212222", "222122", "222221", "121223", "121322", "131222", "122213", "122312", "132212",
    "221213", "221312", "231212", "112232", "122132", "122231", "113222", "123122", "123221",
    "223211", "221132", "221231", "213212", "223112", "312131", "311222", "321122", "321221",
    "312212", "322112", "322211", "212123", "212321", "232121", "111323", "131123", "131321",
    "112313", "132113", "132311", "211313", "231113", "231311", "112133", "112331", "132131",
    "113123", "113321", "133121", "313121", "211331", "231131", "213113", "213311", "213131",
    "311123", "311321", "331121", "312113", "312311", "332111", "314111", "221411", "431111",
    "111224", "111422", "121124", "121421", "141122", "141221", "112214", "112412", "122114",
    "122411", "142112", "142211", "241211", "221114", "413111", "241112", "134111", "111242",
    "121142", "121241", "114212", "124112", "124211", "411212", "421112", "421211", "212141",
    "214121", "412121", "111143", "111341", "131141", "114113", "114311", "411113", "411311",
    "113141", "114131", "311141", "411131", "211412", "211214", "211232", "2331112",
)


@dataclass(frozen=True, slots=True)
class LabelMetadata:
    order_id: str
    tracking_number: str
    customer_name: str | None = None
    customer_phone: str | None = None
    destination: str | None = None
    sku: str | None = None
    quantity: int | None = None
    cargo_manifest_id: str | None = None
    warehouse_tracking_number: str | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ThermalLabelGenerator:
    def __init__(self, config: NegotiatorSettings = settings) -> None:
        self._settings = config

    def generate_label_pdf(
        self,
        metadata: LabelMetadata | Mapping[str, Any],
        *,
        size: LabelSize = "58x40",
    ) -> bytes:
        label = _coerce_metadata(metadata)
        normalized_size = _normalize_size(size)
        width_mm, height_mm = LABEL_DIMENSIONS_MM[normalized_size]
        dpi = self._settings.thermal_label_dpi
        width_px = _mm_to_px(width_mm, dpi)
        height_px = _mm_to_px(height_mm, dpi)

        image = Image.new("RGB", (width_px, height_px), "white")
        draw = ImageDraw.Draw(image)
        if normalized_size.startswith("58"):
            self._draw_small_label(draw, image, label)
        else:
            self._draw_large_label(draw, image, label)

        output = BytesIO()
        image.save(output, format="PDF", resolution=float(dpi))
        return output.getvalue()

    def _draw_small_label(
        self,
        draw: ImageDraw.ImageDraw,
        image: Image.Image,
        label: LabelMetadata,
    ) -> None:
        size_px = image.size
        width, height = size_px
        margin = max(8, width // 38)
        font_title = _load_font(max(16, width // 24), bold=True)
        font_body = _load_font(max(12, width // 34))
        font_mono = _load_font(max(11, width // 38), mono=True)

        y = margin
        _draw_text_fit(draw, f"ORDER {label.order_id}", (margin, y), width - margin * 2, font_title)
        y += _line_height(draw, font_title) + 3
        _draw_text_fit(draw, _join_present([label.customer_name, label.destination], " / "), (margin, y), width - margin * 2, font_body)
        y += _line_height(draw, font_body) + 2
        _draw_text_fit(draw, _join_present([label.sku, _quantity_text(label.quantity)], "  "), (margin, y), width - margin * 2, font_body)

        barcode_value = _barcode_value(label)
        barcode_height = max(72, height // 4)
        barcode = _render_code128(barcode_value, width - margin * 2, barcode_height)
        barcode_y = height - margin - barcode_height - _line_height(draw, font_mono) - 2
        image.paste(barcode.convert("RGB"), (margin, barcode_y))
        _draw_text_fit(draw, barcode_value, (margin, barcode_y + barcode_height + 2), width - margin * 2, font_mono, align="center")
        draw.rectangle((0, 0, width - 1, height - 1), outline="black", width=2)

    def _draw_large_label(
        self,
        draw: ImageDraw.ImageDraw,
        image: Image.Image,
        label: LabelMetadata,
    ) -> None:
        size_px = image.size
        width, height = size_px
        margin = max(22, width // 32)
        font_header = _load_font(max(32, width // 18), bold=True)
        font_title = _load_font(max(24, width // 28), bold=True)
        font_body = _load_font(max(20, width // 38))
        font_mono = _load_font(max(18, width // 46), mono=True)

        y = margin
        _draw_text_fit(draw, "CARGO LABEL", (margin, y), width - margin * 2, font_header)
        y += _line_height(draw, font_header) + 14
        draw.line((margin, y, width - margin, y), fill="black", width=3)
        y += 16

        rows = [
            ("Order", label.order_id),
            ("Customer", label.customer_name),
            ("Phone", label.customer_phone),
            ("Destination", label.destination),
            ("SKU", label.sku),
            ("Qty", str(label.quantity) if label.quantity is not None else None),
            ("Manifest", label.cargo_manifest_id),
            ("CN Track", label.warehouse_tracking_number),
        ]
        for key, value in rows:
            if not value:
                continue
            _draw_text_fit(draw, key.upper(), (margin, y), width // 4, font_mono)
            _draw_text_fit(draw, value, (margin + width // 4, y), width - margin * 2 - width // 4, font_body)
            y += _line_height(draw, font_body) + 9

        if label.note:
            y += 8
            _draw_text_fit(draw, label.note, (margin, y), width - margin * 2, font_body)

        barcode_value = _barcode_value(label)
        barcode_height = max(180, height // 6)
        barcode = _render_code128(barcode_value, width - margin * 2, barcode_height)
        barcode_y = height - margin - barcode_height - _line_height(draw, font_title) - 16
        image.paste(barcode.convert("RGB"), (margin, barcode_y))
        _draw_text_fit(draw, barcode_value, (margin, barcode_y + barcode_height + 10), width - margin * 2, font_title, align="center")
        draw.rectangle((0, 0, width - 1, height - 1), outline="black", width=3)


def generate_thermal_label_pdf(
    metadata: LabelMetadata | Mapping[str, Any],
    *,
    size: LabelSize = "58x40",
) -> bytes:
    return ThermalLabelGenerator().generate_label_pdf(metadata, size=size)


def _render_code128(value: str, width_px: int, height_px: int) -> Image.Image:
    sanitized = _sanitize_code128_value(value)
    codes = [104, *(ord(char) - 32 for char in sanitized)]
    checksum = codes[0] + sum(code * index for index, code in enumerate(codes[1:], start=1))
    codes.extend([checksum % 103, 106])

    patterns = [CODE128_PATTERNS[code] for code in codes]
    module_count = sum(sum(int(width) for width in pattern) for pattern in patterns)
    quiet_modules = 10
    module_px = max(1, math.floor(width_px / (module_count + quiet_modules * 2)))
    barcode_width = module_px * (module_count + quiet_modules * 2)
    image = Image.new("1", (barcode_width, height_px), 1)
    draw = ImageDraw.Draw(image)

    x = quiet_modules * module_px
    for pattern in patterns:
        is_bar = True
        for width in pattern:
            segment_width = int(width) * module_px
            if is_bar:
                draw.rectangle((x, 0, x + segment_width - 1, height_px), fill=0)
            x += segment_width
            is_bar = not is_bar

    if barcode_width == width_px:
        return image
    resized = Image.new("1", (width_px, height_px), 1)
    offset = max(0, (width_px - barcode_width) // 2)
    resized.paste(image, (offset, 0))
    return resized


def _sanitize_code128_value(value: str) -> str:
    cleaned = re.sub(r"\s+", "-", (value or "").strip())
    cleaned = "".join(char if 32 <= ord(char) <= 126 else "?" for char in cleaned)
    return cleaned[:80] or "NO-TRACKING"


def _coerce_metadata(metadata: LabelMetadata | Mapping[str, Any]) -> LabelMetadata:
    if isinstance(metadata, LabelMetadata):
        return metadata
    order_id = str(metadata.get("order_id") or metadata.get("id") or "UNKNOWN")
    tracking = str(
        metadata.get("tracking_number")
        or metadata.get("courier_tracking_number")
        or metadata.get("warehouse_tracking_number")
        or order_id
    )
    quantity = metadata.get("quantity")
    try:
        parsed_quantity = int(quantity) if quantity is not None else None
    except (TypeError, ValueError):
        parsed_quantity = None

    return LabelMetadata(
        order_id=order_id,
        tracking_number=tracking,
        customer_name=_optional_string(metadata.get("customer_name") or metadata.get("customer")),
        customer_phone=_optional_string(metadata.get("customer_phone") or metadata.get("phone")),
        destination=_optional_string(metadata.get("destination") or metadata.get("address")),
        sku=_optional_string(metadata.get("sku")),
        quantity=parsed_quantity,
        cargo_manifest_id=_optional_string(metadata.get("cargo_manifest_id") or metadata.get("manifest_id")),
        warehouse_tracking_number=_optional_string(metadata.get("warehouse_tracking_number") or metadata.get("china_tracking_number")),
        note=_optional_string(metadata.get("note")),
    )


def _barcode_value(label: LabelMetadata) -> str:
    return label.tracking_number or label.cargo_manifest_id or label.order_id


def _normalize_size(size: str) -> str:
    normalized = re.sub(r"\s+", "", size.lower()).replace("mm", "mm").replace("*", "x")
    if normalized in LABEL_DIMENSIONS_MM:
        return normalized
    if normalized in {"58x40mm", "58mmx40"}:
        return "58x40"
    if normalized in {"100x150mm", "100mmx150"}:
        return "100x150"
    raise ValueError(f"Unsupported thermal label size: {size}")


def _mm_to_px(value_mm: float, dpi: int) -> int:
    return max(1, int(round(value_mm / 25.4 * dpi)))


def _load_font(size: int, *, bold: bool = False, mono: bool = False) -> ImageFont.ImageFont:
    candidates = []
    if mono:
        candidates.extend(
            [
                "C:/Windows/Fonts/consola.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
            ]
        )
    elif bold:
        candidates.extend(
            [
                "C:/Windows/Fonts/arialbd.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            ]
        )
    candidates.extend(
        [
            "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for candidate in candidates:
        path = Path(candidate)
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _draw_text_fit(
    draw: ImageDraw.ImageDraw,
    text: str | None,
    xy: tuple[int, int],
    max_width: int,
    font: ImageFont.ImageFont,
    *,
    align: Literal["left", "center"] = "left",
) -> None:
    value = _truncate_to_width(draw, text or "", max_width, font)
    bbox = draw.textbbox((0, 0), value, font=font)
    text_width = bbox[2] - bbox[0]
    x, y = xy
    if align == "center":
        x += max(0, (max_width - text_width) // 2)
    draw.text((x, y), value, fill="black", font=font)


def _truncate_to_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    font: ImageFont.ImageFont,
) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return ""
    if draw.textbbox((0, 0), cleaned, font=font)[2] <= max_width:
        return cleaned
    suffix = "..."
    result = cleaned
    while result:
        candidate = result.rstrip() + suffix
        if draw.textbbox((0, 0), candidate, font=font)[2] <= max_width:
            return candidate
        result = result[:-1]
    return suffix


def _line_height(draw: ImageDraw.ImageDraw, font: ImageFont.ImageFont) -> int:
    bbox = draw.textbbox((0, 0), "Ag", font=font)
    return bbox[3] - bbox[1]


def _join_present(values: list[str | None], separator: str) -> str:
    return separator.join(value for value in values if value)


def _quantity_text(quantity: int | None) -> str | None:
    return f"QTY {quantity}" if quantity is not None else None


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = re.sub(r"\s+", " ", str(value)).strip()
    return cleaned or None
