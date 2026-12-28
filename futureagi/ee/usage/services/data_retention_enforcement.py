"""Enforcement of organization retention windows for eval results and simulation recordings.

Runs on every install. Data expires by the windows organizations chose (their
saved ``OrganizationRetentionPolicy`` rows, honoring matured pending
shortenings), exactly as saved. Windows that come from the billing plan expire
nothing unless ``plan_windows_enforced`` (Cloud with
``RETENTION_ENFORCE_PLAN_WINDOWS`` on), and never delete a recording.

Expired eval results are marked deleted; their rows stay. For recordings the
stored audio is deleted and its link cleared. Both run in bounded batches.

On Cloud the separate ``retention-soft-delete`` job of ``ee.cloud`` marks rows
past the plan's window deleted, whatever that setting is.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timedelta
from functools import partial
from typing import Any
from urllib.parse import urlparse

import structlog
from django.db.models import Q
from django.utils import timezone

from ee.usage.models.retention_policy import (
    OrganizationRetentionPolicy,
    RetentionDataTypeChoices,
)
from ee.usage.models.usage import PlanEntitlement
from ee.usage.services.retention_policy import (
    USER_CHOSEN_RECORDINGS_FEATURE,
    RecordingStorageDeleteError,
    _days_are_in_force,
    _runs_cloud,
    chosen_cloud_recordings_days,
    effective_chosen_policy_days,
    get_effective_retention_days,
    plan_windows_enforced,
    resolve_entitlement_retention_days,
    saved_retention_is_enforced,
    scrub_expired_recording_urls,
)
from tfc.retention_switch import (
    Expired,
    count_expired,
    log_would_delete,
    retention_deletes,
    within_limit,
)

logger = structlog.get_logger(__name__)

_EVAL_BATCH_SIZE = 2000
_RECORDING_BATCH_SIZE = 500
_ALK_RECORDING_PREFIX = "alk-sim/recordings"
_HOSTED_HARNESS_RECORDING_PREFIX = "alk-harness"
_CALL_RECORDING_PREFIX = "call-recordings"
_ENCODED_SEPARATORS = ("%2f", "%5c", "%2e")


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _effective_days_for_policy_row(
    row: OrganizationRetentionPolicy, *, now: datetime, plan_windows: bool
) -> int | None:
    """The row's window: as saved, or clamped to the plan with ``plan_windows``.

    A row that is not in force (saved on Cloud before v1.68.2 without
    ``days_saved_at``) returns ``None``. A failed plan lookup raises, so a
    saved window is never cut to a guessed plan.
    """
    if not _days_are_in_force(row):
        return None
    if plan_windows:
        effective = _positive_int(
            get_effective_retention_days(
                str(row.organization_id), str(row.data_type), strict=True
            )
        )
        if effective is not None:
            return effective
    return effective_chosen_policy_days(
        row, now=now, strict=True, is_cloud=_runs_cloud()
    )


_RETENTION_ENTITLEMENT_FEATURES: dict[str, str] = {
    RetentionDataTypeChoices.TRACES: "retention_traces_days",
    RetentionDataTypeChoices.GATEWAY_LOGS: "retention_gateway_logs_days",
    RetentionDataTypeChoices.EVAL_RESULTS: "retention_eval_results_days",
    RetentionDataTypeChoices.SIMULATION_RECORDINGS: "retention_sim_recordings_days",
    "sim_recordings": "retention_sim_recordings_days",
}


class RetentionLookupError(Exception):
    """At least one organization failed: its days could not be read, and nothing of it
    was deleted, or its deletion broke off. Every other organization was handled."""


def _note_failed_lookup(failed: set[str] | None, org_id: str, data_type: str) -> None:
    """Call from an ``except``: the organization is left alone this time. Raises the
    error again when nobody collects the failed ones."""
    if failed is None:
        raise
    failed.add(org_id)
    logger.exception("retention_lookup_failed", org_id=org_id, data_type=data_type)


def _each_org(
    windows: Mapping[str, int],
    failed: set[str],
    data_type: str,
    delete: Callable[[str, int], dict[str, int]],
    count: Callable[[str, int], Expired],
) -> dict[str, dict[str, int]]:
    """``delete(org_id, days)`` for each organization. One that fails is added to
    ``failed``, and the next night takes up what is left of it. While
    ``retention_deletes`` says no, ``count`` is logged instead, and nothing is returned.
    """
    summary: dict[str, dict[str, int]] = {}
    deletes = retention_deletes()
    for org_id, days in sorted(windows.items()):
        try:
            if deletes:
                summary[org_id] = delete(org_id, days)
            else:
                log_would_delete(count(org_id, days))
        except Exception:  # noqa: BLE001 - one org must not stop the others
            logger.exception(
                "retention_deletion_failed", org_id=org_id, data_type=data_type
            )
            failed.add(org_id)
    return summary


def _raise_if_failed(failed: set[str]) -> None:
    if failed:
        raise RetentionLookupError(f"Retention failed for {len(failed)} org(s)")


def plan_entitlement_retention_days_by_org(
    data_type: str, *, failed: set[str] | None = None
) -> dict[str, int]:
    """Return ``{org_id: days}`` for orgs whose Cloud ``PlanEntitlement`` rows set a retention window.

    One authoritative window per org via ``resolve_entitlement_retention_days``.
    Empty unless ``plan_windows_enforced``. An org whose lookup fails is added to
    ``failed``; without that set the error is raised.
    """
    feature_key = _RETENTION_ENTITLEMENT_FEATURES.get(data_type)
    if not feature_key or not plan_windows_enforced():
        return {}
    rows_by_org: dict[str, list[tuple[str, int | None]]] = {}
    for raw_org_id, plan, value_int in (
        PlanEntitlement.objects.filter(
            feature=feature_key,
            organization_id__isnull=False,
            deleted=False,
        )
        .order_by("-created_at")
        .values_list("organization_id", "plan", "value_int")
    ):
        rows_by_org.setdefault(str(raw_org_id), []).append((plan, value_int))
    windows: dict[str, int] = {}
    for org_id, org_rows in rows_by_org.items():
        try:
            days = resolve_entitlement_retention_days(
                org_id, data_type, override_rows=org_rows
            )
        except Exception:  # noqa: BLE001 - one org must not stop the others
            _note_failed_lookup(failed, org_id, data_type)
            continue
        if days is not None:
            windows[org_id] = days
    return windows


def active_retention_days_by_org(
    data_type: str,
    *,
    now: datetime | None = None,
    chosen_only: bool = False,
    failed: set[str] | None = None,
) -> dict[str, int]:
    """Return ``{org_id: retention_days}`` of the windows to enforce.

    The saved policies as chosen, and empty where this install does not enforce
    saved windows. While ``plan_windows_enforced``, and unless ``chosen_only``,
    plan windows count too and clamp the saved ones. An org with a source that
    cannot be read is added to ``failed`` and has no window at all; without that
    set the error is raised.
    """
    if not saved_retention_is_enforced():
        return {}
    current_time = now or timezone.now()
    plan_windows = not chosen_only and plan_windows_enforced()
    windows: dict[str, int] = (
        plan_entitlement_retention_days_by_org(data_type, failed=failed)
        if plan_windows
        else {}
    )
    rows = OrganizationRetentionPolicy.objects.filter(
        data_type=data_type,
        deleted=False,
    ).only(
        "organization_id",
        "data_type",
        "retention_days",
        "pending_days",
        "pending_effective_at",
        "days_saved_at",
    )
    for row in rows:
        org_id = str(row.organization_id)
        try:
            days = _effective_days_for_policy_row(
                row, now=current_time, plan_windows=plan_windows
            )
        except Exception:  # noqa: BLE001 - one org must not stop the others
            _note_failed_lookup(failed, org_id, data_type)
            continue
        if days is not None:
            prev = windows.get(org_id)
            windows[org_id] = days if prev is None else min(prev, days)
    if (
        data_type == RetentionDataTypeChoices.SIMULATION_RECORDINGS
        and _runs_cloud()
    ):
        cloud_org_ids = (
            PlanEntitlement.objects.filter(
                plan="custom",
                deleted=False,
                organization_id__isnull=False,
                feature=USER_CHOSEN_RECORDINGS_FEATURE,
                value_int=1,
            )
            .values_list("organization_id", flat=True)
            .distinct()
        )
        for raw_org_id in cloud_org_ids:
            org_id = str(raw_org_id)
            try:
                cloud_days = chosen_cloud_recordings_days(
                    org_id, now=current_time, is_cloud=True
                )
            except Exception:  # noqa: BLE001 - one org must not stop the others
                _note_failed_lookup(failed, org_id, data_type)
                continue
            if cloud_days is not None:
                prev = windows.get(org_id)
                windows[org_id] = (
                    cloud_days if prev is None else min(prev, cloud_days)
                )
    return {
        org_id: days for org_id, days in windows.items() if org_id not in (failed or ())
    }


def _expired_eval_results(org_id: str, cutoff: datetime) -> Q:
    return (
        Q(trace__project__organization_id=org_id)
        | Q(observation_span__trace__project__organization_id=org_id)
        | Q(trace_session__project__organization_id=org_id)
        | Q(custom_eval_config__project__organization_id=org_id)
    ) & Q(created_at__lt=cutoff)


def _count_expired_eval_results(org_id: str, days: int, *, now: datetime) -> Expired:
    from tracer.models.observation_span import EvalLogger

    condition = _expired_eval_results(org_id, now - timedelta(days=days))
    return Expired(
        org_id,
        "eval_results",
        days,
        **count_expired(EvalLogger, condition, "created_at"),
    )


def purge_expired_eval_results(
    *,
    now: datetime | None = None,
    batch_size: int = _EVAL_BATCH_SIZE,
) -> dict[str, dict[str, int]]:
    """Mark eval results past each org's ``eval_results`` window deleted."""
    from tracer.models.observation_span import EvalLogger
    from tracer.services.eval_tasks.entries import soft_delete_eval_results

    current_time = now or timezone.now()
    failed: set[str] = set()
    windows = active_retention_days_by_org(
        RetentionDataTypeChoices.EVAL_RESULTS, now=current_time, failed=failed
    )
    manager = getattr(EvalLogger, "no_workspace_objects", None) or EvalLogger.objects

    def delete(org_id: str, days: int) -> dict[str, int]:
        cutoff = current_time - timedelta(days=days)
        expired_qs = manager.filter(
            _expired_eval_results(org_id, cutoff), deleted=False
        )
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
        return {"eval_results": deleted_total}

    summary = _each_org(
        windows,
        failed,
        RetentionDataTypeChoices.EVAL_RESULTS,
        delete,
        partial(_count_expired_eval_results, now=current_time),
    )
    _raise_if_failed(failed)
    return summary


def _is_safe_object_key(key: str) -> bool:
    if not isinstance(key, str) or not key or key != key.strip():
        return False
    if "?" in key or "\\" in key:
        return False
    lowered = key.lower()
    if any(code in lowered for code in _ENCODED_SEPARATORS):
        return False
    parts = key.split("/")
    return not any(part in ("", ".", "..") for part in parts)


def _clean_id_segment(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text or "/" in text or "\\" in text or text in (".", ".."):
        return None
    return text


def _recorded_alk_artifact_keys(
    call_metadata: Mapping[str, Any] | None,
) -> set[str]:
    if not isinstance(call_metadata, Mapping):
        return set()
    artifacts = call_metadata.get("alk_recording_artifacts")
    if not isinstance(artifacts, Mapping):
        return set()
    prefix = f"{_ALK_RECORDING_PREFIX}/"
    keys: set[str] = set()
    for entry in artifacts.values():
        if not isinstance(entry, Mapping):
            continue
        artifact_key = entry.get("object_key")
        if (
            isinstance(artifact_key, str)
            and artifact_key.startswith(prefix)
            and _is_safe_object_key(artifact_key)
        ):
            keys.add(artifact_key)
    return keys


def _extract_call_context(
    call: Any = None,
    *,
    org_id: str | None = None,
    call_id: str | None = None,
    call_metadata: Mapping[str, Any] | None = None,
) -> tuple[str | None, str | None, Mapping[str, Any] | None]:
    resolved_org = _clean_id_segment(org_id)
    resolved_call = _clean_id_segment(call_id)
    resolved_meta = call_metadata if isinstance(call_metadata, Mapping) else None
    if call is not None:
        if resolved_org is None:
            resolved_org = _clean_id_segment(getattr(call, "organization_id", None))
        if resolved_call is None:
            parent_id = getattr(call, "call_execution_id", None)
            raw_id = parent_id if parent_id is not None else getattr(call, "id", None)
            resolved_call = _clean_id_segment(raw_id)
        if resolved_meta is None:
            meta = getattr(call, "call_metadata", None)
            if not isinstance(meta, Mapping):
                parent = getattr(call, "call_execution", None)
                parent_meta = (
                    getattr(parent, "call_metadata", None)
                    if parent is not None
                    else None
                )
                if isinstance(parent_meta, Mapping):
                    meta = parent_meta
            if isinstance(meta, Mapping):
                resolved_meta = meta
    return resolved_org, resolved_call, resolved_meta


def is_owned_recording_object_key(
    object_key: str,
    *,
    org_id: str | None = None,
    call_id: str | None = None,
    call_metadata: Mapping[str, Any] | None = None,
    call: Any = None,
) -> bool:
    """Return True only when ``object_key`` belongs to a platform-written recording for this call/org."""
    if not _is_safe_object_key(object_key):
        return False
    resolved_org, resolved_call, resolved_meta = _extract_call_context(
        call,
        org_id=org_id,
        call_id=call_id,
        call_metadata=call_metadata,
    )
    if resolved_org and resolved_call:
        if object_key.startswith(
            f"{_ALK_RECORDING_PREFIX}/{resolved_org}/{resolved_call}/"
        ):
            return True
        if object_key.startswith(
            f"{_CALL_RECORDING_PREFIX}/{resolved_org}/{resolved_call}/"
        ):
            return True
        # A rehosted provider recording: the second segment is the project, the
        # org or a placeholder, so the call's own id ties the file to this call.
        parts = object_key.split("/")
        if (
            len(parts) == 5
            and parts[0] == _CALL_RECORDING_PREFIX
            and parts[3] == resolved_call
        ):
            return True
    if resolved_org and object_key.startswith(
        f"{_HOSTED_HARNESS_RECORDING_PREFIX}/{resolved_org}/"
    ):
        if len(object_key.split("/")) >= 4:
            return True
    # A recording stored without the org's id names the call it was uploaded for.
    return (
        resolved_call is not None
        and object_key.startswith(f"{_ALK_RECORDING_PREFIX}/{resolved_call}/")
        and object_key in _recorded_alk_artifact_keys(resolved_meta)
    )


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

    cleaned = url.strip()
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme in {"s3", "gs"}:
        if parsed.username is not None or parsed.password is not None:
            return None
        if parsed.query or parsed.fragment:
            return None
        bucket = parsed.netloc
        key = parsed.path.lstrip("/")
        if bucket == upload_bucket and _is_safe_object_key(key):
            return bucket, key
        return None

    if scheme in {"http", "https"}:
        from tfc.utils.storage_client import extract_object_key

        http_key = extract_object_key(cleaned, upload_bucket)
        if http_key and _is_safe_object_key(http_key):
            return upload_bucket, http_key
    return None


def is_own_bucket_recording_url(url: str) -> bool:
    """Whether ``url`` points into our upload bucket, even in a shape whose
    object key we refuse to read. With no bucket configured any URL may be ours."""
    from tfc.settings.settings import UPLOAD_BUCKET_NAME
    from tfc.utils.storage_client import on_own_storage_host

    if not UPLOAD_BUCKET_NAME:
        return True
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if (parsed.scheme or "").lower() in {"s3", "gs"}:
        return parsed.netloc.rpartition("@")[2] == UPLOAD_BUCKET_NAME
    return on_own_storage_host(cleaned, UPLOAD_BUCKET_NAME)


def delete_managed_recording_object(
    url: str,
    *,
    org_id: str | None = None,
    call_id: str | None = None,
    call_metadata: Mapping[str, Any] | None = None,
    call: Any = None,
    upload_bucket: str | None = None,
) -> bool:
    """Delete a managed storage object backing ``url`` only if owned by this call/org.

    True when the object is gone, also when it was gone already. False when it was
    not removed: ``url`` names no object of ours, or one we refuse as not owned.
    """
    target = storage_target_from_recording_url(url, upload_bucket=upload_bucket)
    if target is None:
        return False
    bucket, key = target
    if not is_owned_recording_object_key(
        key,
        org_id=org_id,
        call_id=call_id,
        call_metadata=call_metadata,
        call=call,
    ):
        logger.warning(
            "recording_retention_object_delete_refused_unowned_key",
            bucket=bucket,
            object_key=key,
            org_id=org_id,
        )
        return False
    try:
        from minio.error import S3Error
    except ImportError:
        S3Error = None  # type: ignore[assignment,misc]

    from tfc.utils.storage_client import get_storage_client

    try:
        get_storage_client().remove_object(bucket, key)
    except Exception as exc:  # noqa: BLE001 - storage boundary; fail safe so caller retains URL for retry
        if S3Error is not None and isinstance(exc, S3Error) and exc.code == "NoSuchKey":
            return True
        logger.exception(
            "recording_retention_object_delete_failed",
            bucket=bucket,
            object_key=key,
        )
        raise RecordingStorageDeleteError(
            f"Failed to delete recording object {bucket}/{key}"
        ) from exc
    return True


def _has_recording_url_q() -> Q:
    return (Q(recording_url__isnull=False) & ~Q(recording_url="")) | (
        Q(stereo_recording_url__isnull=False) & ~Q(stereo_recording_url="")
    )


def _expired_calls(org_id: str, cutoff: datetime) -> Q:
    return _has_recording_url_q() & Q(
        test_execution__run_test__organization_id=org_id, created_at__lt=cutoff
    )


def _expired_snapshots(org_id: str, cutoff: datetime) -> Q:
    return _has_recording_url_q() & Q(
        call_execution__test_execution__run_test__organization_id=org_id,
        created_at__lt=cutoff,
    )


def count_expired_recordings(
    org_id: str, days: int, *, now: datetime | None = None
) -> Expired:
    """The calls and snapshots whose recording is older than ``days``."""
    from simulate.models.test_execution import CallExecution, CallExecutionSnapshot

    cutoff = (now or timezone.now()) - timedelta(days=days)
    counts = [
        count_expired(CallExecution, _expired_calls(org_id, cutoff), "created_at"),
        count_expired(
            CallExecutionSnapshot, _expired_snapshots(org_id, cutoff), "created_at"
        ),
    ]
    given_up = any(count["rows"] is None for count in counts)
    return Expired(
        org_id,
        "simulation_recordings",
        days,
        rows=None if given_up else sum(count["rows"] for count in counts),
        oldest=min((c["oldest"] for c in counts if c["oldest"]), default=None),
        hidden=None if given_up else sum(count["hidden"] for count in counts),
    )


def purge_expired_simulation_recordings(
    *,
    now: datetime | None = None,
    batch_size: int = _RECORDING_BATCH_SIZE,
    delete_object_fn: Callable[..., Any] | None = None,
) -> dict[str, dict[str, int]]:
    """Delete stored audio and clear its links past each org's chosen window.

    Deleted audio cannot be restored, so only a window the org chose counts here,
    never a plan window. The queries narrow by ``created_at``;
    ``scrub_expired_recording_urls`` then leaves a call alone whose rerun recorded
    newer audio. A link into our own bucket stays when its file was not removed
    (``kept_objects``, ``failed_objects``).
    """
    from simulate.models.test_execution import CallExecution, CallExecutionSnapshot

    current_time = now or timezone.now()
    failed: set[str] = set()
    windows = active_retention_days_by_org(
        RetentionDataTypeChoices.SIMULATION_RECORDINGS,
        now=current_time,
        chosen_only=True,
        failed=failed,
    )
    delete_fn = delete_object_fn or delete_managed_recording_object
    # Use _base_manager so already soft-deleted calls/snapshots whose rerun audio
    # later ages past the chosen cutoff (or that were hidden before a window was
    # chosen) still have their expired audio scrubbed.
    call_manager = (
        getattr(CallExecution, "_base_manager", None)
        or getattr(CallExecution, "no_workspace_objects", None)
        or CallExecution.objects
    )
    snapshot_manager = (
        getattr(CallExecutionSnapshot, "_base_manager", None)
        or getattr(CallExecutionSnapshot, "no_workspace_objects", None)
        or CallExecutionSnapshot.objects
    )

    def delete(org_id: str, days: int) -> dict[str, int]:
        cutoff = current_time - timedelta(days=days)
        scrubbed_total = 0
        deleted_objects_total = 0

        failed_objects_total = 0
        kept_objects_total = 0

        call_qs = call_manager.filter(_expired_calls(org_id, cutoff)).order_by("id")
        last_call_id = None
        while True:
            page_qs = (
                call_qs.filter(id__gt=last_call_id)
                if last_call_id is not None
                else call_qs
            )
            batch = list(page_qs[:batch_size])
            if not batch:
                break
            last_call_id = batch[-1].id
            res = scrub_expired_recording_urls(
                batch, delete_object_fn=delete_fn, org_id=org_id, cutoff=cutoff
            )
            scrubbed_total += int(res["scrubbed_rows"])
            deleted_objects_total += int(res["deleted_objects"])
            failed_objects_total += int(res.get("failed_objects", 0))
            kept_objects_total += int(res.get("kept_objects", 0))
            fully_scrubbed_ids = [
                row.id
                for row in batch
                if not (getattr(row, "recording_url", "") or "").strip()
                and not (getattr(row, "stereo_recording_url", "") or "").strip()
            ]
            if fully_scrubbed_ids:
                call_manager.filter(
                    id__in=fully_scrubbed_ids, recording_available=True
                ).update(recording_available=False)
            if len(batch) < batch_size:
                break

        snapshot_qs = snapshot_manager.filter(
            _expired_snapshots(org_id, cutoff)
        ).order_by("id")
        last_snapshot_id = None
        while True:
            page_qs = (
                snapshot_qs.filter(id__gt=last_snapshot_id)
                if last_snapshot_id is not None
                else snapshot_qs
            )
            batch = list(page_qs[:batch_size])
            if not batch:
                break
            last_snapshot_id = batch[-1].id
            res = scrub_expired_recording_urls(
                batch, delete_object_fn=delete_fn, org_id=org_id, cutoff=cutoff
            )
            scrubbed_total += int(res["scrubbed_rows"])
            deleted_objects_total += int(res["deleted_objects"])
            failed_objects_total += int(res.get("failed_objects", 0))
            kept_objects_total += int(res.get("kept_objects", 0))
            if len(batch) < batch_size:
                break

        org_summary: dict[str, int] = {
            "scrubbed_rows": scrubbed_total,
            "deleted_objects": deleted_objects_total,
        }
        if failed_objects_total:
            org_summary["failed_objects"] = failed_objects_total
        if kept_objects_total:
            org_summary["kept_objects"] = kept_objects_total
        return org_summary

    summary = _each_org(
        windows,
        failed,
        RetentionDataTypeChoices.SIMULATION_RECORDINGS,
        delete,
        partial(count_expired_recordings, now=current_time),
    )
    _raise_if_failed(failed)
    return summary


def enforce_org_data_retention(
    *,
    now: datetime | None = None,
    delete_object_fn: Callable[..., Any] | None = None,
) -> dict[str, dict[str, dict[str, int]]]:
    """Run org-policy retention enforcement for eval results and simulation recordings.

    While ``retention_deletes`` says no, what is expired is counted and logged instead.

    Each kind of data is handled, also after the other failed. What went wrong is raised
    at the end: ``RetentionLookupError`` when single organizations failed.
    """
    current_time = now or timezone.now()
    jobs: dict[str, Callable[[], dict[str, dict[str, int]]]] = {
        "eval_results": lambda: purge_expired_eval_results(now=current_time),
        "simulation_recordings": lambda: purge_expired_simulation_recordings(
            now=current_time, delete_object_fn=delete_object_fn
        ),
    }
    result: dict[str, dict[str, dict[str, int]]] = {}
    failure: Exception | None = None
    for data_type, job in jobs.items():
        try:
            result[data_type] = job()
        except Exception as exc:  # noqa: BLE001 - raised below, after the other job
            logger.exception("org_data_retention_job_failed", data_type=data_type)
            failure = exc
    if failure is not None:
        raise failure
    return result


def count_expired_analysis(
    org_id: str, days: int, *, now: datetime | None = None
) -> list[Expired]:
    """The Insight reports, explanations, Topics and Instant evals on traces older than
    ``days``, each kind by itself. The job empties what they hold of the traces."""
    from tracer.services import analysis_retention

    counted = within_limit(
        partial(
            analysis_retention.count_expired_analysis,
            organization_id=org_id,
            cutoff=(now or timezone.now()) - timedelta(days=days),
        )
    )
    if counted is None:
        return [
            Expired(org_id, data, days, None, None, None)
            for data in analysis_retention.ANALYSIS_KINDS
        ]
    return [
        Expired(org_id, data, days, rows, oldest, hidden=0)
        for data, (rows, oldest) in counted.items()
    ]


def count_expired_insight_reports(
    org_id: str, days: int, *, now: datetime | None = None
) -> Expired:
    """The first of ``count_expired_analysis``, for a private half that asks for it."""
    return count_expired_analysis(org_id, days, now=now)[0]


def _days_of_the_cloud_job(data_type: str, failed: set[str]) -> dict[str, int]:
    """Cloud's own nightly job goes by the plan of every company."""
    from ee.usage.tasks import retention as cloud_job

    days_by_org = getattr(cloud_job, "days_by_org", None)
    return days_by_org(data_type, failed) if callable(days_by_org) else {}


def expired_org_data(failed: set[str]) -> Iterator[Expired]:
    """What the nightly jobs find past the days of each organization, for eval results,
    recordings and what was written about traces. Deletes nothing. ``failed`` gets those
    whose days cannot be read."""
    now = timezone.now()
    unread: set[str] = set()
    evals = active_retention_days_by_org(
        RetentionDataTypeChoices.EVAL_RESULTS, failed=unread
    )
    failed |= unread
    for org_id, days in sorted(evals.items()):
        yield _count_expired_eval_results(org_id, days, now=now)
    unread = set()
    recordings = active_retention_days_by_org(
        RetentionDataTypeChoices.SIMULATION_RECORDINGS,
        chosen_only=True,
        failed=unread,
    )
    # Neither job deletes recording audio without or earlier than the window
    # the organization chose (scrub_expired_recording_urls enforces it too), so
    # plan windows from the Cloud job do not add or shorten recording entries.
    failed |= unread
    for org_id, days in sorted(recordings.items()):
        yield count_expired_recordings(org_id, days, now=now)
    unread = set()
    reports = _days_of_the_cloud_job("traces", unread)
    failed |= unread
    for org_id, days in sorted(reports.items()):
        yield from count_expired_analysis(org_id, days, now=now)
