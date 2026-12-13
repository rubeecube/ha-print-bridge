"""Direct IPP printing through Apple Raster (image/urf) and offline handling."""

from __future__ import annotations

import asyncio
import struct
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.core import HomeAssistant

from custom_components.print_bridge.const import (
    CONF_DIRECT_PRINTER_URL,
    CONF_RASTER_FORMAT,
)
from custom_components.print_bridge.coordinator import (
    BusyPrintJob,
    PrintJobResult,
    PrinterUnreachableError,
)

from .conftest import MOCK_OPTIONS
from .test_coordinator import _FAKE_PDF, _ipp_response, _setup_coordinator

_DIRECT = {CONF_DIRECT_PRINTER_URL: "http://printer.local:631/ipp/print"}


def _attr(tag: int, name: str, values: tuple[str, ...]) -> bytes:
    out = b""
    for index, value in enumerate(values):
        raw = value.encode()
        out += struct.pack(">BH", tag, 0 if index else len(name))
        out += b"" if index else name.encode()
        out += struct.pack(">H", len(raw)) + raw
    return out


def _attributes_response(
    formats: tuple[str, ...],
    urf: tuple[str, ...] = (),
    color_modes: tuple[str, ...] = (),
    raster_types: tuple[str, ...] = (),
) -> bytes:
    body = struct.pack(">HHI", 0x0200, 0x0000, 1) + b"\x04"
    body += _attr(0x49, "document-format-supported", formats)
    if urf:
        body += _attr(0x44, "urf-supported", urf)
    if color_modes:
        body += _attr(0x44, "print-color-mode-supported", color_modes)
    if raster_types:
        body += _attr(0x44, "pwg-raster-document-type-supported", raster_types)
    return body + b"\x03"


def _response(payload: bytes) -> MagicMock:
    resp = MagicMock()
    resp.status = 200
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    resp.read = AsyncMock(return_value=payload)
    return resp


def _session(*responses) -> MagicMock:
    session = MagicMock()
    session.post.side_effect = list(responses)
    return session


def _patch_session(session: MagicMock):
    return patch(
        "custom_components.print_bridge.coordinator.async_get_clientsession",
        return_value=session,
    )


async def _coordinator(hass: HomeAssistant, **options):
    return await _setup_coordinator(
        hass, data=_DIRECT, options={**MOCK_OPTIONS, **options}
    )


def _connector_error() -> aiohttp.ClientConnectorError:
    return aiohttp.ClientConnectorError(MagicMock(), OSError("host is down"))


# ── format selection ──────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "formats, option, expected",
    [
        (("application/pdf", "image/urf"), None, "application/pdf"),
        (("image/urf", "image/pwg-raster"), None, "image/urf"),
        (("image/urf", "image/pwg-raster"), "auto", "image/urf"),
        (("image/urf", "image/pwg-raster"), "urf", "image/urf"),
        (("image/urf", "image/pwg-raster"), "pwg", "image/pwg-raster"),
        (("image/urf",), "pwg", "image/urf"),
        (("image/pwg-raster", "image/jpeg"), None, "image/pwg-raster"),
        (("image/pwg-raster",), "urf", "image/pwg-raster"),
        (("image/urf", "image/jpeg"), None, "image/urf"),
        (("image/jpeg",), None, "image/jpeg"),
        (("image/png",), None, "application/pdf"),
        (("image/urf", "image/pwg-raster"), "bogus", "image/urf"),
    ],
)
async def test_document_format_selection(
    hass: HomeAssistant, formats, option, expected
) -> None:
    options = {} if option is None else {CONF_RASTER_FORMAT: option}
    _, coordinator = await _coordinator(hass, **options)
    assert coordinator._select_document_format(list(formats))[0] == expected


async def test_cups_mode_always_sends_pdf(hass: HomeAssistant) -> None:
    _, coordinator = await _setup_coordinator(hass)
    assert coordinator._select_document_format(["image/urf"]) == (
        "application/pdf",
        False,
    )


# ── capability probe ──────────────────────────────────────────────────────────

async def test_capabilities_record_urf_attributes(hass: HomeAssistant) -> None:
    _, coordinator = await _coordinator(hass)
    payload = _attributes_response(
        ("application/octet-stream", "image/urf", "image/pwg-raster"),
        urf=("CP1", "RS600", "SRGB24", "W8"),
        color_modes=("monochrome",),
    )
    with _patch_session(_session(_response(payload))):
        capabilities = await coordinator.async_check_printer_capabilities()

    assert capabilities.urf_supported == ["CP1", "RS600", "SRGB24", "W8"]
    assert capabilities.print_color_modes == ["monochrome"]
    assert capabilities.urf_format_supported is True
    assert capabilities.selected_document_format == "image/urf"
    assert capabilities.conversion_required is True
    assert capabilities.unreachable is False
    assert capabilities.as_dict()["urf_supported"] == ["CP1", "RS600", "SRGB24", "W8"]


# ── conversion and submission ─────────────────────────────────────────────────

async def test_direct_printer_receives_urf_snapped_to_supported_dpi(
    hass: HomeAssistant,
) -> None:
    _, coordinator = await _coordinator(hass)
    caps = _response(
        _attributes_response(
            ("application/octet-stream", "image/urf", "image/pwg-raster"),
            urf=("RS600", "SRGB24", "W8"),
            color_modes=("monochrome",),
        )
    )
    printed = _response(_ipp_response())
    session = _session(caps, printed)

    with (
        _patch_session(session),
        patch(
            "custom_components.print_bridge.coordinator.convert_pdf_to_urf",
            return_value=b"URF",
        ) as convert,
    ):
        result = await coordinator.async_send_print_job(
            "doc.pdf", _FAKE_PDF, "two-sided-long-edge", False
        )

    assert result.success is True
    assert result.document_format == "image/urf"
    assert result.raster_dpi == 600
    convert.assert_called_once()
    assert convert.call_args.args[1] == "two-sided-long-edge"
    assert convert.call_args.kwargs == {"dpi": 600, "color_type": "sgray_8"}
    body = session.post.call_args_list[1].kwargs["data"]
    assert b"image/urf" in body and b"image/pwg-raster" not in body
    assert body.endswith(b"URF")


async def test_urf_uses_colour_and_requested_dpi_when_printer_allows(
    hass: HomeAssistant,
) -> None:
    _, coordinator = await _coordinator(hass)
    caps = _response(
        _attributes_response(
            ("image/urf",),
            urf=("RS150-300", "SRGB24", "W8"),
            color_modes=("auto", "color", "monochrome"),
        )
    )
    session = _session(caps, _response(_ipp_response()))
    with (
        _patch_session(session),
        patch(
            "custom_components.print_bridge.coordinator.convert_pdf_to_urf",
            return_value=b"URF",
        ) as convert,
    ):
        result = await coordinator.async_send_print_job(
            "doc.pdf", _FAKE_PDF, "one-sided", False
        )
    assert result.raster_dpi == 150
    assert convert.call_args.kwargs == {"dpi": 150, "color_type": "srgb_8"}


async def test_per_job_dpi_is_snapped_for_urf(hass: HomeAssistant) -> None:
    _, coordinator = await _coordinator(hass)
    caps = _response(
        _attributes_response(("image/urf",), urf=("RS300-600", "SRGB24", "W8"))
    )
    session = _session(caps, _response(_ipp_response()))
    with (
        _patch_session(session),
        patch(
            "custom_components.print_bridge.coordinator.convert_pdf_to_urf",
            return_value=b"URF",
        ) as convert,
    ):
        result = await coordinator.async_send_print_job(
            "doc.pdf", _FAKE_PDF, "one-sided", False, raster_dpi=450
        )
    assert convert.call_args.kwargs["dpi"] == 600
    assert result.raster_dpi == 600


async def test_pwg_can_be_pinned_when_both_formats_are_offered(
    hass: HomeAssistant,
) -> None:
    _, coordinator = await _coordinator(hass, **{CONF_RASTER_FORMAT: "pwg"})
    caps = _response(
        _attributes_response(
            ("image/urf", "image/pwg-raster"),
            urf=("RS300", "SRGB24"),
            raster_types=("srgb_8",),
        )
    )
    session = _session(caps, _response(_ipp_response()))
    with (
        _patch_session(session),
        patch(
            "custom_components.print_bridge.coordinator.convert_pdf_to_pwg_raster",
            return_value=b"PWG",
        ) as convert,
    ):
        result = await coordinator.async_send_print_job(
            "doc.pdf", _FAKE_PDF, "one-sided", False
        )
    assert result.document_format == "image/pwg-raster"
    convert.assert_called_once()


# ── offline and sleeping printers ─────────────────────────────────────────────

async def test_unreachable_probe_queues_job_and_is_not_cached(
    hass: HomeAssistant,
) -> None:
    _, coordinator = await _coordinator(hass)
    session = _session(
        aiohttp.ClientConnectionError("connection reset"),
        _response(_attributes_response(("image/urf",), urf=("RS300",))),
    )
    with (
        _patch_session(session),
        patch.object(coordinator, "_start_printer_busy_queue") as start,
    ):
        result = await coordinator.async_send_print_job(
            "doc.pdf", _FAKE_PDF, "one-sided", False
        )
        assert result.success is True
        assert result.status_code == "queued-busy"
        assert "unreachable" in result.status
        assert result.error is None
        assert [job.filename for job in coordinator._printer_busy_jobs] == ["doc.pdf"]
        start.assert_called_once()
        # The failed probe must not stick around for the cache lifetime.
        assert coordinator._printer_capabilities.unreachable is True
        capabilities = await coordinator.async_check_printer_capabilities(force=False)
    assert capabilities.unreachable is False
    assert capabilities.selected_document_format == "image/urf"


async def test_probe_timeout_is_reported_with_a_readable_message(
    hass: HomeAssistant,
) -> None:
    _, coordinator = await _coordinator(hass)
    session = _session(asyncio.TimeoutError())
    with _patch_session(session):
        capabilities = await coordinator.async_check_printer_capabilities()
    assert capabilities.unreachable is True
    assert capabilities.error == "TimeoutError"


async def test_non_network_probe_errors_keep_the_pdf_fallback(
    hass: HomeAssistant,
) -> None:
    _, coordinator = await _coordinator(hass)
    forbidden = MagicMock()
    forbidden.status = 403
    forbidden.__aenter__ = AsyncMock(return_value=forbidden)
    forbidden.__aexit__ = AsyncMock(return_value=False)
    forbidden.read = AsyncMock(return_value=b"")
    with _patch_session(_session(forbidden)):
        capabilities = await coordinator.async_check_printer_capabilities()
    assert capabilities.unreachable is False
    assert capabilities.selected_document_format == "application/pdf"


async def test_connection_refused_on_submit_queues_job(hass: HomeAssistant) -> None:
    _, coordinator = await _coordinator(hass)
    caps = _response(_attributes_response(("image/urf",), urf=("RS300",)))
    session = _session(caps, _connector_error())
    with (
        _patch_session(session),
        patch(
            "custom_components.print_bridge.coordinator.convert_pdf_to_urf",
            return_value=b"URF",
        ),
        patch.object(coordinator, "_start_printer_busy_queue"),
    ):
        result = await coordinator.async_send_print_job(
            "doc.pdf", _FAKE_PDF, "one-sided", False, copies=2
        )
    assert result.success is True
    assert result.status_code == "queued-busy"
    queued = coordinator._printer_busy_jobs[0]
    assert queued.pdf_data == _FAKE_PDF and queued.copies == 2


async def test_retry_attempt_reports_unreachable_instead_of_requeueing_itself(
    hass: HomeAssistant,
) -> None:
    _, coordinator = await _coordinator(hass)
    session = _session(aiohttp.ClientConnectionError("down"))
    with _patch_session(session):
        result = await coordinator.async_send_print_job(
            "doc.pdf", _FAKE_PDF, "one-sided", False, _queue_on_busy=False
        )
    assert result.success is False
    assert result.status_code == "printer-unreachable"
    assert "unreachable" in result.error
    assert coordinator._printer_busy_jobs == []


async def test_busy_queue_keeps_job_until_printer_wakes_up(
    hass: HomeAssistant,
) -> None:
    _, coordinator = await _coordinator(hass)
    coordinator._printer_busy_jobs.append(
        BusyPrintJob(
            filename="doc.pdf",
            pdf_data=_FAKE_PDF,
            duplex_mode="one-sided",
            booklet=False,
        )
    )
    asleep = PrintJobResult(
        filename="doc.pdf",
        success=False,
        error="unreachable",
        status_code="printer-unreachable",
    )
    awake = PrintJobResult(filename="doc.pdf", success=True, status_code="IPP 0x0000")
    send = AsyncMock(side_effect=[asleep, awake])
    with (
        patch.object(coordinator, "async_send_print_job", send),
        patch.object(
            coordinator, "_async_wait_until_printer_ready_for_retry", AsyncMock()
        ),
        patch.object(coordinator, "async_request_refresh", AsyncMock()),
        patch.object(coordinator, "_async_notify_job", AsyncMock()) as notify,
        patch("custom_components.print_bridge.coordinator.asyncio.sleep", AsyncMock()),
    ):
        await coordinator._async_printer_busy_queue_loop()

    assert send.await_count == 2
    assert coordinator._printer_busy_jobs == []
    notify.assert_awaited_once()


async def test_prepare_raises_for_unreachable_printer(hass: HomeAssistant) -> None:
    _, coordinator = await _coordinator(hass)
    with _patch_session(_session(aiohttp.ClientConnectionError("down"))):
        with pytest.raises(PrinterUnreachableError, match="asleep or offline"):
            await coordinator._async_prepare_document_for_printing(
                _FAKE_PDF, "one-sided"
            )
