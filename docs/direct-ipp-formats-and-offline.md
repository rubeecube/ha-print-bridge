# Direct IPP printing: document formats and offline printers

Print Bridge talks to a printer in one of two ways: through CUPS, or straight to
the printer over IPP (*Direct IPP*, see the main [README](../README.md)). This
guide covers what Direct IPP mode sends to the printer and how it behaves when
the printer is asleep or offline.

## Which document format is sent

When Direct IPP mode submits a job it first asks the printer which formats it
accepts (IPP `Get-Printer-Attributes`, attribute `document-format-supported`) and picks the first
match from this list:

| Order | Format | When |
|---|---|---|
| 1 | `application/pdf` | The printer accepts PDF. Nothing is converted. |
| 2 | `image/urf` (Apple Raster) | The printer advertises URF. Every AirPrint printer must accept it. |
| 3 | `image/pwg-raster` (PWG Raster) | The printer advertises PWG Raster (IPP Everywhere). |
| 4 | `image/jpeg` | Single-page PDFs only. |

Some printers advertise PWG Raster or PDF but reject jobs in those formats. For
those, the AirPrint format (URF) is the one that works, which is why it is
preferred over PWG Raster. The **Raster format** option can change the order:

| Raster format | Behaviour |
|---|---|
| `auto` (default) | URF first, then PWG Raster, then JPEG. |
| `urf` | Same order as `auto`. Use it to document that the printer needs URF. |
| `pwg` | PWG Raster first, then URF, then JPEG. |

The option only applies when the printer does not accept PDF, and it never
sends a format the printer does not advertise.

## How Apple Raster (URF) jobs are built

1. Each PDF page is rendered with pypdfium2 at the chosen resolution.
2. The page is trimmed or padded to the exact pixel size of its media
   (for example 2550 x 3300 for US Letter at 300 DPI). URF has no media-name
   field, so the printer infers the paper size from pixels and DPI.
3. Pages are written as a `UNIRAST` stream: a file header with the page count and,
   for each page, a 32-byte header (bits per pixel, colour space, duplex mode,
   width, height, DPI) followed by PackBits-style compressed rows. Runs of
   identical rows are folded into line repeats, so mostly white pages stay small.

### Resolution

URF printers only accept the resolutions they advertise in the `urf-supported`
attribute (for example `RS300-600`). Print Bridge uses the lowest advertised
resolution that is at least the configured **Raster DPI** (default 150), or the
highest advertised resolution if none is high enough. A printer that only
supports 600 DPI therefore always receives 600 DPI jobs. When the printer does
not advertise `urf-supported` at all, the configured DPI is used as is.

### Colour

Print Bridge sends sRGB (`SRGB24`) pages, or 8-bit gray (`W8`) pages when the printer
is monochrome-only (its `print-color-mode-supported` lists neither `color` nor
`auto`) or does not advertise sRGB. Gray pages are a third of the size, which
matters at 600 DPI.

### Duplex

The IPP `sides` attribute is sent as usual and the page header carries the same
duplex mode (one-sided, two-sided long edge, two-sided short edge). Back-side
orientation transforms are not applied; URF jobs assume the normal back-side
orientation that AirPrint printers use by default. Booklet jobs are imposed
first, so they print correctly in this mode.

## When the printer is asleep or offline

Many printers drop off the network when they sleep. Print Bridge treats a
connection failure as a temporary condition rather than a failed job:

- If the capability query cannot connect (connection refused, host
  unreachable, DNS failure, or timeout), the job is queued instead of being
  sent in a guessed format. The failed query is never cached, so the next
  attempt probes the printer again.
- If the printer refuses the connection while the job is submitted, nothing has
  reached the printer, so the job is queued as well.
- Queued jobs use the existing busy-printer retry queue: Print Bridge polls the
  printer every 15 seconds, resends the job when the printer is back, and reports
  a failure after 120 attempts (about 30 minutes).
- The job result reports status code `queued-busy` with the message
  *printer unreachable; queued for retry when it is back online*, and the
  notification and status-reply text mention that the printer is busy or
  unreachable.

Timeouts while *waiting for the response to a job that was sent* keep their
previous behaviour (the job is treated as submitted), because the printer may
already be printing.

## Checking what your printer advertises

Run the **Check Printer Capabilities** service (or press its button). The
resulting sensor attributes list `document_formats`, `urf_supported`,
`print_color_modes`, `selected_document_format` and whether the printer was
`unreachable`.
