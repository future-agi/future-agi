"""Whether this installation can store private export files."""

from __future__ import annotations

from django.conf import settings

EXPORT_STORAGE_UNAVAILABLE_CODE = "export_storage_unavailable"


def private_export_storage_refusal() -> str | None:
    """Why this installation cannot store private exports, or None when it can.

    Reads settings only, so a request may ask before it creates a job. It is the
    condition that ``StorageExportDestination`` applies when a job stores its file.
    """
    if settings.STORAGE_BACKEND in ("s3", "minio"):
        return None
    return (
        "This installation cannot store private export files. "
        "Exports need S3 or MinIO file storage."
    )
