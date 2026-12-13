"""Tests for PDF-to-Apple-Raster (image/urf) conversion helpers."""

import io
import random
import struct

import pytest
from pypdf import PdfWriter

from raster_converter import (
    UrfCapabilities,
    _encode_urf_rows,
    convert_pdf_to_urf,
    parse_urf_supported,
    select_urf_color_type,
    select_urf_dpi,
)


# ── reference decoder ─────────────────────────────────────────────────────────

def _decode_rows(data: bytes, offset: int, width: int, height: int, bpp: int):
    """Decode one URF page body. Returns (rows, new_offset)."""
    rows = []
    while len(rows) < height:
        repeat = data[offset]
        offset += 1
        row = bytearray()
        while len(row) < width * bpp:
            code = data[offset]
            offset += 1
            if code < 128:
                row += data[offset: offset + bpp] * (code + 1)
                offset += bpp
            elif code == 128:
                row += b"\xff" * (width * bpp - len(row))
            else:
                count = 257 - code
                row += data[offset: offset + count * bpp]
                offset += count * bpp
        assert len(row) == width * bpp, "row overran its width"
        rows.extend([bytes(row)] * (repeat + 1))
    assert len(rows) == height, "line repeat overran the page"
    return rows, offset


def _parse_urf(data: bytes):
    assert data[:8] == b"UNIRAST\x00"
    (pages,) = struct.unpack(">I", data[8:12])
    offset = 12
    result = []
    for _ in range(pages):
        bpp_bits, cspace, duplex, quality = data[offset: offset + 4]
        width, height, dpi = struct.unpack(">III", data[offset + 12: offset + 24])
        assert data[offset + 4: offset + 12] == b"\x00" * 8
        assert data[offset + 24: offset + 32] == b"\x00" * 8
        offset += 32
        bpp = bpp_bits // 8
        rows, offset = _decode_rows(data, offset, width, height, bpp)
        result.append(
            {
                "bits": bpp_bits,
                "cspace": cspace,
                "duplex": duplex,
                "quality": quality,
                "width": width,
                "height": height,
                "dpi": dpi,
                "rows": rows,
            }
        )
    assert offset == len(data), "trailing bytes after last page"
    return result


def _letter_pdf(pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _drawn_pdf() -> bytes:
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=(612, 792))
    pdf.setFillColorRGB(1, 0, 0)
    pdf.rect(72, 72, 144, 144, fill=1, stroke=0)
    pdf.showPage()
    pdf.setFillColorRGB(0, 0, 0)
    pdf.rect(0, 0, 612, 396, fill=1, stroke=0)
    pdf.showPage()
    pdf.save()
    return buf.getvalue()


# ── encoder round trips ───────────────────────────────────────────────────────

@pytest.mark.parametrize("bpp", [1, 3])
def test_row_encoder_round_trips_mixed_content(bpp):
    rng = random.Random(7)
    width = 700
    rows = []
    # solid runs longer than one code (128), noisy literals longer than one
    # code, short runs, and a run that ends exactly at the row boundary
    solid = bytes([200]) * bpp
    row = solid * 300 + bytes(rng.randrange(256) for _ in range(300 * bpp))
    row += (bytes([1]) * bpp) * 2 + bytes([9]) * bpp * 98
    assert len(row) == width * bpp
    rows.append(row)
    rows.append(solid * width)
    rows.append(bytes(rng.randrange(256) for _ in range(width * bpp)))
    encoded = _encode_urf_rows(b"".join(rows), width, len(rows), bpp)
    decoded, offset = _decode_rows(encoded, 0, width, len(rows), bpp)
    assert decoded == rows
    assert offset == len(encoded)


@pytest.mark.parametrize("bpp", [1, 3])
def test_lone_pixels_between_runs_round_trip(bpp):
    a, b, c = (bytes([v]) * bpp for v in (10, 20, 30))
    # single pixel between runs, a lone pixel at each end, and a pair
    row = b + a * 5 + c + a * 5 + b + c + b
    encoded = _encode_urf_rows(row, len(row) // bpp, 1, bpp)
    decoded, offset = _decode_rows(encoded, 0, len(row) // bpp, 1, bpp)
    assert decoded == [row]
    assert offset == len(encoded)


def test_identical_rows_fold_into_line_repeats_of_at_most_256():
    width, height = 16, 600
    raw = b"\xff" * (width * height)
    encoded = _encode_urf_rows(raw, width, height, 1)
    # 600 rows = 256 + 256 + 88 -> three rows, each one line-repeat byte plus
    # one pixel run (two bytes)
    assert len(encoded) == 3 * 3
    assert encoded[0] == 255 and encoded[3] == 255 and encoded[6] == 87
    decoded, _ = _decode_rows(encoded, 0, width, height, 1)
    assert decoded == [b"\xff" * width] * height


def test_empty_page_encodes_to_nothing():
    assert _encode_urf_rows(b"", 4, 0, 1) == b""


# ── whole-document conversion ─────────────────────────────────────────────────

def test_file_and_page_headers_for_blank_letter_pages():
    data = convert_pdf_to_urf(_letter_pdf(2), "one-sided", dpi=72, color_type="sgray_8")
    pages = _parse_urf(data)
    assert len(pages) == 2
    for page in pages:
        assert (page["bits"], page["cspace"]) == (8, 0)
        assert (page["width"], page["height"], page["dpi"]) == (612, 792, 72)
        assert page["duplex"] == 1
        assert page["quality"] == 0
        assert set(page["rows"]) == {b"\xff" * 612}


@pytest.mark.parametrize(
    "sides, expected",
    [
        ("one-sided", 1),
        ("two-sided-long-edge", 2),
        ("two-sided-short-edge", 3),
    ],
)
def test_duplex_byte_follows_sides(sides, expected):
    data = convert_pdf_to_urf(_letter_pdf(), sides, dpi=36, color_type="srgb_8")
    assert _parse_urf(data)[0]["duplex"] == expected


def test_rgb_pages_render_colour_and_use_srgb_colour_space():
    data = convert_pdf_to_urf(_drawn_pdf(), "one-sided", dpi=72, color_type="srgb_8")
    first, second = _parse_urf(data)
    assert (first["bits"], first["cspace"]) == (24, 1)
    # red square at pdf (72..216, 72..216); in raster y is flipped (792-216..792-72)
    assert first["rows"][792 - 144][100 * 3: 100 * 3 + 3] == b"\xff\x00\x00"
    assert first["rows"][10][10 * 3: 10 * 3 + 3] == b"\xff\xff\xff"
    # bottom half of page two is black, top half is white
    assert second["rows"][700][5 * 3: 5 * 3 + 3] == b"\x00\x00\x00"
    assert second["rows"][10][5 * 3: 5 * 3 + 3] == b"\xff\xff\xff"


def test_dpi_scales_page_dimensions():
    data = convert_pdf_to_urf(_letter_pdf(), "one-sided", dpi=150, color_type="sgray_8")
    page = _parse_urf(data)[0]
    assert (page["width"], page["height"], page["dpi"]) == (1275, 1650, 150)


def test_landscape_pages_keep_their_orientation():
    writer = PdfWriter()
    writer.add_blank_page(width=792, height=612)
    buf = io.BytesIO()
    writer.write(buf)
    page = _parse_urf(convert_pdf_to_urf(buf.getvalue(), "one-sided", dpi=72))[0]
    assert (page["width"], page["height"]) == (792, 612)


def test_invalid_arguments_are_rejected():
    pdf = _letter_pdf()
    with pytest.raises(ValueError, match="dpi"):
        convert_pdf_to_urf(pdf, "one-sided", dpi=0)
    with pytest.raises(ValueError, match="Unsupported URF"):
        convert_pdf_to_urf(pdf, "one-sided", color_type="cmyk")


# ── capability parsing ────────────────────────────────────────────────────────

def test_parse_urf_supported_reads_colour_and_resolutions():
    caps = parse_urf_supported(
        ["CP1", "PQ3-4-5", "RS300-600", "SRGB24", "W8", "DM1", "V1.4"]
    )
    assert caps == UrfCapabilities(
        supports_srgb=True, supports_gray=True, resolutions=(300, 600)
    )


def test_parse_urf_supported_single_resolution_and_gray_only():
    caps = parse_urf_supported(["rs600", "w8"])
    assert caps.supports_gray and not caps.supports_srgb
    assert caps.resolutions == (600,)


@pytest.mark.parametrize("values", [None, [], ["", "  "]])
def test_parse_urf_supported_missing_attribute_is_permissive(values):
    assert parse_urf_supported(values) == UrfCapabilities()


@pytest.mark.parametrize(
    "requested, supported, expected",
    [
        (150, (300, 600), 300),
        (300, (300, 600), 300),
        (450, (300, 600), 600),
        (1200, (300, 600), 600),
        (150, (600,), 600),
        (150, (), 150),
    ],
)
def test_select_urf_dpi(requested, supported, expected):
    assert select_urf_dpi(requested, supported) == expected


def test_select_urf_color_type():
    both = UrfCapabilities(supports_srgb=True, supports_gray=True)
    gray_only = UrfCapabilities(supports_srgb=False, supports_gray=True)
    rgb_only = UrfCapabilities(supports_srgb=True, supports_gray=False)
    assert select_urf_color_type(both) == "srgb_8"
    assert select_urf_color_type(both, monochrome_only=True) == "sgray_8"
    assert select_urf_color_type(gray_only) == "sgray_8"
    assert select_urf_color_type(rgb_only, monochrome_only=True) == "srgb_8"
