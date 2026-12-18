"""Background jobs for slow print conversion and submission."""
import logging
import time

from django.utils import timezone

from .models import PrintJob
from .services import CupsError, read_job_status, submit_pdf


logger = logging.getLogger(__name__)


def submit_print_job(job_id):
    """Submit a persisted job to CUPS without tying it to an HTTP request."""
    try:
        job = PrintJob.objects.select_related("printer").get(pk=job_id)
    except PrintJob.DoesNotExist:
        return
    if job.status in {"completed", "canceled", "error"} or job.cups_job_id:
        return

    requested = dict(job.options)
    copies = requested.pop("copies", 1)
    page_ranges = requested.pop("page_ranges", "")
    job.status_detail = "Preparing and sending the document to the printer."
    job.started_at = timezone.now()
    job.save(update_fields=("status_detail", "started_at"))
    last_progress = [0.0, ""]

    def report_progress(detail):
        now = time.monotonic()
        phase = detail.split(":", 1)[0]
        if phase != last_progress[1] or now - last_progress[0] >= 2:
            PrintJob.objects.filter(pk=job.pk, status__in=("queued", "processing")).update(status_detail=detail)
            last_progress[:] = [now, phase]

    def record_receipt(uri, identifier, merged, effective):
        PrintJob.objects.filter(pk=job.pk).update(
            job_uri=uri, cups_job_id=identifier, transport="ipp-create-send",
            effective_options=effective,
        )

    try:
        response = submit_pdf(
            printer=job.printer,
            path=job.document_path,
            title=job.document_name,
            copies=copies,
            page_ranges=page_ranges,
            options=requested,
            progress=report_progress,
            receipt=record_receipt,
        )
        result, merged, effective = response[:3]
        # Monitoring runs while Send-Document is open. Do not overwrite newer
        # printing, paused, or terminal state when the upload finally returns.
        PrintJob.objects.filter(pk=job.pk).update(
            job_uri=response[3] if len(response) > 3 else "",
            options={"copies": copies, "page_ranges": page_ranges, **merged},
            effective_options=effective, transport="ipp-create-send", cups_job_id=result,
        )
        PrintJob.objects.filter(pk=job.pk, status="queued", last_checked_at__isnull=True).update(
            status_detail="Accepted by the printer queue.", error_message="",
        )
    except CupsError as exc:
        _record_submission_failure(job.pk, str(exc))
    except Exception:
        logger.exception("Unexpected failure submitting print job %s", job.pk)
        _record_submission_failure(job.pk, "An unexpected error occurred while submitting the document.")


def _record_submission_failure(job_id, message):
    # A printer can finish before the HTTP upload connection closes. Preserve
    # confirmed completion/cancellation, even if closing that connection fails.
    PrintJob.objects.filter(pk=job_id).exclude(status__in=("completed", "canceled")).update(
        status="error", error_message=message,
        status_detail="The document could not be submitted to the printer.",
        completed_at=timezone.now(),
    )


def refresh_print_job(job_id):
    """Refresh IPP state outside the web request, tolerating unavailable printers."""
    try:
        job = PrintJob.objects.select_related("printer").get(pk=job_id)
    except PrintJob.DoesNotExist:
        return
    if job.status in {"completed", "canceled", "error"} or not job.job_uri:
        return
    now = timezone.now()
    try:
        live = read_job_status(job)
        job.status = live["status"]
        job.status_detail = live["detail"]
        job.status_data = live["attributes"]
        if job.status == "processing" and not job.started_at:
            job.started_at = now
        if job.status in {"completed", "canceled", "error"} and not job.completed_at:
            job.completed_at = now
        job.last_checked_at = now
        job.save(update_fields=(
            "status", "status_detail", "status_data", "started_at", "completed_at",
            "last_checked_at",
        ))
    except CupsError as exc:
        detail = str(exc)
        if "client-error-not-found" in detail.lower():
            # Some printers discard completed job records quickly. CUPS already
            # accepted this job, so it is no longer queued even though its final
            # state cannot be recovered from the printer.
            job.status = "submitted"
            job.status_detail = "The printer accepted this job but no longer reports its status. Check the printer's job history for the final result."
        else:
            job.status_detail = detail
        job.last_checked_at = now
        job.save(update_fields=("status", "status_detail", "last_checked_at"))
    except Exception:
        logger.exception("Unexpected failure refreshing print job %s", job.pk)
        job.status_detail = "The printer status could not be refreshed."
        job.last_checked_at = now
        job.save(update_fields=("status_detail", "last_checked_at"))
