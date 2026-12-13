"""PDF-to-printer-format conversion helpers.

Direct IPP printers often do not accept PDF bytes even when they support
AirPrint.  Many of those printers accept PWG Raster, which is a compressed
CUPS/PWG raster stream containing rendered page bitmaps.  AirPrint printers
are additionally required to accept Apple Raster (URF), which is also
supported here.
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import re
import struct

from PIL import Image

_PWG_SYNC = b"RaS2"
_PWG_HEADER_LEN = 1796

_CUPS_ORDER_CHUNKED = 0
_CUPS_CSPACE_SW = 18
_CUPS_CSPACE_SRGB = 19

_PAGE_SIZE_NAMES = (
    ("iso_a4_210x297mm", 595, 842),
    ("na_letter_8.5x11in", 612, 792),
    ("na_legal_8.5x14in", 612, 1008),
)


@dataclass(frozen=True)
class ConvertedDocument:
    """Document bytes plus the MIME type to advertise over IPP."""

    data: bytes
    document_format: str


def convert_pdf_to_pwg_raster(
    pdf_data: bytes,
    sides: str,
    *,
    dpi: int = 300,
    color_type: str = "srgb_8",
    sheet_back: str | None = None,
) -> bytes:
    """Render a PDF and encode it as PWG Raster.

    The generated raster stream uses the standard CUPS/PWG Raster v2 header and
    PackBits-like row compression used by IPP Everywhere/AirPrint printers.
    """
    import pypdfium2 as pdfium

    if dpi <= 0:
        raise ValueError("dpi must be positive")
    if color_type not in {"srgb_8", "sgray_8"}:
        raise ValueError(f"Unsupported PWG raster type: {color_type}")

    document = pdfium.PdfDocument(pdf_data)
    if len(document) == 0:
        raise ValueError("PDF contains no pages")

    out = BytesIO()
    out.write(_PWG_SYNC)

    scale = dpi / 72.0
    for page_index in range(len(document)):
        page = document[page_index]
        width_pt, height_pt = page.get_size()
        bitmap = page.render(scale=scale)
        image = bitmap.to_pil()
        image = _prepare_page_image(image, color_type)
        image, width_pt, height_pt = _normalise_landscape_media_for_pwg(
            image, width_pt, height_pt
        )

        out.write(
            _build_pwg_header(
                width_px=image.width,
                height_px=image.height,
                width_pt=width_pt,
                height_pt=height_pt,
                dpi=dpi,
                color_type=color_type,
                sides=sides,
                page_index=page_index,
                sheet_back=sheet_back,
            )
        )

        bpp = 3 if color_type == "srgb_8" else 1
        raw = image.tobytes()
        row_len = image.width * bpp
        for row_start in range(0, len(raw), row_len):
            out.write(_pack_pwg_row(raw[row_start: row_start + row_len], bpp))

    return out.getvalue()


def convert_pdf_to_jpeg(pdf_data: bytes, *, dpi: int = 300) -> bytes:
    """Render the first page of a single-page PDF to JPEG."""
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(pdf_data)
    if len(document) != 1:
        raise ValueError("JPEG direct printing supports only one-page PDFs")
    page = document[0]
    bitmap = page.render(scale=dpi / 72.0)
    image = bitmap.to_pil().convert("RGB")
    out = BytesIO()
    image.save(out, format="JPEG", quality=92)
    return out.getvalue()


def _prepare_page_image(image: Image.Image, color_type: str) -> Image.Image:
    if color_type == "sgray_8":
        return image.convert("L")
    return image.convert("RGB")


def _normalise_landscape_media_for_pwg(
    image: Image.Image, width_pt: float, height_pt: float
) -> tuple[Image.Image, float, float]:
    """Rotate common landscape sheets onto portrait media for PWG printers.

    Some direct IPP printers treat PWG Raster page-size names like A4 as portrait
    media and ignore landscape dimensions.  Pre-rotating the raster data keeps
    the client responsible for orientation instead of relying on printer-side
    transforms.
    """
    if width_pt <= height_pt:
        return image, width_pt, height_pt
    if _page_size_name(width_pt, height_pt) == "custom":
        return image, width_pt, height_pt
    return image.rotate(90, expand=True), height_pt, width_pt


def _build_pwg_header(
    *,
    width_px: int,
    height_px: int,
    width_pt: float,
    height_pt: float,
    dpi: int,
    color_type: str,
    sides: str,
    page_index: int,
    sheet_back: str | None,
) -> bytes:
    header = bytearray(_PWG_HEADER_LEN)
    bits_per_pixel = 24 if color_type == "srgb_8" else 8
    num_colors = 3 if color_type == "srgb_8" else 1
    color_space = _CUPS_CSPACE_SRGB if color_type == "srgb_8" else _CUPS_CSPACE_SW
    bytes_per_line = width_px * num_colors
    page_width_pt = round(width_pt)
    page_height_pt = round(height_pt)
    duplex = 1 if sides in {"two-sided-long-edge", "two-sided-short-edge"} else 0
    tumble = 1 if sides == "two-sided-short-edge" else 0

    _put_cstr(header, 0, "PwgRaster")
    _put_cstr(header, 128, "stationery")
    _put_cstr(header, 1668, "auto")
    _put_cstr(header, 1732, _page_size_name(width_pt, height_pt))

    _put_u32(header, 272, duplex)
    _put_u32(header, 276, dpi)
    _put_u32(header, 280, dpi)
    _put_u32(header, 292, page_width_pt)
    _put_u32(header, 296, page_height_pt)
    _put_u32(header, 340, 1)
    _put_u32(header, 352, page_width_pt)
    _put_u32(header, 356, page_height_pt)
    _put_u32(header, 368, tumble)
    _put_u32(header, 372, width_px)
    _put_u32(header, 376, height_px)
    _put_u32(header, 384, 8)
    _put_u32(header, 388, bits_per_pixel)
    _put_u32(header, 392, bytes_per_line)
    _put_u32(header, 396, _CUPS_ORDER_CHUNKED)
    _put_u32(header, 400, color_space)
    _put_u32(header, 420, num_colors)

    cross_feed_transform = 1
    feed_transform = 1
    if page_index % 2 == 1 and sheet_back:
        if sheet_back == "flipped":
            if tumble:
                cross_feed_transform = 0xFFFFFFFF
            else:
                feed_transform = 0xFFFFFFFF
        elif sheet_back == "manual-tumble":
            if tumble:
                cross_feed_transform = 0xFFFFFFFF
                feed_transform = 0xFFFFFFFF
        elif sheet_back == "rotated":
            if not tumble:
                cross_feed_transform = 0xFFFFFFFF
                feed_transform = 0xFFFFFFFF

    _put_u32(header, 452, cross_feed_transform)
    _put_u32(header, 456, feed_transform)
    _put_u32(header, 464, 0)
    _put_u32(header, 468, 0)
    _put_u32(header, 472, width_px)
    _put_u32(header, 476, height_px)
    _put_u32(header, 480, 0xFFFFFF)
    return bytes(header)


def _pack_pwg_row(row: bytes, bpp: int) -> bytes:
    """Pack one row using the PackBits-like PWG/CUPS row encoding."""
    if len(row) % bpp:
        raise ValueError("Row length must be a multiple of bytes per pixel")

    out = bytearray()
    # Row repeat count: this row appears once.
    out.append(0)
    values = [row[index: index + bpp] for index in range(0, len(row), bpp)]
    index = 0
    total = len(values)
    while index < total:
        value = values[index]
        repeat = 1
        while index + repeat < total and repeat < 128 and values[index + repeat] == value:
            repeat += 1
        if repeat > 1:
            out.append(repeat - 1)
            out.extend(value)
            index += repeat
            continue

        literal_start = index
        index += 1
        while index < total and (index - literal_start) < 128:
            if index + 1 < total and values[index] == values[index + 1]:
                break
            index += 1
        literal_count = index - literal_start
        if literal_count == 1:
            out.append(0)
            out.extend(values[literal_start])
        else:
            out.append(257 - literal_count)
            for literal_index in range(literal_start, index):
                out.extend(values[literal_index])
    return bytes(out)


def _put_cstr(header: bytearray, offset: int, value: str, length: int = 64) -> None:
    encoded = value.encode("ascii", errors="ignore")[: length - 1]
    header[offset: offset + len(encoded)] = encoded


def _put_u32(header: bytearray, offset: int, value: int) -> None:
    header[offset: offset + 4] = struct.pack(">I", value)


def _page_size_name(width_pt: float, height_pt: float) -> str:
    for name, expected_width, expected_height in _PAGE_SIZE_NAMES:
        if abs(width_pt - expected_width) <= 4 and abs(height_pt - expected_height) <= 4:
            return name
        if abs(width_pt - expected_height) <= 4 and abs(height_pt - expected_width) <= 4:
            return name
    return "custom"


# ---------------------------------------------------------------------------
# Apple Raster (URF / "UNIRAST") output for AirPrint printers
# ---------------------------------------------------------------------------
#
# AirPrint requires every printer to accept `image/urf`, so some printers (notably
# laser models that advertise PWG Raster but reject it in practice) only print
# reliably with URF.  The file layout is:
#
#   file header : b"UNIRAST\0" + uint32 page count (big endian)
#   per page    : 32-byte page header followed by the compressed rows
#
# Rows use the same PackBits-like scheme as PWG Raster, with one leading
# "line repeat" byte (additional copies of this row, 0-255) followed by
# pixel-unit codes: 0-127 repeat the next pixel n+1 times, 129-255 copy
# 257-n literal pixels.

_URF_MAGIC = b"UNIRAST\x00"
_URF_PAGE_HEADER_LEN = 32
_URF_CSPACE_SGRAY = 0
_URF_CSPACE_SRGB = 1
_URF_DEFAULT_DPI = 300

# Colour tokens that may appear in the IPP `urf-supported` attribute.
_URF_RGB_TOKENS = ("SRGB24",)
_URF_GRAY_TOKENS = ("W8",)


@dataclass(frozen=True)
class UrfCapabilities:
    """Rendering capabilities parsed from an IPP `urf-supported` attribute."""

    supports_srgb: bool = True
    supports_gray: bool = True
    resolutions: tuple[int, ...] = ()


def parse_urf_supported(values: list[str] | tuple[str, ...] | None) -> UrfCapabilities:
    """Parse `urf-supported` keywords such as `SRGB24`, `W8`, `RS300-600`.

    An empty or missing attribute yields permissive defaults (sRGB and gray,
    unknown resolutions) so that a printer which advertises `image/urf` without
    the companion attribute is still usable.
    """
    tokens = [str(value).strip().upper() for value in (values or []) if str(value).strip()]
    if not tokens:
        return UrfCapabilities()
    resolutions: set[int] = set()
    for token in tokens:
        if token.startswith("RS"):
            for part in token[2:].split("-"):
                if part.isdigit() and int(part) > 0:
                    resolutions.add(int(part))
    return UrfCapabilities(
        supports_srgb=any(token in tokens for token in _URF_RGB_TOKENS),
        supports_gray=any(token in tokens for token in _URF_GRAY_TOKENS),
        resolutions=tuple(sorted(resolutions)),
    )


def select_urf_dpi(requested_dpi: int, resolutions: tuple[int, ...] | list[int]) -> int:
    """Pick the rendering DPI for a URF job.

    URF printers only accept the resolutions they advertise.  Use the lowest
    advertised resolution that is at least `requested_dpi`, otherwise the highest
    advertised one.  Without any advertised resolution, fall back to the
    requested value.
    """
    supported = sorted(int(value) for value in resolutions if int(value) > 0)
    if not supported:
        return requested_dpi
    for value in supported:
        if value >= requested_dpi:
            return value
    return supported[-1]


def select_urf_color_type(
    capabilities: UrfCapabilities, *, monochrome_only: bool = False
) -> str:
    """Return `srgb_8` or `sgray_8` for a URF job.

    Gray is preferred for monochrome printers because it renders three times
    smaller at high resolution; otherwise colour is used when advertised.
    """
    if capabilities.supports_gray and (monochrome_only or not capabilities.supports_srgb):
        return "sgray_8"
    if capabilities.supports_srgb:
        return "srgb_8"
    return "sgray_8"


def convert_pdf_to_urf(
    pdf_data: bytes,
    sides: str,
    *,
    dpi: int = _URF_DEFAULT_DPI,
    color_type: str = "srgb_8",
) -> bytes:
    """Render a PDF and encode it as Apple Raster (`image/urf`)."""
    import pypdfium2 as pdfium

    if dpi <= 0:
        raise ValueError("dpi must be positive")
    if color_type not in {"srgb_8", "sgray_8"}:
        raise ValueError(f"Unsupported URF raster type: {color_type}")

    document = pdfium.PdfDocument(pdf_data)
    page_count = len(document)
    if page_count == 0:
        raise ValueError("PDF contains no pages")

    out = BytesIO()
    out.write(_URF_MAGIC)
    out.write(struct.pack(">I", page_count))

    scale = dpi / 72.0
    bpp = 3 if color_type == "srgb_8" else 1
    for page_index in range(page_count):
        page = document[page_index]
        width_pt, height_pt = page.get_size()
        bitmap = page.render(scale=scale)
        image = _prepare_page_image(bitmap.to_pil(), color_type)
        image = _fit_to_page_pixels(image, width_pt, height_pt, dpi)
        out.write(
            _build_urf_page_header(
                width_px=image.width,
                height_px=image.height,
                dpi=dpi,
                color_type=color_type,
                sides=sides,
            )
        )
        out.write(_encode_urf_rows(image.tobytes(), image.width, image.height, bpp))
    return out.getvalue()


def _fit_to_page_pixels(
    image: Image.Image, width_pt: float, height_pt: float, dpi: int
) -> Image.Image:
    """Trim or pad a rendered page to the exact pixel size of its media.

    The renderer rounds partial pixels up, which can add a stray row or column
    (for example 1651 instead of 1650 rows for Letter at 150 DPI).  URF carries
    no media name, so printers infer the paper size from pixels and DPI and an
    off-by-one page can miss the intended size.
    """
    width_px = max(1, round(width_pt * dpi / 72.0))
    height_px = max(1, round(height_pt * dpi / 72.0))
    if (image.width, image.height) == (width_px, height_px):
        return image
    fill = 255 if image.mode == "L" else (255, 255, 255)
    fitted = Image.new(image.mode, (width_px, height_px), fill)
    fitted.paste(image.crop((0, 0, width_px, height_px)), (0, 0))
    return fitted


def _build_urf_page_header(
    *,
    width_px: int,
    height_px: int,
    dpi: int,
    color_type: str,
    sides: str,
) -> bytes:
    srgb = color_type == "srgb_8"
    if sides == "two-sided-long-edge":
        duplex = 2
    elif sides == "two-sided-short-edge":
        duplex = 3
    else:
        duplex = 1
    return struct.pack(
        ">BBBBIIIIII",
        24 if srgb else 8,
        _URF_CSPACE_SRGB if srgb else _URF_CSPACE_SGRAY,
        duplex,
        0,  # print quality: printer default
        0,  # reserved
        0,  # reserved
        width_px,
        height_px,
        dpi,
        0,  # reserved
    ) + b"\x00" * 4


def _encode_urf_rows(raw: bytes, width_px: int, height_px: int, bpp: int) -> bytes:
    """Compress a page of rows, folding runs of identical rows (max 256)."""
    row_len = width_px * bpp
    out = bytearray()
    previous: bytes | None = None
    repeat = 0
    for row_start in range(0, row_len * height_px, row_len):
        row = raw[row_start: row_start + row_len]
        if previous is not None and row == previous and repeat < 255:
            repeat += 1
            continue
        if previous is not None:
            out.append(repeat)
            out.extend(_pack_urf_pixels(previous, bpp))
        previous = row
        repeat = 0
    if previous is not None:
        out.append(repeat)
        out.extend(_pack_urf_pixels(previous, bpp))
    return bytes(out)


_URF_RUN_PATTERNS = {
    1: re.compile(rb"(.)\1*", re.DOTALL),
    3: re.compile(rb"(...)\1*", re.DOTALL),
}


def _pack_urf_pixels(row: bytes, bpp: int) -> bytes:
    """PackBits-encode one row in pixel units (without the line-repeat byte)."""
    if len(row) % bpp:
        raise ValueError("Row length must be a multiple of bytes per pixel")
    out = bytearray()
    literal = bytearray()
    literal_count = 0

    def flush_literal() -> None:
        nonlocal literal_count
        if literal_count:
            # A lone pixel is a run of one (code 0); 257 - 1 would overflow.
            out.append(0 if literal_count == 1 else 257 - literal_count)
            out.extend(literal)
            literal.clear()
            literal_count = 0

    for match in _URF_RUN_PATTERNS[bpp].finditer(row):
        pixel = match.group(1)
        count = (match.end() - match.start()) // bpp
        if count == 1:
            literal.extend(pixel)
            literal_count += 1
            if literal_count == 128:
                flush_literal()
            continue
        flush_literal()
        while count > 0:
            chunk = min(count, 128)
            out.append(chunk - 1)
            out.extend(pixel)
            count -= chunk
    flush_literal()
    return bytes(out)
