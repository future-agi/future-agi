"""Where this installation stores private export files, and whether it can."""

from __future__ import annotations

from django.conf import settings

from tracer.services import export_destination
from tracer.services.gcs_export_destination import (
    GcsExportDestination,
    private_gcs_bucket,
)

EXPORT_STORAGE_UNAVAILABLE_CODE = "export_storage_unavailable"


def _on_gcs() -> bool:
    return str(settings.STORAGE_BACKEND).lower() == "gcs"


def private_export_storage_refusal() -> str | None:
    """Why this installation cannot store private exports, or None when it can.

    Reads settings only, so a request may ask before it creates a job. It is the
    condition that the destination applies when a job stores its file.
    """
    if settings.STORAGE_BACKEND in ("s3", "minio"):
        return None
    if _on_gcs():
        if private_gcs_bucket() is not None:
            return None
        return (
            "This installation cannot store private export files. Exports need a "
            "private storage bucket (PRIVATE_STORAGE_BUCKET) that is separate from "
            "the upload bucket."
        )
    return (
        "This installation cannot store private export files. "
        "Exports need S3, MinIO or Google Cloud Storage."
    )


def get_export_destination(job=None) -> export_destination.ExportDestination:
    """Where ``job`` stores its file. A job bound for the customer's own
    destination never touches this installation's storage."""
    if _on_gcs() and not (job is not None and job.destination):
        return GcsExportDestination()
    return export_destination.get_export_destination(job)
