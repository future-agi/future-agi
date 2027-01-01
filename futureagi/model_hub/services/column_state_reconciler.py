"""Safe copy sanitization and self-healing reconciliation for stuck dataset columns.

Covers three responsibilities:
1. Copy sanitization helpers (``sanitize_copied_column_status``,
   ``sanitize_copied_cell_status``, ``sanitize_copied_dataset_config``) so
   clones, snapshots, duplicates, and merges never propagate active/transient
   job state into a static copy.
2. Conservative, race-safe reconciliation of stale ``Running``/``Uploading``
   columns (and cells / ``UserEvalMetric`` rows) whose background producer died
   without writing a terminal status. All reconciliation queries are pinned to
   primary (``default``), lock in canonical ``Dataset -> Column (id) -> Cell (id)``
   order, recheck locked rows before mutating, verify Temporal workflow state
   when a workflow ID is recorded, and fail closed on cache/Redis/Temporal errors.
3. Periodic Temporal activity ``recover_stuck_dataset_columns`` registered on
   the ``default`` queue.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import structlog
from django.db import (
    DatabaseError,
    InterfaceError,
    OperationalError,
    close_old_connections,
    connections,
    transaction,
)
from django.db.models import Count, Max, Q
from django.utils import timezone

from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
from model_hub.services.file_import_state import (
    ACTIVE_FILE_IMPORT_STATUSES,
    MISSING_WORKFLOW_GRACE_PERIOD,
    _describe_import_workflow_status,
    refresh_file_import_status,
)
from model_hub.services.file_media_dispatch import refresh_media_dispatch
from model_hub.utils.synthetic_task_manager import SyntheticTaskManager
from tfc.routers import force_primary, primary_required
from tfc.temporal import temporal_activity

logger = structlog.get_logger(__name__)

ACTIVE_COLUMN_STATUSES: frozenset[str] = frozenset(
    {
        StatusType.RUNNING.value,
        StatusType.UPLOADING.value,
        StatusType.PROCESSING.value,
        StatusType.QUEUED.value,
        StatusType.NOT_STARTED.value,
        StatusType.EDITING.value,
        StatusType.PARTIAL_RUN.value,
        StatusType.EXPERIMENT_EVALUATION.value,
        StatusType.OPTIMIZATION_EVALUATION.value,
    }
)

_NON_TERMINAL_COPIED_COLUMN_STATUSES: frozenset[str] = (
    ACTIVE_COLUMN_STATUSES | frozenset({StatusType.DELETING.value})
)

DYNAMIC_AND_ANNOTATION_SOURCES: frozenset[str] = frozenset(
    {
        SourceChoices.API_CALL.value,
        SourceChoices.CLASSIFICATION.value,
        SourceChoices.CONDITIONAL.value,
        SourceChoices.EXTRACTED_ENTITIES.value,
        SourceChoices.EXTRACTED_JSON.value,
        SourceChoices.PYTHON_CODE.value,
        SourceChoices.VECTOR_DB.value,
        SourceChoices.ANNOTATION_LABEL.value,
    }
)

MEDIA_DATA_TYPES: frozenset[str] = frozenset(
    {
        DataTypeChoices.IMAGE.value,
        DataTypeChoices.IMAGES.value,
        DataTypeChoices.AUDIO.value,
        DataTypeChoices.DOCUMENT.value,
    }
)

# Already-complete OTHERS columns (all rows populated, 0 running cells) heal quickly.
COMPLETE_OTHERS_GRACE = timedelta(minutes=5)
# Legacy queued work without a verified terminal workflow ID waits past Temporal's
# 12h default schedule_to_start_timeout so genuinely queued jobs are never expired.
STALE_OTHERS_THRESHOLD = timedelta(hours=13)
STALE_DYNAMIC_THRESHOLD = timedelta(hours=13)
STALE_EVAL_THRESHOLD = timedelta(hours=2)
SYNTHETIC_ACTIVE_MAX_AGE = timedelta(hours=13)
CELL_UPDATE_BATCH_SIZE = 500
DEFAULT_RECOVERY_BATCH_SIZE = 200

_TERMINAL_FAILURE_WF_STATUSES = frozenset(
    {"failed", "timed_out", "terminated", "canceled"}
)

INTERRUPTED_CELL_REASON = "Processing was interrupted before completion. Please retry."

_TRANSIENT_DATASET_CONFIG_PREFIXES: tuple[str, ...] = (
    "file_processing_",
    "file_media_dispatch_",
    "synthetic_generation_",
)
_TRANSIENT_DATASET_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "dataset_source_local",
        "environment_labels",
        "agent_ids",
    }
)


def sanitize_copied_column_status(status: str | None) -> str:
    """Map active/non-terminal column statuses to ``Completed`` on copies."""
    if not status or status in _NON_TERMINAL_COPIED_COLUMN_STATUSES:
        return StatusType.COMPLETED.value
    return status


def sanitize_copied_cell_status(status: str | None) -> str:
    """Preserve cell errors on copies; map running/unknown statuses to ``pass``."""
    if status == CellStatus.ERROR.value:
        return CellStatus.ERROR.value
    return CellStatus.PASS.value


def sanitize_copied_dataset_config(config: Any) -> dict[str, Any]:
    """Deep-copy ``dataset_config`` while stripping transient/source-only keys."""
    if not isinstance(config, dict):
        return {}
    sanitized: dict[str, Any] = {}
    for key, value in config.items():
        if key in _TRANSIENT_DATASET_CONFIG_KEYS or (
            isinstance(key, str) and key.startswith(_TRANSIENT_DATASET_CONFIG_PREFIXES)
        ):
            continue
        sanitized[key] = copy.deepcopy(value)
    return sanitized


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if timezone.is_naive(dt):
        return timezone.make_aware(dt)
    return dt


def _is_read_only_transaction() -> bool:
    """Return True when the active ``default`` DB session is read-only."""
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


def _value_infos_with_reason(raw_value_infos: Any, reason: str) -> dict[str, Any]:
    info: dict[str, Any] = {}
    if isinstance(raw_value_infos, dict):
        info = dict(raw_value_infos)
    elif isinstance(raw_value_infos, str) and raw_value_infos.strip():
        try:
            parsed = json.loads(raw_value_infos)
            if isinstance(parsed, dict):
                info = dict(parsed)
        except (TypeError, ValueError):
            info = {}
    info.pop("note", None)
    info["reason"] = reason
    return info


def _is_file_import_active(dataset: Dataset, *, dry_run: bool) -> bool:
    config = dataset.dataset_config if isinstance(dataset.dataset_config, dict) else {}
    if config.get("file_processing_status") not in ACTIVE_FILE_IMPORT_STATUSES:
        return False
    if dry_run:
        return True
    refreshed = refresh_file_import_status(dataset)
    return refreshed.get("file_processing_status") in ACTIVE_FILE_IMPORT_STATUSES


def _is_media_dispatch_pending(dataset: Dataset, *, dry_run: bool) -> bool:
    config = dataset.dataset_config if isinstance(dataset.dataset_config, dict) else {}
    if config.get("file_media_dispatch_status") != "pending":
        return False
    if dry_run:
        return True
    refreshed = refresh_media_dispatch(dataset)
    return refreshed.get("file_media_dispatch_status") == "pending"


def _is_synthetic_generation_active(dataset: Dataset, now: datetime) -> bool:
    """Return True if synthetic generation is active OR cache state is unknown (fail closed)."""
    if not getattr(dataset, "synthetic_dataset_config", None):
        return False
    try:
        task_info = SyntheticTaskManager().get_task_info(
            str(dataset.id), raise_on_error=True
        )
    except Exception:  # noqa: BLE001 - cache failure must fail closed so active synthetic runs are never broken
        logger.warning(
            "reconcile_synthetic_cache_unavailable_failing_closed",
            dataset_id=str(dataset.id),
        )
        return True

    if not isinstance(task_info, dict) or not task_info:
        return False
    if task_info.get("status") in ("failed", "completed"):
        return False
    try:
        progress = float(task_info.get("progress", 0.0) or 0.0)
    except (TypeError, ValueError):
        progress = 0.0
    if progress >= 100.0:
        return False

    raw_ts = task_info.get("last_updated") or task_info.get("started_at")
    if raw_ts is not None:
        try:
            task_dt = datetime.fromtimestamp(float(raw_ts), tz=UTC)
            return (now - task_dt) < SYNTHETIC_ACTIVE_MAX_AGE
        except (OSError, OverflowError, TypeError, ValueError):
            pass

    updated_at = _aware(getattr(dataset, "updated_at", None))
    return updated_at is not None and (now - updated_at) < SYNTHETIC_ACTIVE_MAX_AGE


def _tracked_workflow_id(column: Column, dataset: Dataset | None = None) -> str | None:
    """Extract a recorded Temporal workflow ID for a running column, if any."""
    meta = getattr(column, "metadata", None)
    if isinstance(meta, dict):
        for key in ("conversion_workflow_id", "active_workflow_id"):
            val = meta.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    if dataset is not None and column.data_type in MEDIA_DATA_TYPES:
        cfg = dataset.dataset_config if isinstance(dataset.dataset_config, dict) else {}
        wf_id = cfg.get("file_media_dispatch_workflow_id")
        if isinstance(wf_id, str) and wf_id.strip():
            return wf_id.strip()
    return None


def _probe_column_workflow_state(
    column: Column, dataset: Dataset | None, now: datetime
) -> str | None:
    """Return ``'running'``, ``'terminal'``, ``'unknown'``, or ``None`` (no workflow ID)."""
    workflow_id = _tracked_workflow_id(column, dataset)
    if not workflow_id:
        return None
    wf_status = _describe_import_workflow_status(workflow_id)
    if wf_status == "running":
        return "running"
    col_updated = _aware(getattr(column, "updated_at", None))
    age = (now - col_updated) if col_updated is not None else None
    if wf_status in _TERMINAL_FAILURE_WF_STATUSES:
        return "terminal"
    if wf_status in ("not_found", "completed"):
        if age is not None and age >= MISSING_WORKFLOW_GRACE_PERIOD:
            return "terminal"
        return "running"
    return "unknown"


def _is_quiet_since(
    col_updated_at: datetime | None,
    latest_cell_updated_at: datetime | None,
    cutoff: datetime,
) -> bool:
    if col_updated_at is not None and col_updated_at >= cutoff:
        return False
    if latest_cell_updated_at is not None and latest_cell_updated_at >= cutoff:
        return False
    return True


def _settle_running_cells(
    column_id: UUID,
    *,
    target_status: str,
    now: datetime,
    updated_before: datetime | None = None,
    reason: str | None = None,
) -> int:
    """Lock and update still-running cells for ``column_id`` while preserving ``value``.

    Caller holds Dataset and Column locks inside ``transaction.atomic(using="default")``.
    Locks cells in deterministic ``id`` order and rechecks both ``status == RUNNING``
    and ``updated_at < updated_before`` on each locked row so a concurrently
    completing producer's ``PASS`` value is never overwritten.
    """
    updated_total = 0
    last_id: UUID | None = None
    while True:
        qs = (
            Cell.no_workspace_objects.using("default")
            .select_for_update()
            .filter(
                column_id=column_id,
                status=CellStatus.RUNNING.value,
                deleted=False,
            )
            .order_by("id")
        )
        if updated_before is not None:
            qs = qs.filter(updated_at__lt=updated_before)
        if last_id is not None:
            qs = qs.filter(id__gt=last_id)
        batch = list(
            qs.only("id", "status", "value_infos", "updated_at")[
                :CELL_UPDATE_BATCH_SIZE
            ]
        )
        if not batch:
            break
        last_id = batch[-1].id

        verified: list[Cell] = []
        for cell in batch:
            if cell.status != CellStatus.RUNNING.value:
                continue
            cell_updated = _aware(getattr(cell, "updated_at", None))
            if (
                updated_before is not None
                and cell_updated is not None
                and cell_updated >= updated_before
            ):
                continue
            cell.status = target_status
            if reason is not None:
                cell.value_infos = _value_infos_with_reason(cell.value_infos, reason)
            cell.updated_at = now
            verified.append(cell)

        if verified:
            update_fields = (
                ["status", "updated_at"]
                if target_status == CellStatus.PASS.value and reason is None
                else ["status", "value_infos", "updated_at"]
            )
            Cell.no_workspace_objects.using("default").bulk_update(
                verified,
                update_fields,
                batch_size=CELL_UPDATE_BATCH_SIZE,
            )
            updated_total += len(verified)
    return updated_total


def _decide_column_transition(
    *,
    dataset_source: str | None,
    column: Column,
    total_rows: int,
    stats: dict[str, Any],
    now: datetime,
    file_import_active: bool,
    synthetic_active: bool,
    media_dispatch_pending: bool,
    workflow_state: str | None = None,
) -> tuple[str | None, str | None, datetime | None]:
    """Return ``(target_column_status, cell_target_status, cell_cutoff)`` or Nones."""
    if column.status not in ACTIVE_COLUMN_STATUSES:
        return None, None, None

    total_cells = int(stats.get("total_cells") or 0)
    running_cells = int(stats.get("running_cells") or 0)
    pass_cells = int(stats.get("pass_cells") or 0)
    error_cells = int(stats.get("error_cells") or 0)
    col_updated = _aware(getattr(column, "updated_at", None))
    cell_updated = _aware(stats.get("latest_cell_updated_at"))

    if (
        dataset_source == DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value
        and column.source == SourceChoices.OTHERS.value
    ):
        cell_target = CellStatus.PASS.value if running_cells > 0 else None
        return StatusType.COMPLETED.value, cell_target, None

    # Never reconcile a column whose tracked Temporal workflow is still live.
    if workflow_state == "running":
        return None, None, None

    if column.source == SourceChoices.OTHERS.value:
        if file_import_active or synthetic_active:
            return None, None, None

        # Already-complete OTHERS column: all live rows populated, 0 running cells.
        if total_rows > 0 and total_cells >= total_rows and running_cells == 0:
            complete_cutoff = now - COMPLETE_OTHERS_GRACE
            if _is_quiet_since(col_updated, cell_updated, complete_cutoff):
                if error_cells == 0:
                    return StatusType.COMPLETED.value, None, None
                if pass_cells > 0:
                    return StatusType.PARTIAL_COMPLETED.value, None, None
                return StatusType.FAILED.value, None, None
            return None, None, None

        # Do not expire media cells while media dispatch is still validly pending.
        if (
            column.data_type in MEDIA_DATA_TYPES
            and running_cells > 0
            and media_dispatch_pending
        ):
            return None, None, None

        # When Temporal confirms the column's workflow is terminal/absent, heal
        # after the short quiet grace instead of waiting 13h.
        threshold = (
            COMPLETE_OTHERS_GRACE
            if workflow_state == "terminal"
            else STALE_OTHERS_THRESHOLD
        )
        stale_cutoff = now - threshold
        if not _is_quiet_since(col_updated, cell_updated, stale_cutoff):
            return None, None, None

        if total_rows == 0:
            return StatusType.COMPLETED.value, None, None
        if running_cells > 0:
            target_col = (
                StatusType.PARTIAL_COMPLETED.value
                if pass_cells > 0
                else StatusType.FAILED.value
            )
            return target_col, CellStatus.ERROR.value, stale_cutoff
        if total_cells == 0:
            return StatusType.FAILED.value, None, None
        target_col = (
            StatusType.PARTIAL_COMPLETED.value
            if pass_cells > 0
            else StatusType.FAILED.value
        )
        return target_col, None, None

    if column.source in DYNAMIC_AND_ANNOTATION_SOURCES:
        dynamic_cutoff = now - STALE_DYNAMIC_THRESHOLD
        if not _is_quiet_since(col_updated, cell_updated, dynamic_cutoff):
            return None, None, None
        if running_cells > 0:
            target_col = (
                StatusType.PARTIAL_COMPLETED.value
                if pass_cells > 0
                else StatusType.FAILED.value
            )
            return target_col, CellStatus.ERROR.value, dynamic_cutoff
        if total_rows == 0 or (total_cells >= total_rows and error_cells == 0):
            return StatusType.COMPLETED.value, None, None
        if pass_cells > 0:
            return StatusType.PARTIAL_COMPLETED.value, None, None
        return StatusType.FAILED.value, None, None

    return None, None, None


def _column_cell_stats(column_id: UUID) -> dict[str, Any]:
    return (
        Cell.no_workspace_objects.using("default")
        .filter(
            column_id=column_id,
            deleted=False,
            row__deleted=False,
        )
        .aggregate(
            total_cells=Count("id"),
            running_cells=Count("id", filter=Q(status=CellStatus.RUNNING.value)),
            pass_cells=Count("id", filter=Q(status=CellStatus.PASS.value)),
            error_cells=Count("id", filter=Q(status=CellStatus.ERROR.value)),
            latest_cell_updated_at=Max("updated_at"),
        )
    )


def _clear_active_workflow_metadata(metadata: Any) -> dict[str, Any] | None:
    if not isinstance(metadata, dict):
        return None
    cleaned = dict(metadata)
    changed = False
    for key in ("conversion_id", "conversion_workflow_id", "active_workflow_id"):
        if key in cleaned:
            cleaned.pop(key, None)
            changed = True
    return cleaned if changed else None


def _reconcile_single_column(
    *,
    dataset: Dataset,
    column: Column,
    total_rows: int,
    now: datetime,
    file_import_active: bool,
    synthetic_active: bool,
    media_dispatch_pending: bool,
    dry_run: bool,
) -> tuple[str | None, int]:
    """Reconcile one column; returns ``(new_status_or_None, cells_updated)``."""
    workflow_state = _probe_column_workflow_state(column, dataset, now)

    if dry_run:
        stats = _column_cell_stats(column.id)
        target_col, cell_target, _ = _decide_column_transition(
            dataset_source=getattr(dataset, "source", None),
            column=column,
            total_rows=total_rows,
            stats=stats,
            now=now,
            file_import_active=file_import_active,
            synthetic_active=synthetic_active,
            media_dispatch_pending=media_dispatch_pending,
            workflow_state=workflow_state,
        )
        if target_col is None:
            return None, 0
        cells_count = int(stats.get("running_cells") or 0) if cell_target else 0
        return target_col, cells_count

    with force_primary(), transaction.atomic(using="default"):
        # Canonical lock order: Dataset -> Column (id) -> Cell (id).
        locked_dataset = (
            Dataset.no_workspace_objects.using("default")
            .select_for_update(of=("self",), no_key=True)
            .filter(id=dataset.id, deleted=False)
            .first()
        )
        if locked_dataset is None:
            return None, 0

        locked_col = (
            Column.no_workspace_objects.using("default")
            .select_for_update()
            .filter(id=column.id, dataset_id=locked_dataset.id, deleted=False)
            .order_by("id")
            .first()
        )
        if locked_col is None or locked_col.status not in ACTIVE_COLUMN_STATUSES:
            return None, 0

        stats = _column_cell_stats(locked_col.id)
        target_col, cell_target, cell_cutoff = _decide_column_transition(
            dataset_source=getattr(locked_dataset, "source", None),
            column=locked_col,
            total_rows=total_rows,
            stats=stats,
            now=now,
            file_import_active=file_import_active,
            synthetic_active=synthetic_active,
            media_dispatch_pending=media_dispatch_pending,
            workflow_state=workflow_state,
        )
        if target_col is None:
            return None, 0

        cells_updated = 0
        if cell_target is not None:
            reason = (
                INTERRUPTED_CELL_REASON
                if cell_target == CellStatus.ERROR.value
                else None
            )
            cells_updated = _settle_running_cells(
                locked_col.id,
                target_status=cell_target,
                now=now,
                updated_before=cell_cutoff,
                reason=reason,
            )
            # Re-verify after locked cell updates: if a producer concurrently wrote
            # a fresh RUNNING cell, do not mark the column terminal.
            post_stats = _column_cell_stats(locked_col.id)
            if int(post_stats.get("running_cells") or 0) > 0:
                return None, cells_updated
            if cell_target == CellStatus.ERROR.value:
                post_pass = int(post_stats.get("pass_cells") or 0)
                target_col = (
                    StatusType.PARTIAL_COMPLETED.value
                    if post_pass > 0
                    else StatusType.FAILED.value
                )

        update_kwargs: dict[str, Any] = {
            "status": target_col,
            "updated_at": now,
        }
        cleaned_meta = _clear_active_workflow_metadata(locked_col.metadata)
        if cleaned_meta is not None:
            update_kwargs["metadata"] = cleaned_meta

        updated = (
            Column.no_workspace_objects.using("default")
            .filter(
                id=locked_col.id,
                status=locked_col.status,
                deleted=False,
            )
            .update(**update_kwargs)
        )
        if not updated:
            return None, cells_updated

        logger.info(
            "reconciled_stuck_dataset_column",
            dataset_id=str(locked_dataset.id),
            column_id=str(locked_col.id),
            source=locked_col.source,
            data_type=locked_col.data_type,
            previous_status=locked_col.status,
            new_status=target_col,
            cells_updated=cells_updated,
        )
        return target_col, cells_updated


def _eval_columns_for_metric(metric: UserEvalMetric) -> list[UUID]:
    """Return column IDs for ``metric`` across the primary dataset and linked snapshots."""
    metric_id = str(metric.id)
    target_dataset_ids = {metric.dataset_id}
    source_id = getattr(metric, "source_id", None)
    org_id = getattr(metric, "organization_id", None)
    if source_id and metric.dataset_id is not None:
        exp_qs = ExperimentsTable.no_workspace_objects.using("default").filter(
            user_eval_template_ids=metric,
            dataset_id=metric.dataset_id,
            snapshot_dataset__deleted=False,
            deleted=False,
        )
        if org_id is not None:
            exp_qs = exp_qs.filter(
                dataset__organization_id=org_id,
                snapshot_dataset__organization_id=org_id,
            )
        for exp_id, snapshot_id in exp_qs.values_list("id", "snapshot_dataset_id"):
            if str(exp_id) == str(source_id) and snapshot_id is not None:
                target_dataset_ids.add(snapshot_id)

    return list(
        Column.no_workspace_objects.using("default")
        .filter(
            Q(source=SourceChoices.EVALUATION.value, source_id=metric_id)
            | Q(
                source__in=[
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.OPTIMISATION_EVALUATION.value,
                ],
                source_id__endswith=f"-sourceid-{metric_id}",
            )
            | Q(
                source=SourceChoices.EVALUATION_REASON.value,
                source_id__endswith=f"-sourceid-{metric_id}",
            ),
            dataset_id__in=target_dataset_ids,
            deleted=False,
        )
        .order_by("id")
        .values_list("id", flat=True)
    )


def _eval_tracker_running_strict(evaluation_tracker: Any, key: Any) -> bool:
    """Check tracker state strictly so Redis failures raise and fail closed."""
    get_info = getattr(evaluation_tracker, "get_running_info", None)
    if callable(get_info):
        return get_info(cast(Any, key), strict=True) is not None
    return bool(evaluation_tracker.is_running(cast(Any, key)))


@primary_required
def reconcile_stuck_eval_metrics(
    *,
    dataset_id: UUID | str | None = None,
    batch_size: int = DEFAULT_RECOVERY_BATCH_SIZE,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, int]:
    """Fail ``UserEvalMetric`` rows stuck in ``Running`` past ``STALE_EVAL_THRESHOLD``.

    Requires Redis ``evaluation_tracker`` reachability and fails closed on any
    Redis error so genuinely live long evaluations are never falsely failed.
    """
    from model_hub.tasks.user_evaluation import _fail_running_eval_cells
    from tfc.utils.distributed_state import evaluation_tracker

    summary = {"evals_scanned": 0, "evals_reconciled": 0, "eval_cells_updated": 0}
    if not dry_run and _is_read_only_transaction():
        logger.debug("reconcile_stuck_eval_metrics_skipped_read_only")
        return summary

    try:
        reachable = bool(evaluation_tracker.is_reachable())
    except Exception:  # noqa: BLE001 - Redis health probe failure must fail closed
        logger.warning("reconcile_stuck_eval_metrics_skipped_redis_error")
        return summary
    if not reachable:
        logger.warning("reconcile_stuck_eval_metrics_skipped_redis_unreachable")
        return summary

    current_time = now or timezone.now()
    cutoff = current_time - STALE_EVAL_THRESHOLD
    qs = (
        UserEvalMetric.no_workspace_objects.using("default")
        .filter(
            status=StatusType.RUNNING.value,
            updated_at__lt=cutoff,
            deleted=False,
        )
        .order_by("updated_at", "id")
    )
    if dataset_id is not None:
        qs = qs.filter(dataset_id=dataset_id)

    for metric in list(qs[: max(1, int(batch_size))]):
        summary["evals_scanned"] += 1
        try:
            if _eval_tracker_running_strict(evaluation_tracker, metric.id):
                continue
            if metric.source_id and _eval_tracker_running_strict(
                evaluation_tracker, f"experiment_{metric.source_id}"
            ):
                continue
        except Exception:  # noqa: BLE001 - fail closed if Redis errors mid-sweep
            logger.warning(
                "reconcile_stuck_eval_metrics_aborted_redis_error",
                metric_id=str(metric.id),
            )
            return summary

        col_ids = _eval_columns_for_metric(metric)
        if (
            col_ids
            and Cell.no_workspace_objects.using("default")
            .filter(
                column_id__in=col_ids,
                deleted=False,
                updated_at__gte=cutoff,
            )
            .exists()
        ):
            continue

        if dry_run:
            summary["evals_reconciled"] += 1
            if col_ids:
                summary["eval_cells_updated"] += (
                    Cell.no_workspace_objects.using("default")
                    .filter(
                        column_id__in=col_ids,
                        status__in=(CellStatus.RUNNING.value, StatusType.RUNNING.value),
                        deleted=False,
                    )
                    .count()
                )
            continue

        with transaction.atomic(using="default"):
            if metric.dataset_id is not None:
                Dataset.no_workspace_objects.using("default").select_for_update(
                    of=("self",), no_key=True
                ).filter(id=metric.dataset_id).first()
            locked = (
                UserEvalMetric.no_workspace_objects.using("default")
                .select_for_update()
                .filter(
                    pk=metric.pk,
                    status=StatusType.RUNNING.value,
                    updated_at__lt=cutoff,
                    deleted=False,
                )
                .first()
            )
            if locked is None:
                continue
            try:
                if _eval_tracker_running_strict(evaluation_tracker, locked.id):
                    continue
                if locked.source_id and _eval_tracker_running_strict(
                    evaluation_tracker, f"experiment_{locked.source_id}"
                ):
                    continue
            except Exception:  # noqa: BLE001 - fail closed if Redis errors under lock
                logger.warning(
                    "reconcile_stuck_eval_metrics_aborted_redis_error",
                    metric_id=str(locked.id),
                )
                return summary
            if (
                col_ids
                and Cell.no_workspace_objects.using("default")
                .filter(
                    column_id__in=col_ids,
                    deleted=False,
                    updated_at__gte=cutoff,
                )
                .exists()
            ):
                continue

            if col_ids:
                list(
                    Column.no_workspace_objects.using("default")
                    .select_for_update()
                    .filter(id__in=col_ids, deleted=False)
                    .order_by("id")
                    .values_list("id", flat=True)
                )

            cells_updated = _fail_running_eval_cells(
                locked, message=INTERRUPTED_CELL_REASON
            )
            UserEvalMetric.no_workspace_objects.using("default").filter(
                pk=locked.pk,
                status=StatusType.RUNNING.value,
            ).update(status=StatusType.FAILED.value, updated_at=current_time)
            if col_ids:
                Column.no_workspace_objects.using("default").filter(
                    id__in=col_ids,
                    status__in=ACTIVE_COLUMN_STATUSES,
                    deleted=False,
                ).update(status=StatusType.FAILED.value, updated_at=current_time)

            summary["evals_reconciled"] += 1
            summary["eval_cells_updated"] += int(cells_updated or 0)
            logger.info(
                "reconciled_stuck_user_eval_metric",
                metric_id=str(locked.id),
                dataset_id=str(locked.dataset_id),
                cells_updated=cells_updated,
            )

    return summary


@primary_required
def reconcile_dataset_columns(
    dataset: Dataset,
    *,
    columns: list[Column] | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    include_evals: bool = False,
) -> dict[str, Any]:
    """Reconcile any stuck active columns on a single ``dataset``.

    Fast-paths with zero extra queries when no column is in an active status.
    Skips mutation cleanly if called inside a read-only DB session/transaction.
    Returns a summary dict containing ``column_updates`` (``{col_id: status}``).
    """
    current_time = now or timezone.now()
    if columns is None:
        candidate_columns = list(
            Column.no_workspace_objects.using("default")
            .filter(
                dataset_id=dataset.id,
                deleted=False,
                status__in=ACTIVE_COLUMN_STATUSES,
            )
            .order_by("id")
        )
    else:
        candidate_columns = sorted(
            (col for col in columns if col.status in ACTIVE_COLUMN_STATUSES),
            key=lambda col: str(col.id),
        )

    summary: dict[str, Any] = {
        "dataset_id": str(dataset.id),
        "columns_scanned": len(candidate_columns),
        "columns_reconciled": 0,
        "cells_updated": 0,
        "column_updates": {},
    }
    if not candidate_columns and not include_evals:
        return summary
    if not dry_run and _is_read_only_transaction():
        logger.debug(
            "reconcile_dataset_columns_skipped_read_only",
            dataset_id=str(dataset.id),
        )
        return summary

    reconcilable_columns = [
        col
        for col in candidate_columns
        if col.source == SourceChoices.OTHERS.value
        or col.source in DYNAMIC_AND_ANNOTATION_SOURCES
    ]

    if reconcilable_columns:
        has_others = any(
            col.source == SourceChoices.OTHERS.value for col in reconcilable_columns
        )
        is_snapshot = (
            getattr(dataset, "source", None)
            == DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value
        )
        file_import_active = (
            False
            if (is_snapshot or not has_others)
            else _is_file_import_active(dataset, dry_run=dry_run)
        )
        media_dispatch_pending = (
            False
            if (is_snapshot or not has_others)
            else _is_media_dispatch_pending(dataset, dry_run=dry_run)
        )
        synthetic_active = (
            False
            if (is_snapshot or not has_others)
            else _is_synthetic_generation_active(dataset, current_time)
        )
        total_rows = (
            Row.no_workspace_objects.using("default")
            .filter(dataset_id=dataset.id, deleted=False)
            .count()
        )

        for col in reconcilable_columns:
            new_status, cells_updated = _reconcile_single_column(
                dataset=dataset,
                column=col,
                total_rows=total_rows,
                now=current_time,
                file_import_active=file_import_active,
                synthetic_active=synthetic_active,
                media_dispatch_pending=media_dispatch_pending,
                dry_run=dry_run,
            )
            if new_status is not None:
                summary["columns_reconciled"] += 1
                summary["cells_updated"] += cells_updated
                summary["column_updates"][col.id] = new_status

    if include_evals:
        eval_summary = reconcile_stuck_eval_metrics(
            dataset_id=dataset.id,
            dry_run=dry_run,
            now=current_time,
        )
        summary.update(eval_summary)

    return summary


@primary_required
def reconcile_stuck_columns_batch(
    *,
    batch_size: int = DEFAULT_RECOVERY_BATCH_SIZE,
    apply: bool = True,
    include_evals: bool = True,
    dataset_id: UUID | str | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Scan active stuck columns across datasets in bounded primary-pinned batches."""
    current_time = now or timezone.now()
    dry_run = not apply
    totals: dict[str, int] = {
        "datasets_scanned": 0,
        "columns_scanned": 0,
        "columns_reconciled": 0,
        "cells_updated": 0,
        "evals_scanned": 0,
        "evals_reconciled": 0,
        "eval_cells_updated": 0,
    }
    if not dry_run and _is_read_only_transaction():
        logger.warning("reconcile_stuck_columns_batch_skipped_read_only")
        return totals

    if dataset_id is not None:
        dataset = (
            Dataset.no_workspace_objects.using("default")
            .filter(id=dataset_id, deleted=False)
            .first()
        )
        if dataset is not None:
            totals["datasets_scanned"] = 1
            res = reconcile_dataset_columns(
                dataset,
                now=current_time,
                dry_run=dry_run,
                include_evals=include_evals,
            )
            totals["columns_scanned"] += res["columns_scanned"]
            totals["columns_reconciled"] += res["columns_reconciled"]
            totals["cells_updated"] += res["cells_updated"]
            totals["evals_scanned"] += res.get("evals_scanned", 0)
            totals["evals_reconciled"] += res.get("evals_reconciled", 0)
            totals["eval_cells_updated"] += res.get("eval_cells_updated", 0)
        return totals

    candidate_sources = (
        SourceChoices.OTHERS.value,
        *DYNAMIC_AND_ANNOTATION_SOURCES,
    )
    # Clear BaseModel's default -created_at ordering so DISTINCT dataset_id
    # never returns duplicates or starves older datasets.
    dataset_ids = list(
        Column.no_workspace_objects.using("default")
        .filter(
            deleted=False,
            dataset__deleted=False,
            status__in=ACTIVE_COLUMN_STATUSES,
            source__in=candidate_sources,
        )
        .order_by("dataset_id")
        .values_list("dataset_id", flat=True)
        .distinct()[: max(1, int(batch_size))]
    )

    datasets = (
        Dataset.no_workspace_objects.using("default")
        .filter(id__in=dataset_ids, deleted=False)
        .order_by("updated_at", "id")
    )
    for dataset in datasets:
        totals["datasets_scanned"] += 1
        res = reconcile_dataset_columns(
            dataset,
            now=current_time,
            dry_run=dry_run,
            include_evals=False,
        )
        totals["columns_scanned"] += res["columns_scanned"]
        totals["columns_reconciled"] += res["columns_reconciled"]
        totals["cells_updated"] += res["cells_updated"]

    if include_evals:
        eval_res = reconcile_stuck_eval_metrics(
            batch_size=batch_size,
            dry_run=dry_run,
            now=current_time,
        )
        totals["evals_scanned"] += eval_res["evals_scanned"]
        totals["evals_reconciled"] += eval_res["evals_reconciled"]
        totals["eval_cells_updated"] += eval_res["eval_cells_updated"]

    return totals


@temporal_activity(time_limit=300, queue="default")
@primary_required
def recover_stuck_dataset_columns() -> dict[str, int]:
    """Scheduled sweep that reconciles stuck dataset columns and eval metrics."""
    close_old_connections()
    try:
        summary = reconcile_stuck_columns_batch(
            batch_size=DEFAULT_RECOVERY_BATCH_SIZE,
            apply=True,
            include_evals=True,
        )
        if summary["columns_reconciled"] or summary["evals_reconciled"]:
            logger.info("recover_stuck_dataset_columns_completed", **summary)
        return summary
    finally:
        close_old_connections()
