"""Bound the durable file-import media handoff without changing table publication.

Metadata lives alongside the existing handoff in Dataset.dataset_config. Scheduling
runs outside database transactions; delivery remains at least once. A status read
also expires abandoned pending work so exhausted workflow retries become visible.
"""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from django.db import (
    DatabaseError,
    InterfaceError,
    OperationalError,
    connections,
    transaction,
)
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from model_hub.models.choices import CellStatus, DataTypeChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset
from tfc.routers import primary_required

_MEDIA_COLUMN_TYPES = (
    DataTypeChoices.IMAGE.value,
    DataTypeChoices.IMAGES.value,
    DataTypeChoices.AUDIO.value,
    DataTypeChoices.DOCUMENT.value,
)
_MEDIA_DISPATCH_FAILED_FLAG = "media_dispatch_failed"

# Match the parent activity's default three total attempts. The age bound also
# covers a lost worker, abandoned workflow, or pending data from before this fix.
MAX_MEDIA_DISPATCH_ATTEMPTS = 3
MAX_MEDIA_DISPATCH_AGE = timedelta(hours=24)
MEDIA_EXPIRE_FRESHNESS_GRACE = timedelta(minutes=5)
PREFIX = "file_media_dispatch_"
MEDIA_BATCH_WORKFLOW_IDS_KEY = "file_media_batch_workflow_ids"
MEDIA_BATCH_COUNT_KEY = "file_media_batch_count"
MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY = "file_media_batch_coordinator_workflow_id"
MEDIA_DISPATCHED_CELL_IDS_KEY = "file_media_dispatched_cell_ids"
MEDIA_DISPATCHED_CELL_IDS_TRUNCATED_KEY = "file_media_dispatched_cell_ids_truncated"
MEDIA_FAILURE_MESSAGE = "Media processing failed"


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if timezone.is_naive(dt):
        return timezone.make_aware(dt)
    return dt


def _parse_iso_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return _aware(parse_datetime(value))
    except (TypeError, ValueError):
        return None


def _is_read_only_transaction() -> bool:
    """Return True when the active ``default`` PostgreSQL session is read-only."""
    try:
        conn = connections["default"]
        if getattr(conn, "vendor", None) != "postgresql":
            return False
        with conn.cursor() as cursor:
            cursor.execute("SHOW transaction_read_only")
            row = cursor.fetchone()
            return bool(row and str(row[0]).lower() == "on")
    except (DatabaseError, InterfaceError, OperationalError, AttributeError, KeyError):
        return False


def _locked(dataset_id: UUID | str, organization_id: UUID | str) -> Dataset:
    return (
        Dataset.no_workspace_objects.using("default")
        .select_for_update(of=("self",))
        .get(id=dataset_id, organization_id=organization_id)
    )


def _save(dataset: Dataset, config: dict[str, Any]) -> None:
    dataset.dataset_config = config
    dataset.save(update_fields=["dataset_config"])


def _parse_value_infos(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return dict(parsed)
        except (TypeError, ValueError):
            return {}
    return {}


def _settle_expired_media_columns(
    dataset: Dataset,
    *,
    updated_before: datetime | None = None,
) -> None:
    """Mark stale RUNNING media cells ERROR and settle RUNNING/UPLOADING media columns.

    Caller holds the Dataset lock. Locks Column (id) -> Cell (id) in canonical
    order and rechecks both ``cell.status == RUNNING`` and
    ``cell.updated_at < cutoff`` on each locked cell so concurrently completing
    or newly written media uploads are never overwritten.
    """
    now = timezone.now()
    cutoff = _aware(updated_before) or (now - MEDIA_EXPIRE_FRESHNESS_GRACE)
    media_columns = list(
        Column.no_workspace_objects.using("default")
        .select_for_update()
        .filter(
            dataset=dataset,
            data_type__in=_MEDIA_COLUMN_TYPES,
            deleted=False,
        )
        .order_by("id")
    )
    if not media_columns:
        return
    media_col_ids = [col.id for col in media_columns]
    running_cells = list(
        Cell.no_workspace_objects.using("default")
        .select_for_update()
        .filter(
            dataset=dataset,
            column_id__in=media_col_ids,
            status=CellStatus.RUNNING.value,
            updated_at__lt=cutoff,
            deleted=False,
        )
        .order_by("id")
        .only("id", "status", "value_infos", "updated_at")
    )
    verified_cells = []
    for cell in running_cells:
        if cell.status != CellStatus.RUNNING.value:
            continue
        cell_updated = _aware(getattr(cell, "updated_at", None))
        if cell_updated is not None and cell_updated >= cutoff:
            continue
        infos = _parse_value_infos(cell.value_infos)
        infos.pop("note", None)
        infos["reason"] = MEDIA_FAILURE_MESSAGE
        infos[_MEDIA_DISPATCH_FAILED_FLAG] = True
        cell.status = CellStatus.ERROR.value
        cell.value_infos = json.dumps(infos)
        cell.updated_at = now
        verified_cells.append(cell)
    if verified_cells:
        Cell.no_workspace_objects.using("default").bulk_update(
            verified_cells,
            ["status", "value_infos", "updated_at"],
            batch_size=500,
        )

    for col in media_columns:
        if col.status not in (
            StatusType.RUNNING.value,
            StatusType.UPLOADING.value,
        ):
            continue
        has_running = (
            Cell.no_workspace_objects.using("default")
            .filter(
                dataset=dataset,
                column_id=col.id,
                status=CellStatus.RUNNING.value,
                deleted=False,
                row__deleted=False,
            )
            .exists()
        )
        if has_running:
            continue
        has_pass = (
            Cell.no_workspace_objects.using("default")
            .filter(
                dataset=dataset,
                column_id=col.id,
                status=CellStatus.PASS.value,
                deleted=False,
                row__deleted=False,
            )
            .exists()
        )
        target_status = (
            StatusType.PARTIAL_COMPLETED.value if has_pass else StatusType.FAILED.value
        )
        Column.no_workspace_objects.using("default").filter(
            id=col.id, deleted=False
        ).update(status=target_status, updated_at=now)


def _reopen_expired_media_cells(
    dataset: Dataset, *, now: datetime | None = None
) -> None:
    """Restore cells settled by media dispatch expiry when an operator retries.

    Caller holds the Dataset lock. Locks Column (id) -> Cell (id) in canonical order.
    """
    stamp = now or timezone.now()
    media_col_ids = list(
        Column.no_workspace_objects.using("default")
        .select_for_update()
        .filter(
            dataset=dataset,
            data_type__in=_MEDIA_COLUMN_TYPES,
            deleted=False,
        )
        .order_by("id")
        .values_list("id", flat=True)
    )
    if not media_col_ids:
        return
    errored_cells = list(
        Cell.no_workspace_objects.using("default")
        .select_for_update(of=("self",))
        .filter(
            dataset=dataset,
            column_id__in=media_col_ids,
            status=CellStatus.ERROR.value,
            deleted=False,
            row__deleted=False,
        )
        .order_by("id")
        .only("id", "column_id", "status", "value_infos", "updated_at")
    )
    reopened_cells = []
    reopened_col_ids = set()
    for cell in errored_cells:
        if cell.status != CellStatus.ERROR.value:
            continue
        infos = _parse_value_infos(cell.value_infos)
        if not infos.get(_MEDIA_DISPATCH_FAILED_FLAG):
            continue
        infos.pop(_MEDIA_DISPATCH_FAILED_FLAG, None)
        infos.pop("reason", None)
        cell.status = CellStatus.RUNNING.value
        cell.value_infos = json.dumps(infos)
        cell.updated_at = stamp
        reopened_cells.append(cell)
        reopened_col_ids.add(cell.column_id)
    if reopened_cells:
        Cell.no_workspace_objects.using("default").bulk_update(
            reopened_cells,
            ["status", "value_infos", "updated_at"],
            batch_size=500,
        )
        Column.no_workspace_objects.using("default").filter(
            id__in=list(reopened_col_ids), deleted=False
        ).update(status=StatusType.RUNNING.value, updated_at=stamp)


def _expire(dataset: Dataset, config: dict[str, Any]) -> None:
    """Caller holds the Dataset lock. Malformed age metadata fails closed."""
    if config.get(PREFIX + "status") != "pending":
        return
    now = timezone.now()
    started = (
        config.get(PREFIX + "first_failed_at")
        or config.get(PREFIX + "last_retriggered_at")
        or config.get("file_processing_completed_at")
    )
    try:
        since = (
            parse_datetime(started)
            if isinstance(started, str) and started
            else dataset.created_at
        )
        if since is not None and timezone.is_naive(since):
            since = timezone.make_aware(since)
    except (TypeError, ValueError):
        since = None
    expired = since is None or now - since >= MAX_MEDIA_DISPATCH_AGE
    exhausted = config.get(PREFIX + "attempts", 0) >= MAX_MEDIA_DISPATCH_ATTEMPTS
    if expired or exhausted:
        config[PREFIX + "status"] = "failed"
        config[PREFIX + "failed_at"] = now.isoformat()
        _save(dataset, config)
        # Freshness cutoff protects any newer concurrent RUNNING media cells
        # written after this dispatch batch was staged/retriggered.
        if exhausted and not expired:
            anchor = (
                _parse_iso_dt(config.get(PREFIX + "last_retriggered_at"))
                or _parse_iso_dt(config.get("file_processing_completed_at"))
                or _parse_iso_dt(config.get(PREFIX + "first_failed_at"))
            )
            cutoff = (
                min(anchor, now)
                if anchor is not None
                else (now - MEDIA_EXPIRE_FRESHNESS_GRACE)
            )
        else:
            cutoff = now - MEDIA_EXPIRE_FRESHNESS_GRACE
        _settle_expired_media_columns(dataset, updated_before=cutoff)


@primary_required
def refresh_media_dispatch(dataset: Dataset) -> dict[str, Any]:
    """Called only after tenant/workspace admission; never schedules on a GET."""
    if (dataset.dataset_config or {}).get(PREFIX + "status") != "pending":
        return dict(dataset.dataset_config or {})
    if _is_read_only_transaction():
        return dict(dataset.dataset_config or {})
    with transaction.atomic(using="default"):
        current = _locked(dataset.id, dataset.organization_id)
        config = dict(current.dataset_config or {})
        _expire(current, config)
    dataset.dataset_config = config
    return config


def _clear_batch_tracking_keys(config: dict[str, Any]) -> None:
    config.pop(MEDIA_BATCH_WORKFLOW_IDS_KEY, None)
    config.pop(MEDIA_BATCH_COUNT_KEY, None)
    config.pop(MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY, None)
    config.pop(MEDIA_DISPATCHED_CELL_IDS_KEY, None)
    config.pop(MEDIA_DISPATCHED_CELL_IDS_TRUNCATED_KEY, None)


def dispatch_import_media(
    dataset_id: UUID | str,
    organization_id: UUID | str,
    schedule: Callable[[str], Any],
) -> None:
    with transaction.atomic(using="default"):
        dataset = _locked(dataset_id, organization_id)
        config = dict(dataset.dataset_config or {})
        _expire(dataset, config)
        if config.get(PREFIX + "status") != "pending":
            return
        generation = config.get(PREFIX + "retrigger_count", 0)
        # Clear any stale coordinator/batch tracking BEFORE scheduling so a fast
        # coordinator that persists its own batch IDs before schedule() returns
        # can never have its tracking wiped afterwards.
        had_stale_tracking = any(
            key in config
            for key in (
                PREFIX + "workflow_id",
                MEDIA_BATCH_WORKFLOW_IDS_KEY,
                MEDIA_BATCH_COUNT_KEY,
                MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY,
                MEDIA_DISPATCHED_CELL_IDS_KEY,
                MEDIA_DISPATCHED_CELL_IDS_TRUNCATED_KEY,
            )
        )
        if had_stale_tracking:
            config.pop(PREFIX + "workflow_id", None)
            _clear_batch_tracking_keys(config)
            _save(dataset, config)

    try:
        task_result = schedule(str(dataset_id))
    except Exception as error:  # noqa: BLE001 - records error class and re-raises for workflow retry
        with transaction.atomic(using="default"):
            dataset = _locked(dataset_id, organization_id)
            config = dict(dataset.dataset_config or {})
            # Do not charge a late result from a previous generation against an
            # operator's new budget. A concurrent success must not be undone.
            config[PREFIX + "total_failures"] = (
                config.get(PREFIX + "total_failures", 0) + 1
            )
            config[PREFIX + "last_error_class"] = type(error).__name__
            if config.get(PREFIX + "retrigger_count", 0) == generation:
                config[PREFIX + "attempts"] = config.get(PREFIX + "attempts", 0) + 1
                config.setdefault(
                    PREFIX + "first_failed_at", timezone.now().isoformat()
                )
                _expire(dataset, config)
            _save(dataset, config)
        # The parent activity needs the failure for its normal retry policy.
        # Never persist the exception's values, message, repr, or traceback.
        raise
    else:
        with transaction.atomic(using="default"):
            dataset = _locked(dataset_id, organization_id)
            config = dict(dataset.dataset_config or {})
            if (
                config.get(PREFIX + "retrigger_count", 0) == generation
                and config.get(PREFIX + "status") == "pending"
            ):
                config[PREFIX + "status"] = "dispatched"
                workflow_id = getattr(task_result, "id", None)
                new_wf_id = (
                    workflow_id.strip()
                    if isinstance(workflow_id, str) and workflow_id.strip()
                    else None
                )
                if new_wf_id:
                    config[PREFIX + "workflow_id"] = new_wf_id
                    # Never wipe batch IDs already persisted for this new coordinator.
                    recorded_coord = config.get(MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY)
                    if (
                        isinstance(recorded_coord, str)
                        and recorded_coord.strip()
                        and recorded_coord.strip() != new_wf_id
                    ):
                        _clear_batch_tracking_keys(config)
                _save(dataset, config)


def retry_media_dispatch(
    dataset_id: UUID | str,
    organization_id: UUID | str,
    schedule: Callable[[str], Any],
) -> None:
    """Operator-only command entry point; both ids are mandatory and matched.

    A repeated command on pending/dispatched work is refused, not redispatched.
    Keep last error + lifetime failure count, and record each explicit redrive.
    """
    with transaction.atomic(using="default"):
        dataset = _locked(dataset_id, organization_id)
        config = dict(dataset.dataset_config or {})
        _expire(dataset, config)
        if (
            config.get("file_processing_status") != "completed"
            or config.get(PREFIX + "status") != "failed"
        ):
            raise ValueError("Only failed media dispatch can be retried")
        reopen_now = timezone.now()
        _reopen_expired_media_cells(dataset, now=reopen_now)
        config.update(
            {
                PREFIX + "status": "pending",
                PREFIX + "attempts": 0,
                PREFIX + "retrigger_count": config.get(PREFIX + "retrigger_count", 0)
                + 1,
                PREFIX + "last_retriggered_at": (
                    reopen_now + timedelta(microseconds=1)
                ).isoformat(),
            }
        )
        config.pop(PREFIX + "first_failed_at", None)
        config.pop(PREFIX + "failed_at", None)
        config.pop(PREFIX + "workflow_id", None)
        _clear_batch_tracking_keys(config)
        _save(dataset, config)
    dispatch_import_media(dataset_id, organization_id, schedule)
