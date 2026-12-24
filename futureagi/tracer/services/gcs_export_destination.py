"""One-shot exports on Google Cloud Storage, in the installation's private bucket."""

from __future__ import annotations

from datetime import timedelta
from io import BytesIO
from typing import BinaryIO

import structlog

from tracer.services.export_destination import (
    DOWNLOAD_TTL_SECONDS,
    PRIVATE_EXPORT_PREFIX,
    ExportConfigurationError,
    ExportDestination,
)

logger = structlog.get_logger(__name__)

PART_SIZE = 10 * 1024 * 1024


def private_gcs_bucket() -> str | None:
    """PRIVATE_STORAGE_BUCKET, or None unless it is a bucket of its own.

    ``resolve_private_bucket`` is not used: it answers with the public upload
    bucket where ALLOW_INSECURE_GCS_SINGLE_BUCKET is on.
    """
    from tfc.utils.private_storage import configured_private_bucket, upload_bucket_name

    bucket = configured_private_bucket()
    if not bucket or bucket.lower() == upload_bucket_name().lower():
        return None
    return bucket


class GcsExportDestination(ExportDestination):
    """GCS takes no S3 bucket policy, so a deny on unsigned reads cannot be set
    here as it is on S3. Every export proves instead, on an empty object beside
    its own path, that the bucket refuses them before any row is uploaded.
    """

    def _bucket(self, path: str) -> str:
        # The bucket also holds agent code and knowledge base files: only
        # objects under the export prefix are ever written or signed.
        if not path.startswith(PRIVATE_EXPORT_PREFIX):
            raise ExportConfigurationError(
                "Create a new private export to download this job."
            )
        bucket = private_gcs_bucket()
        if bucket is None:
            raise ExportConfigurationError(
                "Configure a separate private storage bucket before exporting."
            )
        return bucket

    def _require_private(self, client, bucket: str, path: str) -> None:
        from model_hub.services.annotation_export_storage import verify_private_object

        probe = f"{path}.access-check"
        try:
            client.put_object(
                bucket_name=bucket, object_name=probe, data=BytesIO(b""), length=0
            )
            try:
                verify_private_object(bucket, probe)
            finally:
                self._remove(client, bucket, probe)
        except Exception as exc:  # noqa: BLE001 - sanitized: provider messages can name buckets or keys
            logger.warning(
                "private_export_storage_not_verified", error_class=type(exc).__name__
            )
            raise ExportConfigurationError(
                "Could not confirm that the export storage is private. Check that "
                "the private storage bucket accepts uploads and refuses public "
                "access, then retry."
            ) from None

    @staticmethod
    def _remove(client, bucket: str, path: str) -> None:
        try:
            client.remove_object(bucket, path)
        except Exception as exc:  # noqa: BLE001 - an empty object left behind must not fail the export
            logger.warning(
                "private_export_check_not_removed", error_class=type(exc).__name__
            )

    def write(self, path: str, content: bytes | BinaryIO) -> None:
        from tfc.utils.storage_client import get_storage_client

        bucket = self._bucket(path)
        client = get_storage_client()
        self._require_private(client, bucket, path)
        client.put_object(
            bucket_name=bucket,
            object_name=path,
            data=BytesIO(content) if isinstance(content, bytes) else content,
            length=-1,
            part_size=PART_SIZE,
            content_type=self._content_type(path),
        )

    @staticmethod
    def _content_type(path: str) -> str:
        if path.endswith(".gz"):
            return "application/gzip"
        return "text/csv" if path.endswith(".csv") else "application/vnd.apache.parquet"

    def url(self, path: str) -> str:
        from tfc.utils.storage_client import get_storage_client

        # Signed here, without a request to the storage. The link is the only way
        # to read the object from outside, and every status read makes a new one.
        return str(
            get_storage_client().presigned_get_object(
                self._bucket(path),
                path,
                expires=timedelta(seconds=DOWNLOAD_TTL_SECONDS),
            )
        )
