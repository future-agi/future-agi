"""One storage client over two stores, while uploads move from one to the other.

New files are written to the current store only. A file not copied yet is read
from the other store, and a delete removes the file from both, so a file a
customer deleted is not served again from its second copy. ``storage_client``
returns this client only when ``STORAGE_LEGACY_BACKEND`` is set.
"""

from __future__ import annotations

import heapq
from collections.abc import Iterable, Iterator
from itertools import islice
from typing import Any, BinaryIO, cast

import structlog
from minio import Minio
from minio.commonconfig import CopySource
from minio.datatypes import Object
from minio.deleteobjects import DeleteError, DeleteObject
from minio.error import MinioException, S3Error
from urllib3.exceptions import HTTPError

from tfc.utils.storage_config import LegacyStorageConfig

logger = structlog.get_logger(__name__)

_MISSING_FILE_CODES = frozenset({"NoSuchKey", "NoSuchObject"})
_MISSING_CODES = _MISSING_FILE_CODES | {"NoSuchBucket"}
# What a delete raises when the other store has no such bucket. Callers take
# NoSuchBucket for "nothing to delete"; here it means a wrong bucket name in
# STORAGE_LEGACY_BUCKETS, with the file still in the right one.
LEGACY_BUCKET_MISSING = "LegacyBucketMissing"
# A store that refuses, or that cannot be reached.
_STORE_ERRORS = (MinioException, HTTPError)
# The most keys one bulk delete request takes.
_DELETE_BATCH = 1000
_USER_METADATA_PREFIX = "x-amz-meta-"


def _is_missing(exc: S3Error) -> bool:
    return exc.code in _MISSING_CODES


def _user_metadata(stat: Object) -> dict[str, str | list[str] | tuple[str]] | None:
    """The metadata an uploader set, without the store's own response headers."""
    metadata: dict[str, str | list[str] | tuple[str]] = {
        name: value
        for name, value in (stat.metadata or {}).items()
        if name.lower().startswith(_USER_METADATA_PREFIX)
    }
    return metadata or None


class FallbackStorage:
    """The part of ``Minio`` that must know about both stores.

    Every other attribute is the current store's client's own. A call that
    names a ``version_id`` stays on the current store, since a version belongs
    to the store that made it.
    """

    def __init__(
        self, primary: Minio, legacy: Minio, config: LegacyStorageConfig
    ) -> None:
        self._primary = primary
        self._legacy = legacy
        self._config = config

    def __getattr__(self, name: str) -> Any:
        # Reached only for what this class does not define. Its own private
        # names must not be looked up on a half-built instance.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._primary, name)

    def _legacy_bucket(self, bucket_name: str) -> str | None:
        """The other store's bucket for ``bucket_name``, None when it is not moving."""
        return self._config.buckets.get(bucket_name)

    def _log_read(self, op: str, bucket_name: str, object_name: str) -> None:
        # The key can hold a customer's file name; its first folder cannot.
        folder, separator, _ = object_name.partition("/")
        logger.info(
            "storage_legacy_read",
            op=op,
            store=self._config.backend,
            bucket=bucket_name,
            prefix=folder if separator else "",
        )

    def _log_refusal(self, op: str, legacy_bucket: str, exc: Exception) -> None:
        logger.warning(
            "storage_legacy_refused",
            op=op,
            store=self._config.backend,
            bucket=legacy_bucket,
            code=getattr(exc, "code", None) or type(exc).__name__,
        )

    # --- Reads ------------------------------------------------------------------

    def _read(
        self,
        op: str,
        bucket_name: str,
        object_name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        try:
            return getattr(self._primary, op)(bucket_name, object_name, *args, **kwargs)
        except S3Error as exc:
            legacy_bucket = self._legacy_bucket(bucket_name)
            if (
                legacy_bucket is None
                or kwargs.get("version_id")
                or not _is_missing(exc)
            ):
                raise
            missing = exc
        try:
            result = getattr(self._legacy, op)(
                legacy_bucket, object_name, *args, **kwargs
            )
        except S3Error as exc:
            if exc.code not in _MISSING_FILE_CODES:
                self._log_refusal(op, legacy_bucket, exc)
            if _is_missing(exc):
                # In neither store: the current store's own answer.
                raise missing from None
            raise
        self._log_read(op, bucket_name, object_name)
        return result

    def get_object(
        self, bucket_name: str, object_name: str, *args: Any, **kwargs: Any
    ) -> Any:
        return self._read("get_object", bucket_name, object_name, args, kwargs)

    def stat_object(
        self, bucket_name: str, object_name: str, *args: Any, **kwargs: Any
    ) -> Any:
        return self._read("stat_object", bucket_name, object_name, args, kwargs)

    def fget_object(
        self, bucket_name: str, object_name: str, *args: Any, **kwargs: Any
    ) -> Any:
        return self._read("fget_object", bucket_name, object_name, args, kwargs)

    def presigned_get_object(
        self, bucket_name: str, object_name: str, *args: Any, **kwargs: Any
    ) -> str:
        """Sign against the store that holds the file."""
        legacy_bucket = self._legacy_bucket(bucket_name)
        if (
            legacy_bucket is not None
            and not kwargs.get("version_id")
            and self._only_in_legacy(bucket_name, legacy_bucket, object_name)
        ):
            self._log_read("presigned_get_object", bucket_name, object_name)
            return self._legacy.presigned_get_object(
                legacy_bucket, object_name, *args, **kwargs
            )
        return self._primary.presigned_get_object(
            bucket_name, object_name, *args, **kwargs
        )

    def _only_in_legacy(
        self, bucket_name: str, legacy_bucket: str, object_name: str
    ) -> bool:
        """Whether only the other store has the file.

        Signing alone contacts no store, so one that cannot be asked does not
        stop the link from being made: it is then signed for the current one.
        """
        try:
            self._primary.stat_object(bucket_name, object_name)
            return False
        except S3Error as exc:
            if not _is_missing(exc):
                return False
        except _STORE_ERRORS:
            return False
        try:
            self._legacy.stat_object(legacy_bucket, object_name)
        except _STORE_ERRORS:
            return False
        return True

    def list_objects(
        self, bucket_name: str, *args: Any, **kwargs: Any
    ) -> Iterator[Object]:
        """Files of both stores, each name once.

        A recursive listing is in key order, as one store's own is.
        """
        legacy_bucket = self._legacy_bucket(bucket_name)
        if legacy_bucket is None or kwargs.get("include_version"):
            return cast(
                Iterator[Object],
                self._primary.list_objects(bucket_name, *args, **kwargs),
            )
        return self._list_both(bucket_name, legacy_bucket, args, kwargs)

    def _list_both(
        self,
        bucket_name: str,
        legacy_bucket: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Iterator[Object]:
        missing: list[S3Error] = []

        def listed(client: Minio, bucket: str) -> Iterator[Object]:
            try:
                yield from client.list_objects(bucket, *args, **kwargs)
            except S3Error as exc:
                if not _is_missing(exc):
                    raise
                missing.append(exc)

        seen: set[str] = set()
        # On a name both have, the current store's entry comes first.
        for item in heapq.merge(
            listed(self._primary, bucket_name),
            listed(self._legacy, legacy_bucket),
            key=lambda item: item.object_name or "",
        ):
            name = item.object_name or ""
            if name not in seen:
                seen.add(name)
                yield item
        if len(missing) == 2:
            raise missing[0]

    # --- Writes -----------------------------------------------------------------

    def copy_object(
        self,
        bucket_name: str,
        object_name: str,
        source: CopySource,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Copy within the current store, or from the other when only it has the source.

        A store cannot copy from another by itself, so that case reads and
        writes the file. It carries over the content type and the uploader's
        metadata, and is done only for a plain copy of a whole file.
        """
        try:
            return self._primary.copy_object(
                bucket_name, object_name, source, *args, **kwargs
            )
        except S3Error as exc:
            legacy_bucket = self._legacy_bucket(source.bucket_name)
            if (
                legacy_bucket is None
                or args
                or kwargs
                or source != CopySource(source.bucket_name, source.object_name)
                or not _is_missing(exc)
            ):
                raise
            missing = exc
        try:
            stat = self._legacy.stat_object(legacy_bucket, source.object_name)
            response = self._legacy.get_object(legacy_bucket, source.object_name)
        except S3Error as exc:
            if _is_missing(exc):
                raise missing from None
            raise
        try:
            result = self._primary.put_object(
                bucket_name,
                object_name,
                cast(BinaryIO, response),
                stat.size or 0,
                content_type=stat.content_type or "application/octet-stream",
                metadata=_user_metadata(stat),
            )
        finally:
            response.close()
            response.release_conn()
        self._log_read("copy_object", source.bucket_name, source.object_name)
        return result

    # --- Deletes ----------------------------------------------------------------
    # Both stores are always asked, so a fault in one does not keep the file on
    # the other. The fault is still reported: a copy the other store kept is
    # listed and read until a later delete removes it.

    def _delete_failure(
        self, op: str, legacy_bucket: str, exc: MinioException | HTTPError
    ) -> MinioException | HTTPError | None:
        """What to report of the other store's answer, None when the file is not there."""
        if isinstance(exc, S3Error):
            if exc.code in _MISSING_FILE_CODES:
                return None
            if exc.code == "NoSuchBucket":
                exc = exc.copy(
                    LEGACY_BUCKET_MISSING, "a STORAGE_LEGACY_BUCKETS bucket is missing"
                )
        self._log_refusal(op, legacy_bucket, exc)
        return exc

    def remove_object(
        self, bucket_name: str, object_name: str, *args: Any, **kwargs: Any
    ) -> None:
        legacy_bucket = self._legacy_bucket(bucket_name)
        if legacy_bucket is None or args or kwargs.get("version_id"):
            self._primary.remove_object(bucket_name, object_name, *args, **kwargs)
            return
        failure = None
        try:
            self._legacy.remove_object(legacy_bucket, object_name)
        except _STORE_ERRORS as exc:
            failure = self._delete_failure("remove_object", legacy_bucket, exc)
        try:
            self._primary.remove_object(bucket_name, object_name, **kwargs)
        except S3Error as exc:
            # GCS reports a file that is not there; S3 does not.
            if exc.code not in _MISSING_FILE_CODES:
                raise
        if failure is not None:
            raise failure

    def remove_objects(
        self,
        bucket_name: str,
        delete_object_list: Iterable[DeleteObject],
        *args: Any,
        **kwargs: Any,
    ) -> Iterator[DeleteError]:
        """Remove the files on both stores, yielding each one that either kept."""
        legacy_bucket = self._legacy_bucket(bucket_name)
        if legacy_bucket is None or args or kwargs:
            return cast(
                Iterator[DeleteError],
                self._primary.remove_objects(
                    bucket_name, delete_object_list, *args, **kwargs
                ),
            )
        return self._remove_from_both(bucket_name, legacy_bucket, delete_object_list)

    def _remove_from_both(
        self,
        bucket_name: str,
        legacy_bucket: str,
        delete_object_list: Iterable[DeleteObject],
    ) -> Iterator[DeleteError]:
        remaining = iter(delete_object_list)
        while batch := list(islice(remaining, _DELETE_BATCH)):
            failure = None
            kept: list[DeleteError] = []
            try:
                kept = list(
                    self._legacy.remove_objects(
                        legacy_bucket,
                        [item for item in batch if item.version_id is None],
                    )
                )
            except _STORE_ERRORS as exc:
                failure = self._delete_failure("remove_objects", legacy_bucket, exc)
            reported: set[str | None] = set()
            for error in (*self._primary.remove_objects(bucket_name, batch), *kept):
                if error.code in _MISSING_FILE_CODES or error.name in reported:
                    continue
                if error.name is not None:
                    reported.add(error.name)
                yield error
            if failure is not None:
                raise failure
