"""Capability-based IPP decisions shared by submission and job monitoring.

Do not infer protocol support from a manufacturer's name. Retain the selected
format and print options, and never retry a document after an ambiguous upload:
the printer may already have printed some of its pages.
"""

GZIP_MIN_BYTES = 64 * 1024 * 1024


def printer_readiness_error(identity):
    reasons = identity.get("state_reasons", [])
    if any(reason.startswith("spool-area-full") for reason in reasons):
        return (
            "The printer reports that its spool memory is full (spool-area-full). "
            "Cancel retained jobs on the printer or restart it before retrying."
        )
    if identity.get("accepting_jobs") is False:
        return "The printer is not accepting print jobs. Check its control panel before retrying."
    return ""


def document_compression(identity, size, *, threshold=GZIP_MIN_BYTES):
    """ipptool must apply this compression to FILE data, not just declare it."""
    return "gzip" if size > threshold and "gzip" in identity.get("compressions", []) else None


def job_is_paused(attributes):
    return str(attributes.get("job-state", "")).lower() in {
        "4", "pending-held", "6", "processing-stopped",
    }


def job_status_detail(status, attributes, identity=None):
    """Explain recoverable pauses without treating them as failed submissions."""
    identity = identity or {}
    reasons = attributes.get("job-state-reasons", "")
    if job_is_paused(attributes):
        printer_reasons = identity.get("state_reasons", [])
        if any(reason.startswith(("media-empty", "media-needed")) for reason in printer_reasons):
            message = "Printing paused: load paper in the requested tray and confirm on the printer."
        elif any(reason.startswith("media-jam") for reason in printer_reasons):
            message = "Printing paused: clear the paper jam and confirm on the printer."
        else:
            message = printer_readiness_error(identity) or "Printing paused: check the printer's control panel."
        return message + " The current job remains active; do not resend it."
    if status == "error" and "resources-are-not-ready" in reasons:
        return printer_readiness_error(identity) or (
            "The printer aborted the job because its resources were not ready. "
            "Check its control panel and printed pages before retrying."
        )
    useful = [reason.strip() for reason in reasons.split(",") if reason.strip() and reason.strip() != "none"]
    if status == "processing":
        # Some Brother firmware retains printer-stopped after paper is loaded.
        # The current job-state determines whether this is still a pause.
        extra = [reason for reason in useful if reason not in {"job-incoming", "job-printing", "printer-stopped"}]
        return "The printer is processing the document." + (" " + ", ".join(extra) if extra else "")
    return ", ".join(useful)
