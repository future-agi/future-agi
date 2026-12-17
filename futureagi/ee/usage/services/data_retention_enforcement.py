"""Enforcement of organization retention windows for eval results and simulation recordings.

Reads each organization's saved ``OrganizationRetentionPolicy`` rows for
``eval_results`` and ``simulation_recordings`` (honoring matured pending
shortenings and plan ceilings) and purges or scrubs expired records in bounded
batches.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import structlog
from django.db.models import Q
from django.utils import timezone

from ee.usage.models.retention_policy import (
    OrganizationRetentionPolicy,
    RetentionDataTypeChoices,
)
from ee.usage.services.retention_policy import (
    get_effective_retention_days,
    scrub_expired_recording_urls,
)

logger = structlog.get_logger(__name__)

_EVAL_BATCH_SIZE = 2000
_RECORDING_BATCH_SIZE = 500


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _effective_days_for_policy_row(
    row: OrganizationRetentionPolicy, *, now: datetime
) -> int | None:
    effective = _positive_int(
        get_effective_retention_days(str(row.organization_id), str(row.data_type))
    )
    if effective is not None:
        return effective
    if (
        row.pending_days is not None
        and row.pending_effective_at is not None
        and row.pending_effective_at <= now
    ):
        return _positive_int(row.pending_days)
    return _positive_int(row.retention_days)


def active_retention_days_by_org(
    data_type: str, *, now: datetime | None = None
) -> dict[str, int]:
    """Return ``{org_id: retention_days}`` for orgs with an active policy row."""
    current_time = now or timezone.now()
    rows = OrganizationRetentionPolicy.objects.filter(
        data_type=data_type,
        deleted=False,
    ).only(
        "organization_id",
        "data_type",
        "retention_days",
        "pending_days",
        "pending_effective_at",
    )
    windows: dict[str, int] = {}
    for row in rows:
        days = _effective_days_for_policy_row(row, now=current_time)
        if days is not None:
            windows[str(row.organization_id)] = days
    return windows


def purge_expired_eval_results(
    *,
    now: datetime | None = None,
    batch_size: int = _EVAL_BATCH_SIZE,
) -> dict[str, dict[str, int]]:
    """Soft-delete expired eval result rows per org ``eval_results`` retention policy."""
    from tracer.models.observation_span import EvalLogger
    from tracer.services.eval_tasks.entries import soft_delete_eval_results

    current_time = now or timezone.now()
    windows = active_retention_days_by_org(
        RetentionDataTypeChoices.EVAL_RESULTS, now=current_time
    )
    manager = getattr(EvalLogger, "no_workspace_objects", None) or EvalLogger.objects
    summary: dict[str, dict[str, int]] = {}

    for org_id, days in sorted(windows.items()):
        cutoff = current_time - timedelta(days=days)
        org_filter = (
            Q(trace__project__organization_id=org_id)
            | Q(observation_span__trace__project__organization_id=org_id)
            | Q(trace_session__project__organization_id=org_id)
            | Q(custom_eval_config__project__organization_id=org_id)
        )
        expired_qs = manager.filter(org_filter, deleted=False, created_at__lt=cutoff)
        deleted_total = 0
        while True:
            batch_ids = list(
                expired_qs.order_by("id").values_list("id", flat=True)[:batch_size]
            )
            if not batch_ids:
                break
            deleted_total += int(
                soft_delete_eval_results(
                    manager.filter(id__in=batch_ids, deleted=False)
                )
            )
            if len(batch_ids) < batch_size:
                break
        summary[org_id] = {"eval_results": deleted_total}

    return summary


def storage_target_from_recording_url(
    url: str, *, upload_bucket: str | None = None
) -> tuple[str, str] | None:
    """Extract ``(bucket, object_key)`` if ``url`` points at the managed upload bucket."""
    if not isinstance(url, str) or not url.strip():
        return None
    if upload_bucket is None:
        from tfc.settings.settings import UPLOAD_BUCKET_NAME

        upload_bucket = UPLOAD_BUCKET_NAME
    if not upload_bucket:
        return None

    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme in {"s3", "gs"}:
        bucket = parsed.netloc
        key = parsed.path.lstrip("/")
        if bucket == upload_bucket and key:
            return bucket, key
        return None

    if scheme in {"http", "https"}:
        path = parsed.path.lstrip("/")
        prefix = f"{upload_bucket}/"
        if path.startswith(prefix):
            key = path[len(prefix) :]
            if key:
                return upload_bucket, key
        if parsed.netloc.startswith(f"{upload_bucket}.") and path:
            return upload_bucket, path
    return None


def delete_managed_recording_object(url: str) -> None:
    """Delete a managed storage object backing ``url`` when it lives in our bucket."""
    target = storage_target_from_recording_url(url)
    if target is None:
        return
    bucket, key = target
    try:
        from minio.error import S3Error
    except ImportError:
        S3Error = None  # type: ignore[assignment]

    from tfc.utils.storage_client import get_storage_client

    try:
        get_storage_client().remove_object(bucket, key)
    except Exception as exc:  # noqa: BLE001 - best-effort object cleanup
        if (
            S3Error is not None
            and isinstance(exc, S3Error)
            and exc.code in {"NoSuchKey", "NoSuchBucket"}
        ):
            return
        logger.warning(
            "recording_retention_object_delete_failed",
            bucket=bucket,
            object_key=key,
            error=str(exc),
        )


def _has_recording_url_q() -> Q:
    return (Q(recording_url__isnull=False) & ~Q(recording_url="")) | (
        Q(stereo_recording_url__isnull=False) & ~Q(stereo_recording_url="")
    )


def purge_expired_simulation_recordings(
    *,
    now: datetime | None = None,
    batch_size: int = _RECORDING_BATCH_SIZE,
    delete_object_fn: Callable[[str], Any] | None = None,
) -> dict[str, dict[str, int]]:
    """Delete stored audio and scrub expired simulation recording URLs per org policy."""
    from simulate.models.test_execution import CallExecution, CallExecutionSnapshot

    current_time = now or timezone.now()
    windows = active_retention_days_by_org(
        RetentionDataTypeChoices.SIMULATION_RECORDINGS, now=current_time
    )
    delete_fn = delete_object_fn or delete_managed_recording_object
    call_manager = (
        getattr(CallExecution, "no_workspace_objects", None) or CallExecution.objects
    )
    snapshot_manager = (
        getattr(CallExecutionSnapshot, "no_workspace_objects", None)
        or CallExecutionSnapshot.objects
    )
    summary: dict[str, dict[str, int]] = {}

    for org_id, days in sorted(windows.items()):
        cutoff = current_time - timedelta(days=days)
        scrubbed_total = 0
        deleted_objects_total = 0

        call_qs = call_manager.filter(
            _has_recording_url_q(),
            test_execution__run_test__organization_id=org_id,
            created_at__lt=cutoff,
        ).order_by("id")
        while True:
            batch = list(call_qs[:batch_size])
            if not batch:
                break
            res = scrub_expired_recording_urls(batch, delete_object_fn=delete_fn)
            scrubbed_total += int(res["scrubbed_rows"])
            deleted_objects_total += int(res["deleted_objects"])
            call_ids = [row.id for row in batch]
            call_manager.filter(id__in=call_ids, recording_available=True).update(
                recording_available=False
            )
            if len(batch) < batch_size:
                break

        snapshot_qs = snapshot_manager.filter(
            _has_recording_url_q(),
            call_execution__test_execution__run_test__organization_id=org_id,
            created_at__lt=cutoff,
        ).order_by("id")
        while True:
            batch = list(snapshot_qs[:batch_size])
            if not batch:
                break
            res = scrub_expired_recording_urls(batch, delete_object_fn=delete_fn)
            scrubbed_total += int(res["scrubbed_rows"])
            deleted_objects_total += int(res["deleted_objects"])
            if len(batch) < batch_size:
                break

        summary[org_id] = {
            "scrubbed_rows": scrubbed_total,
            "deleted_objects": deleted_objects_total,
        }

    return summary


def enforce_org_data_retention(
    *,
    now: datetime | None = None,
    delete_object_fn: Callable[[str], Any] | None = None,
) -> dict[str, dict[str, dict[str, int]]]:
    """Run org-policy retention enforcement for eval results and simulation recordings."""
    current_time = now or timezone.now()
    return {
        "eval_results": purge_expired_eval_results(now=current_time),
        "simulation_recordings": purge_expired_simulation_recordings(
            now=current_time,
            delete_object_fn=delete_object_fn,
        ),
    }
