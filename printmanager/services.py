import mmap
import os
import re
import struct
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote, urlparse

import fitz
from django.conf import settings

from .ipp_policy import GZIP_MIN_BYTES, document_compression, job_is_paused, job_status_detail, printer_readiness_error


class CupsError(RuntimeError):
    pass


SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
SAFE_OPTION = re.compile(r"^[A-Za-z0-9_.-]+$")
SAFE_PAGE_RANGES = re.compile(r"^\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*$")
PWG_GZIP_MIN_BYTES = GZIP_MIN_BYTES
MEDIA_POINTS = {
    "a3": (841.89, 1190.55),
    "iso_a3_297x420mm": (841.89, 1190.55),
    "a4": (595.28, 841.89),
    "iso_a4_210x297mm": (595.28, 841.89),
    "a5": (419.53, 595.28),
    "iso_a5_148x210mm": (419.53, 595.28),
    "letter": (612.0, 792.0),
    "na_letter_8.5x11in": (612.0, 792.0),
    "legal": (612.0, 1008.0),
    "na_legal_8.5x14in": (612.0, 1008.0),
}


def _run(args, *, timeout=None):
    env = os.environ.copy()
    if settings.CUPS_SERVER:
        env["CUPS_SERVER"] = settings.CUPS_SERVER
    try:
        result = subprocess.run(
            args, capture_output=True, text=True,
            timeout=timeout or settings.CUPS_COMMAND_TIMEOUT,
            check=False, env=env,
        )
    except FileNotFoundError as exc:
        raise CupsError(f"CUPS command not installed: {args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CupsError(f"{args[0]} did not finish before the timeout.") from exc
    if result.returncode:
        raise CupsError((result.stderr or result.stdout or "CUPS command failed").strip())
    return result.stdout.strip()


def _validate_name(value, label="value"):
    if not value or not SAFE_NAME.fullmatch(value):
        raise CupsError(f"Invalid {label}.")


def parse_option_lines(text):
    options = {}
    for line in text.splitlines():
        match = re.match(r"^([^/\s]+)(?:/[^:]+)?:\s*(.*)$", line.strip())
        if not match:
            continue
        name, raw_values = match.groups()
        values, selected = [], ""
        for value in raw_values.split():
            is_selected = value.startswith("*")
            clean = value.lstrip("*").split("/", 1)[0]
            values.append(clean)
            if is_selected:
                selected = clean
        options[name] = {"choices": values, "selected": selected}
    return options


def _suggest_queue_name(uri):
    parsed = urlparse(uri)
    source = unquote(parsed.hostname or parsed.path.rsplit("/", 1)[-1] or "printer")
    name = re.sub(r"[^A-Za-z0-9_.-]+", "-", source).strip("-.")
    return (name or "printer")[:127]


def parse_devices(text):
    """Parse `lpinfo -v` output into safe data for the discovery UI."""
    devices = []
    seen = set()
    for raw_line in text.splitlines():
        parts = raw_line.strip().split(maxsplit=1)
        if len(parts) != 2:
            continue
        kind, uri = parts
        if kind not in {"network", "direct", "serial"} or uri in seen:
            continue
        scheme = urlparse(uri).scheme.lower()
        if not scheme or scheme in {"file", "http", "https"}:
            continue
        seen.add(uri)
        queue_name = _suggest_queue_name(uri)
        driver = "everywhere" if scheme in {"ipp", "ipps", "dnssd"} else "raw"
        label = unquote(urlparse(uri).hostname or queue_name)
        devices.append({
            "kind": kind,
            "uri": uri,
            "scheme": scheme,
            "name": queue_name,
            "description": label,
            "driver": driver,
            "driverless": driver == "everywhere",
        })
    return devices


IPP_ATTRIBUTES = (
    "printer-name", "printer-info", "printer-location", "printer-make-and-model",
    "printer-state", "printer-is-accepting-jobs", "media-default", "media-supported", "media-source-supported",
    "sides-default", "sides-supported", "print-color-mode-default",
    "print-color-mode-supported", "print-quality-default", "print-quality-supported",
    "printer-resolution-default", "printer-resolution-supported",
    "orientation-requested-default", "orientation-requested-supported",
    "print-scaling-default", "print-scaling-supported", "copies-default",
    "copies-supported", "output-bin-default", "output-bin-supported",
    "finishings-default", "finishings-supported", "media-col-default",
    "document-format-default", "document-format-preferred", "document-format-supported",
    "printer-device-id",
    "printer-state-reasons", "printer-state-message", "printer-alert", "printer-alert-description",
    "marker-names", "marker-colors", "marker-types",
    "marker-levels", "marker-low-levels", "marker-high-levels",
)


def parse_ipp_attributes(output, uri=""):
    raw = {}
    for line in output.splitlines():
        match = re.match(r"^\s*([a-z][a-z0-9-]+)\s+\([^)]*\)\s*=\s*(.*?)\s*$", line)
        if match:
            raw[match.group(1)] = match.group(2)

    def values(attribute):
        return [value.strip() for value in raw.get(attribute, "").split(",") if value.strip()]

    specs = (
        ("media", "media-supported", "media-default"),
        ("media-source", "media-source-supported", "media-source-default"),
        ("sides", "sides-supported", "sides-default"),
        ("print-color-mode", "print-color-mode-supported", "print-color-mode-default"),
        ("print-quality", "print-quality-supported", "print-quality-default"),
        ("printer-resolution", "printer-resolution-supported", "printer-resolution-default"),
        ("orientation-requested", "orientation-requested-supported", "orientation-requested-default"),
        ("print-scaling", "print-scaling-supported", "print-scaling-default"),
        ("output-bin", "output-bin-supported", "output-bin-default"),
        ("finishings", "finishings-supported", "finishings-default"),
    )
    options = {}
    for option_name, supported_attr, default_attr in specs:
        choices = values(supported_attr)
        if not choices:
            continue
        selected = raw.get(default_attr, "")
        if option_name == "orientation-requested":
            choices = [{"portrait": "3", "landscape": "4"}.get(choice, choice) for choice in choices]
            selected = {"portrait": "3", "landscape": "4"}.get(selected, selected)
        options[option_name] = {"choices": choices, "selected": selected}

    media_col_default = raw.get("media-col-default", "")
    media_source_default = re.search(r"(?:^|\s)media-source=([^\s}]+)", media_col_default)
    if media_source_default and "media-source" in options:
        options["media-source"]["selected"] = media_source_default.group(1)

    return {
        "name": raw.get("printer-name", ""),
        "queue_name": re.sub(r"[^A-Za-z0-9_.-]+", "-", raw.get("printer-name", "")).strip("-.")[:127] or _suggest_queue_name(uri),
        "description": raw.get("printer-info", ""),
        "location": raw.get("printer-location", ""),
        "model": raw.get("printer-make-and-model", ""),
        "state": raw.get("printer-state", ""),
        "accepting_jobs": {"true": True, "false": False}.get(raw.get("printer-is-accepting-jobs", "").lower()),
        "options": options,
        "defaults": {name: spec["selected"] for name, spec in options.items() if spec.get("selected")},
        "document_formats": values("document-format-supported"),
        "preferred_document_format": raw.get("document-format-preferred", ""),
        "postscript_supported": "POSTSCRIPT" in re.split(
            r"[,\s]+", (re.search(r"(?:^|;)CMD:([^;]*)", raw.get("printer-device-id", "")) or ["", ""])[1].upper()
        ),
        "pwg_sheet_back": raw.get("pwg-raster-document-sheet-back", ""),
        "pwg_resolutions": values("pwg-raster-document-resolution-supported"),
        "compressions": values("compression-supported"),
        "supplies": _parse_supplies(raw),
        "state_reasons": values("printer-state-reasons"),
        "alerts": _printer_alerts(values("printer-state-reasons"), raw),
    }


def _parse_supplies(raw):
    names = [v.strip() for v in raw.get("marker-names", "").split(",") if v.strip()]
    levels = [v.strip() for v in raw.get("marker-levels", "").split(",") if v.strip()]
    types = [v.strip() for v in raw.get("marker-types", "").split(",") if v.strip()]
    return [{"name": name, "level": levels[i] if i < len(levels) else "", "type": types[i] if i < len(types) else ""} for i, name in enumerate(names)]


def _printer_alerts(reasons, raw=None):
    """Turn standard IPP printer-state-reasons into actionable UI alerts."""
    raw = raw or {}
    known = (
        (("spool-area-full",), "Printer memory is full", "Cancel retained jobs on the printer or restart it before retrying.", "danger", "bi-exclamation-octagon-fill"),
        (("media-jam",), "Paper jam", "Remove the jammed paper and check the paper path.", "danger", "bi-exclamation-octagon-fill"),
        (("media-empty", "media-needed"), "Out of paper", "Load paper in the requested tray.", "danger", "bi-file-earmark-x-fill"),
        (("toner-empty", "marker-supply-empty"), "Toner is empty", "Replace the empty toner or ink supply.", "danger", "bi-droplet-fill"),
        (("toner-low", "marker-supply-low"), "Toner is low", "Printing can continue, but the supply should be replaced soon.", "warning", "bi-droplet-half"),
    )
    alerts = []
    normalized = [(reason, re.sub(r"-(?:report|warning|error)$", "", reason.lower())) for reason in reasons if reason.lower() not in {"none", "paused"}]
    for original, reason in normalized:
        match = next((item for item in known if any(token in reason for token in item[0])), None)
        if match:
            _, title, guidance, severity, icon = match
        else:
            title, guidance, severity, icon = reason.replace("-", " ").title(), "Check the printer before continuing.", "warning", "bi-exclamation-triangle-fill"
        description = raw.get("printer-alert-description") or raw.get("printer-state-message") or guidance
        alerts.append({"code": original, "title": title, "description": description, "severity": severity, "icon": icon})
    return alerts


def inspect_ipp_printer(uri, *, timeout=None):
    template = "/usr/share/cups/ipptool/get-printer-attributes.test"
    output = _run(["ipptool", "-tv", uri, template], timeout=timeout)
    return parse_ipp_attributes(output, uri)


def printer_availability(printer):
    """Return a small, UI-safe live status without changing printer state."""
    try:
        identity = inspect_ipp_printer(
            printer.device_uri,
            timeout=settings.CUPS_STATUS_TIMEOUT,
        )
    except CupsError as exc:
        return {"connected": False, "state": "offline", "label": "Offline", "detail": str(exc), "supplies": [], "state_reasons": [], "alerts": []}
    state = str(identity.get("state") or "idle").lower()
    if state in {"5", "stopped"}:
        return {"connected": True, "state": "stopped", "label": "Needs attention", "detail": "The printer is reachable but stopped.", "supplies": identity.get("supplies", []), "state_reasons": identity.get("state_reasons", []), "alerts": identity.get("alerts", [])}
    if state in {"4", "processing"}:
        return {"connected": True, "state": "processing", "label": "Printing", "detail": "Connected and processing a job.", "supplies": identity.get("supplies", []), "state_reasons": identity.get("state_reasons", []), "alerts": identity.get("alerts", [])}
    return {"connected": True, "state": "ready", "label": "Ready", "detail": "Connected and ready.", "supplies": identity.get("supplies", []), "state_reasons": identity.get("state_reasons", []), "alerts": identity.get("alerts", [])}


def printer_availabilities(printers):
    """Probe multiple printers concurrently so offline devices do not stack delays."""
    if not printers:
        return []
    with ThreadPoolExecutor(max_workers=min(len(printers), 8)) as executor:
        statuses = executor.map(printer_availability, printers)
    return [
        {"printer": printer, **status}
        for printer, status in zip(printers, statuses)
    ]


def discover_printers():
    # The bundled CUPS service has host networking so mDNS reaches it. It
    # publishes a small cache through the private shared socket directory.
    discovery_file = getattr(settings, "CUPS_DISCOVERY_FILE", "")
    if discovery_file:
        try:
            uris = Path(discovery_file).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise CupsError("Network discovery is starting; try again in a few seconds.") from exc
        return parse_devices("\n".join(f"network {uri.strip()}" for uri in uris if uri.strip()))
    return parse_devices(_run(["lpinfo", "-v"]))


def probe_printer(uri, driver="everywhere"):
    """Read live capabilities and defaults directly from the printer over IPP."""
    if uri not in {device["uri"] for device in discover_printers()}:
        raise CupsError("The printer is no longer present in network discovery.")
    return inspect_ipp_printer(uri)


def configure_printer(printer):
    _validate_name(printer.name, "printer name")
    args = ["lpadmin", "-p", printer.name, "-v", printer.device_uri, "-m", printer.driver]
    if printer.description:
        args += ["-D", printer.description]
    if printer.location:
        args += ["-L", printer.location]
    args += ["-o", f"printer-is-shared={'true' if printer.is_shared else 'false'}"]
    for key, value in printer.default_options.items():
        _validate_name(str(key), "option name")
        args += ["-o", f"{key}={value}"]
    _run(args)
    _run(["cupsenable" if printer.is_enabled else "cupsdisable", printer.name])
    if printer.is_enabled:
        _run(["cupsaccept", printer.name])
    if printer.is_default:
        _run(["lpadmin", "-d", printer.name])


def sync_options(printer):
    _validate_name(printer.name, "printer name")
    return parse_option_lines(_run(["lpoptions", "-p", printer.name, "-l"]))


def _resolution_dpi(options):
    match = re.match(r"^(\d+)", str(options.get("printer-resolution", "600")))
    return min(max(int(match.group(1)) if match else 600, 72), 1200)


def _convert_pdf(path, document_format, options, page_ranges="", pwg_sheet_back="", progress=None):
    """Render a PDF to a format accepted natively by a driverless printer."""
    if page_ranges and not SAFE_PAGE_RANGES.fullmatch(page_ranges):
        raise CupsError("Invalid page range.")
    if document_format == "application/pdf":
        is_mono = options.get("print-color-mode") == "monochrome"
        device, suffix = ("pdfimage8" if is_mono else "pdfimage24"), ".pdf"
    elif document_format == "application/octet-stream":
        # IPP auto-sensing: the printer identifies the PostScript payload.
        device, suffix = "ps2write", ".ps"
    elif document_format == "image/pwg-raster":
        device, suffix = "pwgraster", ".pwg"
    elif document_format == "image/urf":
        is_mono = options.get("print-color-mode") == "monochrome"
        device, suffix = ("urfgray" if is_mono else "urfrgb"), ".urf"
    else:
        raise CupsError(f"No PDF conversion is available for {document_format}.")

    temporary = tempfile.NamedTemporaryFile(prefix="print-", suffix=suffix, delete=False)
    temporary.close()
    output_path = Path(temporary.name)
    resolution = _resolution_dpi(options)
    if document_format == "application/pdf":
        # A moderate fixed resolution keeps the normalized PDF broadly
        # compatible and prevents multi-page image documents becoming huge.
        resolution = min(resolution, 300)
    elif document_format in {"image/pwg-raster", "image/urf"}:
        resolution = min(resolution, 600)
    args = [
        "gs", "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", f"-sDEVICE={device}",
        f"-r{resolution}", f"-sOutputFile={output_path}",
    ]
    page_size = MEDIA_POINTS.get(str(options.get("media", "")).lower()) if device != "ps2write" else None
    if page_size:
        width, height = page_size
        # Raster dimensions describe the physical sheet as it moves through the
        # printer. Keep its canonical feed orientation; orientation-requested
        # tells the printer how the logical page is oriented on that sheet.
        if document_format == "application/pdf":
            if str(options.get("orientation-requested")) == "4" and width < height:
                width, height = height, width
            elif str(options.get("orientation-requested")) == "3" and width > height:
                width, height = height, width
        args += [
            "-dFIXEDMEDIA", "-dPDFFitPage", "-dAutoRotatePages=/PageByPage",
            f"-dDEVICEWIDTHPOINTS={width}", f"-dDEVICEHEIGHTPOINTS={height}",
        ]
    if device == "pwgraster":
        # Ghostscript must render the back pages in the printer's native
        # coordinate system, not just mark Duplex/Tumble in the page header.
        sheet_back = {"normal": "Normal", "rotated": "Rotated",
                      "flipped": "Flipped", "manual-tumble": "ManualTumble"}.get(pwg_sheet_back.lower())
        if sheet_back:
            args.append(f"-scupsBackSideOrientation={sheet_back}")
        if options.get("print-color-mode") == "monochrome":
            # Driverless monochrome printers commonly advertise only sGray_8.
            # Ghostscript otherwise emits Black_1, which some firmware accepts
            # as a job but renders as blank pages.
            args += ["-dcupsColorSpace=18", "-dcupsBitsPerColor=8", "-dcupsColorOrder=0",
                     "-sColorConversionStrategy=Gray", "-dProcessColorModel=/DeviceGray"]
        else:
            args += ["-dcupsColorSpace=19", "-dcupsBitsPerColor=8", "-dcupsColorOrder=0"]
        sides = options.get("sides")
        if sides in {"one-sided", "two-sided-long-edge", "two-sided-short-edge"}:
            args += [
                f"-dDuplex={'false' if sides == 'one-sided' else 'true'}",
                f"-dTumble={'true' if sides == 'two-sided-short-edge' else 'false'}",
            ]
    if page_ranges:
        args.append(f"-sPageList={page_ranges}")
    args.append(str(path))
    try:
        # Run the external renderer while periodically reporting its output size.
        if progress:
            with ThreadPoolExecutor(max_workers=1) as executor:
                rendering = executor.submit(_run, args, timeout=settings.CUPS_CONVERSION_TIMEOUT)
                from concurrent.futures import TimeoutError as FutureTimeout
                while True:
                    try:
                        rendering.result(timeout=2)
                        break
                    except FutureTimeout:
                        progress(f"Rendering document: {output_path.stat().st_size / (1024 * 1024):.1f} MB prepared.")
        else:
            _run(args, timeout=settings.CUPS_CONVERSION_TIMEOUT)
        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise CupsError("PDF conversion produced an empty print document.")
        if device == "ps2write":
            _set_postscript_duplex(output_path, options.get("sides"))
        if document_format == "image/urf" and options.get("print-color-mode") == "monochrome":
            _normalize_urf_luminance(output_path, progress=progress)
        if document_format == "image/urf":
            _validate_urf_header(output_path, options)
        if document_format == "image/pwg-raster":
            _set_pwg_backside_transforms(output_path, options.get("sides"), pwg_sheet_back)
            _validate_pwg_header(output_path, options)
        return output_path
    except Exception:
        output_path.unlink(missing_ok=True)
        raise


def _set_postscript_duplex(path, sides):
    """Set hardware duplex in the PDL as well as the IPP job ticket."""
    if sides not in {"one-sided", "two-sided-long-edge", "two-sided-short-edge"}:
        return
    duplex = "false" if sides == "one-sided" else "true"
    tumble = "true" if sides == "two-sided-short-edge" else "false"
    setup = (f"%%BeginSetup\n<< /Duplex {duplex} /Tumble {tumble} >> setpagedevice\n"
             "%%EndSetup\n").encode("ascii")
    temporary = tempfile.NamedTemporaryFile(prefix="print-", suffix=".ps", delete=False)
    temporary_path = Path(temporary.name)
    try:
        with temporary, path.open("rb") as original:
            found = False
            for line in original:
                temporary.write(line)
                if not found and line.strip() == b"%%EndProlog":
                    temporary.write(setup)
                    found = True
            if not found:
                raise CupsError("PostScript conversion produced no prolog boundary.")
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def _encode_urf_row(row):
    encoded = bytearray()
    position = 0
    while position < len(row):
        run = 1
        while position + run < len(row) and run < 128 and row[position + run] == row[position]:
            run += 1
        if run >= 2:
            encoded.extend((run - 1, row[position]))
            position += run
            continue
        start = position
        position += 1
        while position < len(row) and position - start < 128:
            next_run = 1
            while position + next_run < len(row) and next_run < 2 and row[position + next_run] == row[position]:
                next_run += 1
            if next_run >= 2:
                break
            position += 1
        length = position - start
        if length == 1:
            encoded.extend((0, row[start]))
        else:
            encoded.append(257 - length)
            encoded.extend(row[start:position])
    return encoded


def _normalize_urf_luminance(path, progress=None):
    """Relabel DeviceW as W8 without decoding/recompressing unchanged pixels.

    Walk the compressed packets to find page boundaries, preserving both the
    luminance samples and URF's implicit end-of-row fill exactly as emitted.
    mmap avoids holding a second full copy of large print documents in RAM.
    """
    with Path(path).open("r+b") as document:
        if os.fstat(document.fileno()).st_size < 12:
            raise CupsError("PDF conversion produced an invalid URF document.")
        with mmap.mmap(document.fileno(), 0) as source:
            if source[:8] != b"UNIRAST\0":
                raise CupsError("PDF conversion produced an invalid URF document.")
            position = 12
            pages = 0
            while position < len(source):
                if position + 32 > len(source):
                    raise CupsError("PDF conversion produced a truncated URF page header.")
                header_position = position
                bits, color_space = source[position], source[position + 1]
                width, height = struct.unpack_from(">II", source, position + 12)
                if bits != 8 or color_space not in {0, 4} or not width or not height:
                    raise CupsError("PDF conversion produced an unsupported URF color format.")
                position += 32
                rows = 0
                while rows < height:
                    if position >= len(source):
                        raise CupsError("PDF conversion produced truncated URF image data.")
                    repeats = source[position] + 1
                    position += 1
                    pixels = 0
                    while pixels < width:
                        if position >= len(source):
                            raise CupsError("PDF conversion produced truncated URF image data.")
                        control = source[position]
                        position += 1
                        if control == 128:
                            pixels = width
                        elif control <= 127:
                            pixels += control + 1
                            position += 1
                        else:
                            length = 257 - control
                            pixels += length
                            position += length
                        if position > len(source):
                            raise CupsError("PDF conversion produced truncated URF image data.")
                    rows += repeats
                    if pixels != width or rows > height:
                        raise CupsError("PDF conversion produced invalid URF image dimensions.")
                source[header_position + 1] = 0
                pages += 1
                if progress:
                    progress(f"Preparing printer data: {pages} pages checked ({position * 100 // len(source)}%).")
            if not pages:
                raise CupsError("PDF conversion produced an empty URF document.")


def _validate_urf_header(path, options):
    """Check that Ghostscript produced an AirPrint color model and sheet size."""
    with Path(path).open("rb") as document:
        header = document.read(44)
    if len(header) < 44 or header[:8] != b"UNIRAST\0":
        raise CupsError("PDF conversion produced an invalid URF document.")
    depth, color_space = header[12:14]
    expected = (8, 0) if options.get("print-color-mode") == "monochrome" else (24, 5)
    if (depth, color_space) != expected:
        raise CupsError("PDF conversion produced an unsupported URF color format.")
    page_size = MEDIA_POINTS.get(str(options.get("media", "")).lower())
    if page_size:
        width, height, dpi = struct.unpack_from(">III", header, 24)
        expected_pixels = tuple(round(points * min(_resolution_dpi(options), 600) / 72) for points in page_size)
        if (width, height) != expected_pixels or dpi != min(_resolution_dpi(options), 600):
            raise CupsError("PDF conversion produced URF dimensions that do not match the physical paper.")


def _validate_pwg_header(path, options):
    """Reject PWG output that does not match the standard 8-bit color model."""
    header = Path(path).read_bytes()[:408]
    if len(header) < 408 or header[:4] != b"RaS2":
        raise CupsError("PDF conversion produced an invalid PWG Raster document.")
    bits_per_color = struct.unpack_from(">I", header, 388)[0]
    bits_per_pixel = struct.unpack_from(">I", header, 392)[0]
    color_space = struct.unpack_from(">I", header, 404)[0]
    expected = (8, 8, 18) if options.get("print-color-mode") == "monochrome" else (8, 24, 19)
    if (bits_per_color, bits_per_pixel, color_space) != expected:
        raise CupsError("PDF conversion produced an unsupported PWG Raster color format.")
    sides = options.get("sides")
    if sides in {"one-sided", "two-sided-long-edge", "two-sided-short-edge"}:
        duplex = struct.unpack_from(">I", header, 276)[0]
        tumble = struct.unpack_from(">I", header, 372)[0]
        expected_duplex = int(sides != "one-sided")
        expected_tumble = int(sides == "two-sided-short-edge")
        if (duplex, tumble) != (expected_duplex, expected_tumble):
            raise CupsError("PDF conversion produced PWG Raster duplex settings that do not match the print job.")
    page_size = MEDIA_POINTS.get(str(options.get("media", "")).lower())
    if page_size:
        width, height = struct.unpack_from(">II", header, 376)
        dpi = min(_resolution_dpi(options), 600)
        expected_pixels = tuple(round(points * dpi / 72) for points in page_size)
        if (width, height) != expected_pixels:
            raise CupsError("PDF conversion produced PWG Raster dimensions that do not match the physical paper.")


def _set_pwg_backside_transforms(path, sides, sheet_back):
    """Fill the PWG coordinate fields that Ghostscript leaves unset."""
    backside = {
        ("two-sided-long-edge", "rotated"): (-1, -1),
        ("two-sided-short-edge", "manual-tumble"): (-1, -1),
        ("two-sided-long-edge", "flipped"): (1, -1),
        ("two-sided-short-edge", "flipped"): (-1, 1),
    }.get((sides, sheet_back.lower()), (1, 1))
    with Path(path).open("r+b") as document, mmap.mmap(document.fileno(), 0) as raster:
        position = 0
        page = 0
        while (position := raster.find(b"PwgRaster\0", position)) != -1:
            if position + 1796 > len(raster):
                raise CupsError("PDF conversion produced a truncated PWG Raster page header.")
            transform = (1, 1) if page % 2 == 0 or sides == "one-sided" else backside
            struct.pack_into(">ii", raster, position + 456, *transform)
            page += 1
            position += 1796
        if not page:
            raise CupsError("PDF conversion produced no PWG Raster pages.")


def _pdf_contains_images(path) -> bool:
    try:
        with fitz.open(path) as document:
            return any(page.get_images(full=True) for page in document)
    except (fitz.FileDataError, OSError, RuntimeError):
        return False


def _select_document_format(printer, path=None):
    formats = list(printer.document_formats or [])
    preferred = printer.preferred_document_format
    override = getattr(printer, "document_format_override", "")
    identity = None
    if not formats:
        identity = inspect_ipp_printer(printer.device_uri)
        formats = identity.get("document_formats", [])
        preferred = identity.get("preferred_document_format", "")
    if override:
        if override not in formats:
            raise CupsError(f"The selected document format {override} is not advertised by the printer.")
        return override
    if "application/pdf" not in formats and "application/octet-stream" in formats:
        identity = identity or inspect_ipp_printer(printer.device_uri)
        if identity.get("postscript_supported"):
            return "application/octet-stream"
    # Preserve the original PDF whenever the printer accepts it.  This keeps
    # text and vector graphics intact and also avoids printers which advertise
    # URF/PWG support but abort those jobs later with document-format-error.
    # Raster conversion remains available only for printers without PDF input.
    candidates = ("application/pdf", preferred if preferred != "application/octet-stream" else "", "image/urf", "image/pwg-raster")
    for candidate in candidates:
        if candidate in formats:
            return candidate
    supported = ", ".join(formats) or "unknown"
    raise CupsError(f"The printer does not accept PDF, PWG Raster, or URF (reported: {supported}).")


def _ipp_value(value, label):
    value = str(value)
    if not value or not re.fullmatch(r"[A-Za-z0-9_./-]+", value):
        raise CupsError(f"Invalid IPP {label}.")
    return value


def _ipp_job_lines(*, copies, options):
    quality = {"draft": "3", "normal": "4", "high": "5"}
    lines = [
        f"ATTR integer copies {int(copies)}",
    ]
    attribute_types = {
        "sides": "keyword", "media": "keyword", "media-source": "keyword",
        "print-color-mode": "keyword", "print-scaling": "keyword",
        "output-bin": "keyword", "orientation-requested": "enum",
        "printer-resolution": "resolution",
    }
    for name, ipp_type in attribute_types.items():
        value = options.get(name)
        if value not in (None, ""):
            lines.append(f"ATTR {ipp_type} {name} {_ipp_value(value, name)}")
    if options.get("print-quality") in quality:
        lines.append(f"ATTR enum print-quality {quality[options['print-quality']]}")
    return lines


def _direct_ipp_request(*, printer, source_path, title, copies, document_format, options, operation):
    job_lines = _ipp_job_lines(copies=copies, options=options)
    safe_title = re.sub(r"[\x00-\x1f\x7f]+", " ", str(title))
    safe_title = safe_title.replace("\\", "\\\\").replace('"', '\\"')
    body = [
        "{", f'NAME "{operation}"', f"OPERATION {operation}",
        "GROUP operation-attributes-tag", "ATTR charset attributes-charset utf-8",
        "ATTR language attributes-natural-language en", f"ATTR uri printer-uri {printer.device_uri}",
        "ATTR name requesting-user-name pdf-manager", f'ATTR name job-name "{safe_title}"',
        "ATTR boolean ipp-attribute-fidelity true",
    ]
    if operation != "Create-Job":
        body.append(f"ATTR mimeMediaType document-format {_ipp_value(document_format, 'document format')}")
    body += ["GROUP job-attributes-tag", *job_lines]
    if operation == "Print-Job":
        escaped_path = str(source_path).replace("\\", "\\\\").replace('"', '\\"')
        body.append(f'FILE "{escaped_path}"')
    body += ["STATUS successful-ok", "}"]
    template = tempfile.NamedTemporaryFile(mode="w", suffix=".test", prefix="ipp-job-", delete=False)
    try:
        template.write("\n".join(body))
        template.close()
        return _run(
            ["ipptool", "-tv", printer.device_uri, template.name],
            timeout=settings.CUPS_CONVERSION_TIMEOUT,
        )
    finally:
        Path(template.name).unlink(missing_ok=True)


def _ipp_job_operation(*, printer, job_uri, operation, source_path=None, document_format=None,
                       compression=None, timeout=None):
    operation_timeout = timeout if timeout is not None else (
        settings.CUPS_SUBMISSION_TIMEOUT if operation == "Send-Document"
        else settings.CUPS_CONVERSION_TIMEOUT
    )
    body = [
        "{", f'NAME "{operation}"', f"OPERATION {operation}",
        "GROUP operation-attributes-tag", "ATTR charset attributes-charset utf-8",
        "ATTR language attributes-natural-language en", f"ATTR uri job-uri {job_uri}",
        "ATTR name requesting-user-name pdf-manager",
    ]
    if operation == "Send-Document":
        body += [
            f"ATTR mimeMediaType document-format {_ipp_value(document_format, 'document format')}",
            *([f"ATTR keyword compression {_ipp_value(compression, 'compression')}"] if compression else []),
            # cupsFileRead transparently decompresses FILE inputs. Compression
            # must be enabled in ipptool, not only declared in the IPP ticket.
            *([f"COMPRESSION {_ipp_value(compression, 'compression')}"] if compression else []),
            "ATTR boolean last-document true",
        ]
        escaped_path = str(source_path).replace("\\", "\\\\").replace('"', '\\"')
        body.append(f'FILE "{escaped_path}"')
    elif operation == "Get-Job-Attributes":
        body.append("ATTR keyword requested-attributes all")
    body += ["STATUS successful-ok", "}"]
    template = tempfile.NamedTemporaryFile(mode="w", suffix=".test", prefix="ipp-operation-", delete=False)
    try:
        template.write("\n".join(body))
        template.close()
        return _run(
            ["ipptool", "-T", str(operation_timeout), "-tv", printer.device_uri, template.name],
            timeout=operation_timeout,
        )
    finally:
        Path(template.name).unlink(missing_ok=True)


def _effective_ipp_options(output):
    effective = {}
    names = (
        "copies", "sides", "media", "print-color-mode", "print-quality",
        "printer-resolution", "orientation-requested", "print-scaling", "output-bin",
    )
    for name in names:
        match = re.search(rf"^\s*{re.escape(name)}\s+\([^)]*\)\s*=\s*(.*?)\s*$", output, re.MULTILINE)
        if match:
            effective[name] = match.group(1)
    media_col = re.search(r"^\s*media-col\s+\([^)]*\)\s*=\s*(.*?)\s*$", output, re.MULTILINE)
    if media_col:
        source = re.search(r"media-source=([^\s}]+)", media_col.group(1))
        if source:
            effective["media-source"] = source.group(1)
    return effective


def read_job_status(job):
    """Return normalized live IPP state and useful vendor-provided details."""
    if not job.job_uri:
        raise CupsError("This older job has no IPP tracking address.")
    output = _ipp_job_operation(
        printer=job.printer,
        job_uri=job.job_uri,
        operation="Get-Job-Attributes",
        timeout=settings.CUPS_STATUS_TIMEOUT,
    )
    raw = {}
    for line in output.splitlines():
        match = re.match(r"^\s*([a-z][a-z0-9-]+)\s+\([^)]*\)\s*=\s*(.*?)\s*$", line)
        if match:
            raw[match.group(1)] = match.group(2)
    state = str(raw.get("job-state", "")).lower()
    status = {"3": "queued", "pending": "queued", "4": "queued", "pending-held": "queued", "5": "processing", "processing": "processing", "6": "processing", "processing-stopped": "processing", "7": "canceled", "canceled": "canceled", "8": "error", "aborted": "error", "9": "completed", "completed": "completed"}.get(state, "submitted")
    identity = {}
    if job_is_paused(raw) or (status == "error" and "resources-are-not-ready" in raw.get("job-state-reasons", "")):
        try:
            identity = inspect_ipp_printer(job.printer.device_uri, timeout=settings.CUPS_STATUS_TIMEOUT)
        except CupsError:
            # Keep the known job state even if the secondary printer query fails.
            pass
    attributes = {key: raw[key] for key in (
        "job-state", "job-state-reasons", "job-impressions", "job-impressions-completed",
        "job-media-sheets-completed", "time-at-creation", "time-at-processing", "time-at-completed",
    ) if key in raw}
    if identity:
        attributes["printer-state-reasons"] = ",".join(identity.get("state_reasons", []))
        attributes["printer-is-accepting-jobs"] = identity.get("accepting_jobs")
    return {"status": status, "detail": job_status_detail(status, raw, identity), "attributes": attributes}



def _verify_effective_options(requested, effective):
    orientation = {"3": "portrait", "4": "landscape", "5": "reverse-landscape", "6": "reverse-portrait"}
    checks = {
        "sides": requested.get("sides"),
        "media": requested.get("media"),
        "print-color-mode": requested.get("print-color-mode"),
        "print-quality": requested.get("print-quality"),
        "printer-resolution": requested.get("printer-resolution"),
        "orientation-requested": orientation.get(str(requested.get("orientation-requested")), requested.get("orientation-requested")),
        "print-scaling": requested.get("print-scaling"),
        "output-bin": requested.get("output-bin"),
    }
    mismatches = []
    for name, expected in checks.items():
        actual = effective.get(name)
        if expected not in (None, "") and actual is not None and str(actual) != str(expected):
            mismatches.append(f"{name}: requested {expected}, printer stored {actual}")
    requested_source = requested.get("media-source")
    actual_source = effective.get("media-source")
    # 'auto' can legitimately resolve to the currently loaded physical tray.
    if requested_source not in (None, "", "auto") and actual_source and actual_source != requested_source:
        mismatches.append(f"media-source: requested {requested_source}, printer stored {actual_source}")
    if mismatches:
        raise CupsError("The printer changed requested options before printing: " + "; ".join(mismatches))


def certify_printer(printer):
    """Non-printing certification of advertised duplex modes and defaults."""
    document_format = _select_document_format(printer)
    sides_spec = printer.supported_options.get("sides", {})
    modes = sides_spec.get("choices") or [printer.default_options.get("sides", "one-sided")]
    report = {"transport": "ipp-create-send", "document_format": document_format, "sides": {}}
    for mode in modes:
        options = {**printer.default_options, "sides": mode}
        if document_format in {"image/pwg-raster", "image/urf"} and _resolution_dpi(options) > 600:
            options["printer-resolution"] = "600dpi"
        options = _transport_options(options, document_format)
        job_uri = ""
        try:
            options = _validate_transport_options(
                printer=printer, source_path="", title=f"Certification {mode}", copies=1,
                document_format=document_format, options=options,
            )
            created = _direct_ipp_request(
                printer=printer, source_path="", title=f"Certification {mode}", copies=1,
                document_format=document_format, options=options, operation="Create-Job",
            )
            uri_match = re.search(r"job-uri \(uri\) = (\S+)", created)
            if not uri_match:
                raise CupsError("Printer did not return the certification job URI.")
            job_uri = uri_match.group(1)
            stored = _ipp_job_operation(printer=printer, job_uri=job_uri, operation="Get-Job-Attributes")
            effective = _effective_ipp_options(stored)
            _verify_effective_options(options, effective)
            report["sides"][mode] = {"verified": True, "effective": effective.get("sides")}
        except CupsError as exc:
            report["sides"][mode] = {"verified": False, "error": str(exc)}
        finally:
            if job_uri:
                try:
                    _ipp_job_operation(printer=printer, job_uri=job_uri, operation="Cancel-Job")
                except CupsError:
                    pass
    return report


def _transport_options(options, document_format):
    prepared = dict(options)
    if document_format in {"image/pwg-raster", "image/urf"}:
        prepared.pop("orientation-requested", None)
        prepared.pop("print-scaling", None)
    return prepared


def _raster_copy_source(path, copies, page_ranges, collate, duplex):
    """Expand copies before rasterizing when the printer only accepts one raster copy."""
    if page_ranges and not SAFE_PAGE_RANGES.fullmatch(page_ranges):
        raise CupsError("Invalid page range.")
    temporary = tempfile.NamedTemporaryFile(prefix="print-copies-", suffix=".pdf", delete=False)
    temporary.close()
    output_path = Path(temporary.name)
    try:
        with fitz.open(path) as source, fitz.open() as output:
            pages = []
            for part in page_ranges.split(",") if page_ranges else [f"1-{len(source)}"]:
                bounds = part.split("-", 1)
                start = int(bounds[0])
                end = int(bounds[-1])
                if start < 1 or end < start or end > len(source):
                    raise CupsError("Page range is outside the document.")
                pages.extend(range(start - 1, end))
            if collate:
                for copy in range(copies):
                    for page in pages:
                        output.insert_pdf(source, from_page=page, to_page=page)
                    if duplex and len(pages) % 2 and copy < copies - 1:
                        rect = source[pages[-1]].rect
                        output.new_page(width=rect.width, height=rect.height)
            else:
                for page in pages:
                    for _ in range(copies):
                        output.insert_pdf(source, from_page=page, to_page=page)
            output.save(output_path)
        return output_path
    except Exception:
        output_path.unlink(missing_ok=True)
        raise


def _validate_transport_options(*, printer, source_path, title, copies, document_format, options):
    """Retry only the IPP options the device explicitly rejects."""
    prepared = dict(options)
    for _ in range(3):
        try:
            _direct_ipp_request(
                printer=printer, source_path=source_path, title=title, copies=copies,
                document_format=document_format, options=prepared, operation="Validate-Job",
            )
            return prepared
        except CupsError as exc:
            error = str(exc)
            if (
                "client-error-attributes-or-values-not-supported" in error
                and "media-source (unsupported)" in error
                and "media-source" in prepared
            ):
                source = prepared["media-source"]
                default_source = printer.supported_options.get("media-source", {}).get("selected")
                if source not in {"auto", default_source}:
                    raise CupsError(
                        f"The printer cannot select the {source} tray with a direct IPP "
                        "media-source option. Choose the printer's default tray."
                    ) from exc
                prepared.pop("media-source")
            elif (
                "client-error-conflicting-attributes" in error
                and "printer-resolution (resolution)" in error
                and prepared.get("print-quality") == "high"
                and "printer-resolution" in prepared
            ):
                prepared.pop("printer-resolution")
            else:
                raise
    raise CupsError("The printer rejected the print options after validation retries.")


def submit_pdf(*, printer, path, title, copies=1, page_ranges="", options=None, progress=None, receipt=None):
    progress = progress or (lambda detail: None)
    progress("Checking printer capabilities.")
    _validate_name(printer.name, "printer name")
    if not Path(path).is_file():
        raise CupsError("The PDF is no longer available.")
    merged = {**printer.default_options, **(options or {})}
    document_format = _select_document_format(printer, Path(path))
    if document_format in {"image/pwg-raster", "image/urf"} and _resolution_dpi(merged) > 600:
        merged["printer-resolution"] = "600dpi"
    pwg_sheet_back = ""
    identity = {}
    if document_format in {"image/pwg-raster", "image/urf"}:
        identity = inspect_ipp_printer(printer.device_uri)
        readiness_error = printer_readiness_error(identity)
        if readiness_error:
            raise CupsError(readiness_error)
        pwg_sheet_back = identity.get("pwg_sheet_back", "")
    if document_format == "image/pwg-raster" and merged.get("sides", "").startswith("two-sided-"):
        if pwg_sheet_back.lower() not in {"normal", "rotated", "flipped", "manual-tumble"}:
            raise CupsError("The printer did not report a supported PWG Raster back-side orientation.")
    converted_path = None
    compression = None
    copied_path = None
    try:
        source_path = Path(path)
        transport_options = _transport_options(merged, document_format)
        if document_format in {"image/urf", "image/pwg-raster"} and int(copies) > 1:
            copied_path = _raster_copy_source(
                source_path, int(copies), page_ranges,
                str(merged.get("Collate", "True")).lower() != "false",
                merged.get("sides") in {"two-sided-long-edge", "two-sided-short-edge"},
            )
            source_path = copied_path
            page_ranges = ""
            copies = 1
        if document_format != "application/pdf":
            converted_path = _convert_pdf(source_path, document_format, merged, page_ranges, pwg_sheet_back, progress=progress)
            source_path = converted_path
            compression = document_compression(identity, converted_path.stat().st_size, threshold=PWG_GZIP_MIN_BYTES)
        # Orientation and scaling have already been baked into raster formats.
        # Reapplying them in IPP can rotate the bitmap outside the physical
        # imageable area on otherwise successful driverless jobs.
        # Validate directly against the printer. The classic CUPS IPP backend
        # silently replaced duplex with one-sided for pass-through URF jobs.
        progress("Validating print settings with the printer.")
        transport_options = _validate_transport_options(
            printer=printer, source_path=source_path, title=title, copies=copies,
            document_format=document_format, options=transport_options,
        )
        created = _direct_ipp_request(
            printer=printer, source_path=source_path, title=title, copies=copies,
            document_format=document_format, options=transport_options, operation="Create-Job",
        )
        job_id = re.search(r"job-id \(integer\) = (\d+)", created)
        job_uri = re.search(r"job-uri \(uri\) = (\S+)", created)
        if not job_id or not job_uri:
            raise CupsError("The printer created a job without returning its identifier.")
        try:
            stored = _ipp_job_operation(printer=printer, job_uri=job_uri.group(1), operation="Get-Job-Attributes")
            effective = _effective_ipp_options(stored)
            _verify_effective_options(transport_options, effective)
            if receipt:
                receipt(job_uri.group(1), f"IPP job {job_id.group(1)} accepted by {printer.name}", merged, effective)
            progress(f"Sending document to printer ({source_path.stat().st_size / (1024 * 1024):.1f} MB before transport compression"
                     f"{'; gzip enabled' if compression else ''}).")
            _ipp_job_operation(
                printer=printer, job_uri=job_uri.group(1), operation="Send-Document",
                source_path=source_path, document_format=document_format,
                compression=compression,
            )
        except Exception:
            try:
                _ipp_job_operation(printer=printer, job_uri=job_uri.group(1), operation="Cancel-Job")
            except CupsError:
                pass
            raise
        accepted = f"IPP job {job_id.group(1)} accepted by {printer.name}"
        return accepted, merged, effective, job_uri.group(1)
    finally:
        if converted_path:
            converted_path.unlink(missing_ok=True)
        if copied_path:
            copied_path.unlink(missing_ok=True)
