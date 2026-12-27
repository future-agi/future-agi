"""Dedicated private object-storage facade with dual-read backfill fallback.

Private prefixes (agent code, harness archives, knowledge-base documents,
Falcon attachments, trial media, RL logs) belong in ``PRIVATE_STORAGE_BUCKET``
which never allows anonymous reads.

Bucket resolution rules:
- Explicit ``PRIVATE_STORAGE_BUCKET``: always used; rejected if equal to
  ``UPLOAD_BUCKET_NAME`` (case-insensitive).
- Unset on bundled MinIO (``STORAGE_BUNDLED=true``, ``STORAGE_BACKEND=minio``):
  defaults to ``futureagi-private`` (or ``<upload_bucket>-private`` if equal).
- Unset on external GCS (``STORAGE_BACKEND=gcs``): fails closed unless
  ``ALLOW_INSECURE_GCS_SINGLE_BUCKET=true`` (logs loud ERROR once per process).
- Unset on external S3/MinIO: 1-release deprecation fallback to
  ``UPLOAD_BUCKET_NAME`` with a loud ERROR log once per process.

During migration (``PRIVATE_STORAGE_LEGACY_FALLBACK=true``, the default), reads
check the private bucket first and fall back to ``UPLOAD_BUCKET_NAME`` on
missing-object errors while emitting ``private_storage_legacy_fallback``.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from tempfile import SpooledTemporaryFile
from typing import Any, BinaryIO, cast

import structlog
from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured
from minio import Minio
from minio.datatypes import Object
from minio.error import S3Error
from urllib3.response import BaseHTTPResponse

from tfc.utils import storage_client
from tfc.utils.storage_config import resolve_legacy_storage, rewrites_old_links

logger = structlog.get_logger(__name__)

DEFAULT_BUNDLED_PRIVATE_BUCKET = "futureagi-private"
BUCKETED_PRESIGN_EXPIRY = timedelta(minutes=75)
BUCKETED_PRESIGN_WINDOW = timedelta(minutes=15)

_MISSING_OBJECT_CODES = frozenset({"NoSuchKey", "NoSuchObject", "NoSuchBucket"})
_logged_warnings: set[str] = set()


class PrivateStorageConfigurationError(ImproperlyConfigured):
    """Raised when private object-storage configuration is unsafe or invalid."""


def reset_private_storage_state() -> None:
    """Clear process-level warning and bucket-check caches. Useful in tests."""
    _logged_warnings.clear()
    storage_client._ensured_private_buckets.clear()


def _bool_setting(name: str, default: bool) -> bool:
    if django_settings.configured and hasattr(django_settings, name):
        return bool(getattr(django_settings, name))
    raw_env = os.getenv(name)
    if raw_env is not None and raw_env.strip() != "":
        return raw_env.strip().lower() in ("1", "true", "yes", "on")
    return default


def _str_setting(name: str) -> str:
    if django_settings.configured and hasattr(django_settings, name):
        return str(getattr(django_settings, name) or "").strip()
    return os.getenv(name, "").strip()


def upload_bucket_name() -> str:
    """Return the configured public upload bucket name."""
    return _str_setting("UPLOAD_BUCKET_NAME")


def configured_private_bucket() -> str:
    """Return the explicitly configured PRIVATE_STORAGE_BUCKET, or empty string."""
    return _str_setting("PRIVATE_STORAGE_BUCKET")


def legacy_fallback_enabled() -> bool:
    """Whether reads/deletes/listings fall back to UPLOAD_BUCKET_NAME during migration."""
    return _bool_setting("PRIVATE_STORAGE_LEGACY_FALLBACK", True)


def _allow_insecure_gcs_single_bucket() -> bool:
    return _bool_setting("ALLOW_INSECURE_GCS_SINGLE_BUCKET", False)


def _key_prefix(key: str) -> str:
    head, sep, _ = key.partition("/")
    return f"{head}/" if sep else key


def _is_missing_object_error(exc: S3Error) -> bool:
    return getattr(exc, "code", None) in _MISSING_OBJECT_CODES


def _require_private_prefix(key: str) -> str:
    if not key.startswith(storage_client.PRIVATE_PREFIXES):
        raise ValueError(f"{key} is not under a private storage prefix")
    return key


def resolve_private_bucket(*, log_deprecation: bool = True) -> str:
    """Resolve the active bucket for private objects.

    Raises ``PrivateStorageConfigurationError`` when ``PRIVATE_STORAGE_BUCKET``
    matches ``UPLOAD_BUCKET_NAME`` or when ``STORAGE_BACKEND=gcs`` leaves
    ``PRIVATE_STORAGE_BUCKET`` unset without ``ALLOW_INSECURE_GCS_SINGLE_BUCKET=true``.
    """
    upload_bucket = upload_bucket_name()
    configured = configured_private_bucket()
    backend = storage_client.STORAGE_BACKEND
    bundled = storage_client.STORAGE_BUNDLED

    if configured:
        if upload_bucket and configured.lower() == upload_bucket.lower():
            raise PrivateStorageConfigurationError(
                "PRIVATE_STORAGE_BUCKET must differ from UPLOAD_BUCKET_NAME"
            )
        return configured

    if bundled and backend == "minio":
        default_bucket = DEFAULT_BUNDLED_PRIVATE_BUCKET
        if upload_bucket and default_bucket.lower() == upload_bucket.lower():
            default_bucket = f"{upload_bucket}-private"
        return default_bucket

    if backend == "gcs":
        if not _allow_insecure_gcs_single_bucket():
            raise PrivateStorageConfigurationError(
                "PRIVATE_STORAGE_BUCKET is required when STORAGE_BACKEND=gcs. "
                "GCS cannot deny allUsers by prefix on a public upload bucket; "
                "provision a private bucket with uniform bucket-level access and "
                "public access prevention, or set ALLOW_INSECURE_GCS_SINGLE_BUCKET=true "
                "only as a temporary break-glass override."
            )
        if log_deprecation and "gcs_insecure_single_bucket" not in _logged_warnings:
            _logged_warnings.add("gcs_insecure_single_bucket")
            logger.error(
                "private_storage_insecure_gcs_single_bucket",
                bucket=upload_bucket,
                detail=(
                    "ALLOW_INSECURE_GCS_SINGLE_BUCKET=true is active; private objects "
                    "are sharing the GCS upload bucket. Configure PRIVATE_STORAGE_BUCKET."
                ),
            )
        return upload_bucket

    if log_deprecation and "external_bucket_unset" not in _logged_warnings:
        _logged_warnings.add("external_bucket_unset")
        logger.error(
            "private_storage_bucket_unset_deprecated",
            backend=backend,
            bucket=upload_bucket,
            detail=(
                "PRIVATE_STORAGE_BUCKET is unset; falling back to UPLOAD_BUCKET_NAME "
                "for one release. Provision a dedicated private bucket and set "
                "PRIVATE_STORAGE_BUCKET."
            ),
        )
    return upload_bucket


def _should_fallback(private_bucket: str, upload_bucket: str) -> bool:
    return (
        legacy_fallback_enabled()
        and bool(upload_bucket)
        and private_bucket.lower() != upload_bucket.lower()
    )


def _log_legacy_fallback(op: str, key: str, upload_bucket: str) -> None:
    logger.warning(
        "private_storage_legacy_fallback",
        op=op,
        prefix=_key_prefix(key),
        bucket=upload_bucket,
    )


def put_private_object(
    key: str,
    data: BinaryIO | SpooledTemporaryFile[bytes],
    length: int,
    *,
    content_type: str = "application/octet-stream",
    metadata: dict[str, str | list[str] | tuple[str]] | None = None,
    part_size: int = 0,
    ensure: bool = True,
    validate_prefix: bool = True,
    client: Minio | None = None,
) -> str:
    """Write an object to the resolved private bucket and return the bucket name."""
    if validate_prefix:
        _require_private_prefix(key)
    bucket = resolve_private_bucket()
    upload_bucket = upload_bucket_name()
    storage = client if client is not None else storage_client.get_storage_client()
    if ensure:
        storage_client.ensure_private_bucket(
            storage, bucket, upload_bucket=upload_bucket
        )
    kwargs: dict[str, Any] = {
        "bucket_name": bucket,
        "object_name": key,
        "data": cast(BinaryIO, data),
        "length": length,
        "content_type": content_type,
    }
    if metadata is not None:
        kwargs["metadata"] = metadata
    if part_size:
        kwargs["part_size"] = part_size
    storage.put_object(**kwargs)
    return bucket


def get_private_object(key: str, *, client: Minio | None = None) -> BaseHTTPResponse:
    """Read an object from the private bucket with optional legacy upload-bucket fallback."""
    bucket = resolve_private_bucket()
    upload_bucket = upload_bucket_name()
    storage = client if client is not None else storage_client.get_storage_client()
    try:
        return storage.get_object(bucket, key)
    except S3Error as exc:
        if not (
            _is_missing_object_error(exc) and _should_fallback(bucket, upload_bucket)
        ):
            raise
        response = storage.get_object(upload_bucket, key)
        _log_legacy_fallback("get_object", key, upload_bucket)
        return response


def stat_private_object(key: str, *, client: Minio | None = None) -> Object:
    """Stat an object in the private bucket with optional legacy upload-bucket fallback."""
    bucket = resolve_private_bucket()
    upload_bucket = upload_bucket_name()
    storage = client if client is not None else storage_client.get_storage_client()
    try:
        return storage.stat_object(bucket, key)
    except S3Error as exc:
        if not (
            _is_missing_object_error(exc) and _should_fallback(bucket, upload_bucket)
        ):
            raise
        stat = storage.stat_object(upload_bucket, key)
        _log_legacy_fallback("stat_object", key, upload_bucket)
        return stat


def fget_private_object(
    key: str, file_path: str, *, client: Minio | None = None
) -> None:
    """Download an object to ``file_path`` from the private bucket with legacy fallback."""
    bucket = resolve_private_bucket()
    upload_bucket = upload_bucket_name()
    storage = client if client is not None else storage_client.get_storage_client()
    try:
        storage.fget_object(bucket, key, file_path)
    except S3Error as exc:
        if not (
            _is_missing_object_error(exc) and _should_fallback(bucket, upload_bucket)
        ):
            raise
        storage.fget_object(upload_bucket, key, file_path)
        _log_legacy_fallback("fget_object", key, upload_bucket)


def remove_private_object(key: str, *, client: Minio | None = None) -> None:
    """Remove an object from the private bucket (and legacy bucket while fallback is on)."""
    bucket = resolve_private_bucket()
    upload_bucket = upload_bucket_name()
    storage = client if client is not None else storage_client.get_storage_client()
    primary_missing: S3Error | None = None
    try:
        storage.remove_object(bucket, key)
    except S3Error as exc:
        if not _is_missing_object_error(exc):
            raise
        primary_missing = exc

    if _should_fallback(bucket, upload_bucket):
        try:
            storage.remove_object(upload_bucket, key)
        except S3Error as exc:
            if not _is_missing_object_error(exc):
                raise
    elif primary_missing is not None:
        raise primary_missing


def list_private_objects(
    prefix: str, *, recursive: bool = True, client: Minio | None = None
) -> Iterator[Object]:
    """Yield objects under ``prefix`` from the private bucket, unioned with legacy fallback."""
    bucket = resolve_private_bucket()
    upload_bucket = upload_bucket_name()
    storage = client if client is not None else storage_client.get_storage_client()
    seen: set[str] = set()
    try:
        for obj in storage.list_objects(bucket, prefix=prefix, recursive=recursive):
            name = getattr(obj, "object_name", None)
            if name:
                seen.add(name)
            yield obj
    except S3Error as exc:
        if not (
            getattr(exc, "code", None) == "NoSuchBucket"
            and _should_fallback(bucket, upload_bucket)
        ):
            raise

    if _should_fallback(bucket, upload_bucket):
        logged_fallback = False
        try:
            for obj in storage.list_objects(
                upload_bucket, prefix=prefix, recursive=recursive
            ):
                name = getattr(obj, "object_name", None)
                if name and name in seen:
                    continue
                if name:
                    seen.add(name)
                if not logged_fallback:
                    _log_legacy_fallback("list_objects", prefix, upload_bucket)
                    logged_fallback = True
                yield obj
        except S3Error as exc:
            if getattr(exc, "code", None) != "NoSuchBucket":
                raise


def _floor_utc_window(now: datetime | None, window: timedelta) -> datetime:
    window_seconds = int(window.total_seconds())
    if window_seconds <= 0:
        raise ValueError("Presigned URL bucket window must be positive")
    ts = now if now is not None else datetime.now(UTC)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    else:
        ts = ts.astimezone(UTC)
    floored = (int(ts.timestamp()) // window_seconds) * window_seconds
    return datetime.fromtimestamp(floored, tz=UTC)


def get_bucketed_presigned_url(
    bucket_name: str,
    object_key: str,
    *,
    expires: timedelta = BUCKETED_PRESIGN_EXPIRY,
    bucket_window: timedelta = BUCKETED_PRESIGN_WINDOW,
    response_headers: dict[str, str | list[str] | tuple[str]] | None = None,
    now: datetime | None = None,
    presigner: Callable[..., str] | None = None,
) -> str:
    """Mint a deterministic presigned URL floored to a UTC time window for browser caching."""
    request_date = _floor_utc_window(now, bucket_window)
    signer = (
        presigner if presigner is not None else storage_client.get_presigned_object_url
    )
    kwargs: dict[str, Any] = {"expires": expires, "request_date": request_date}
    if response_headers:
        kwargs["response_headers"] = response_headers
    return signer(bucket_name, object_key, **kwargs)


def resolve_private_bucket_for_read(
    key: str, *, client: Minio | None = None, op: str = "presign"
) -> str:
    """Return the bucket holding ``key``, probing the private bucket when fallback is active."""
    bucket = resolve_private_bucket()
    upload_bucket = upload_bucket_name()
    if not _should_fallback(bucket, upload_bucket):
        return bucket
    storage = client if client is not None else storage_client.get_storage_client()
    try:
        storage.stat_object(bucket, key)
        return bucket
    except S3Error as exc:
        if not _is_missing_object_error(exc):
            raise
    try:
        storage.stat_object(upload_bucket, key)
    except S3Error as exc:
        if _is_missing_object_error(exc):
            return bucket
        raise
    _log_legacy_fallback(op, key, upload_bucket)
    return upload_bucket


def presign_private_object(
    key: str,
    *,
    expires: timedelta = storage_client.DEFAULT_PRESIGN_EXPIRY,
    bucket_window: timedelta | None = None,
    response_headers: dict[str, str | list[str] | tuple[str]] | None = None,
    now: datetime | None = None,
    client: Minio | None = None,
    presigner: Callable[..., str] | None = None,
    validate_prefix: bool = True,
) -> str:
    """Mint a signed read URL for a private object, honouring dual-read fallback."""
    if validate_prefix:
        _require_private_prefix(key)
    bucket = resolve_private_bucket_for_read(key, client=client, op="presign")
    if bucket_window is not None:
        return get_bucketed_presigned_url(
            bucket,
            key,
            expires=expires,
            bucket_window=bucket_window,
            response_headers=response_headers,
            now=now,
            presigner=presigner,
        )
    signer = (
        presigner if presigner is not None else storage_client.get_presigned_object_url
    )
    kwargs: dict[str, Any] = {"expires": expires}
    if response_headers:
        kwargs["response_headers"] = response_headers
    return signer(bucket, key, **kwargs)


def check_private_storage_on_startup() -> None:
    """Validate private-storage config and ensure bundled private bucket on startup.

    Enforces fail-closed GCS configuration when ``PRIVATE_STORAGE_BUCKET`` is
    unset, emits the deprecation error once on external S3/MinIO when unset,
    and ensures the bundled MinIO private bucket exists with no anonymous access.
    While uploads are on two stores, a STORAGE_LEGACY_* setting that cannot be
    used, or that leaves out one of the two upload buckets, stops the start:
    its files on the second store would otherwise go unread and undeleted. So
    does a STORAGE_REWRITE_OLD_LINKS that cannot be used.
    """
    rewrites_old_links(storage_client.STORAGE_BACKEND)
    legacy = resolve_legacy_storage(storage_client.STORAGE_BACKEND)
    bucket = resolve_private_bucket(log_deprecation=True)
    if legacy and not {bucket, upload_bucket_name()} <= legacy.buckets.keys():
        raise PrivateStorageConfigurationError(
            "STORAGE_LEGACY_BUCKETS must name UPLOAD_BUCKET_NAME and "
            "PRIVATE_STORAGE_BUCKET on the left of a pair"
        )
    if storage_client.STORAGE_BUNDLED and storage_client.STORAGE_BACKEND == "minio":
        storage_client.ensure_bundled_private_bucket_on_startup(bucket)
