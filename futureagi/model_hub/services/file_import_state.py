"""Durable state, retry cleanup, and failure reconciliation for local file imports.

Metadata lives alongside the existing import state in ``Dataset.dataset_config``.
Retries purge any partial rows, columns, and cells from an interrupted prior
attempt while holding the dataset row lock, and status reads reconcile active
imports against Temporal workflow state (with a bounded age ceiling) so an
exhausted or terminated job transitions cleanly to ``failed``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.dataset_job_writes import save_from_job

logger = structlog.get_logger(__name__)

ACTIVE_FILE_IMPORT_STATUSES = frozenset(
    {"queued", "processing", "creating_cells", "retrying"}
)

# Match TaskRunnerWorkflow's 24h execution timeout so a live import cannot be
# expired prematurely when Temporal workflow metadata is unavailable.
MAX_FILE_IMPORT_AGE = timedelta(hours=24)
MISSING_WORKFLOW_GRACE_PERIOD = timedelta(minutes=2)
WORKFLOW_DESCRIBE_TIMEOUT_SECONDS = 3.0
PURGE_BATCH_SIZE = 2000

IMPORT_INTERRUPTED_ERROR_MESSAGE = (
    "Dataset import failed after the background job stopped unexpectedly. "
    "Please upload the file again."
)
IMPORT_DISPATCH_ERROR_MESSAGE = (
    "Dataset import could not be queued for background processing. "
    "Please upload the file again."
)
IMPORT_STALE_ERROR_MESSAGE = (
    "Dataset import did not complete within the allowed time limit. "
    "Please upload the file again."
)

_TERMINAL_FAILURE_WORKFLOW_STATUSES = frozenset(
    {"failed", "timed_out", "terminated", "canceled"}
)
_UNSET: Any = object()


def _delete_model_in_batches(model: Any, dataset_id: UUID | str) -> int:
    """Hard-delete records for ``dataset_id`` in bounded PK chunks."""
    deleted_total = 0
    while True:
        batch_ids = list(
            model.all_objects.filter(dataset_id=dataset_id).values_list(
                "id", flat=True
            )[:PURGE_BATCH_SIZE]
        )
        if not batch_ids:
            break
        deleted_count, _ = model.all_objects.filter(id__in=batch_ids).delete()
        if deleted_count == 0:
            break
        deleted_total += len(batch_ids)
    return deleted_total


def purge_incomplete_import_data(dataset_id: UUID | str) -> dict[str, int]:
    """Remove partial cells, rows, and columns from an unfinished file import.

    Callers must hold ``select_for_update`` on the ``Dataset`` row and verify
    that ``file_processing_status != "completed"`` before calling. Deleting
    cells before rows and columns keeps memory bounded and lets the row delete
    trigger purge temporary row-activity records cleanly.
    """
    deleted_cells = _delete_model_in_batches(Cell, dataset_id)
    deleted_rows = _delete_model_in_batches(Row, dataset_id)
    deleted_columns = _delete_model_in_batches(Column, dataset_id)
    return {
        "cells": deleted_cells,
        "rows": deleted_rows,
        "columns": deleted_columns,
    }


def record_file_import_workflow_id(
    dataset_id: UUID | str,
    workflow_id: str | None,
) -> None:
    """Persist the Temporal workflow ID for an active file import when known."""
    if not isinstance(workflow_id, str) or not workflow_id.strip():
        return
    save_from_job(
        dataset_id,
        {"file_processing_workflow_id": workflow_id},
        touch=False,
    )


def mark_file_import_failed(
    dataset_id: UUID | str,
    *,
    error_message: str,
    expected_attempt_id: Any = _UNSET,
    allow_unset_attempt_id: bool = False,
    expected_workflow_id: str | None = None,
    allow_unset_workflow_id: bool = False,
    require_unset_workflow_id: bool = False,
    require_stale_age: timedelta | None = None,
    only_if_active: bool = False,
) -> bool:
    """Transition an unfinished file import to ``failed`` and purge partial data.

    Never overwrites a completed publication or a newer import attempt/workflow.
    Returns True when this call transitioned the dataset to ``failed``.
    """
    message = error_message or IMPORT_INTERRUPTED_ERROR_MESSAGE
    with transaction.atomic():
        dataset = (
            Dataset.no_workspace_objects.select_for_update(of=("self",), no_key=True)
            .filter(id=dataset_id)
            .first()
        )
        if dataset is None:
            return False

        dataset_config = (
            dict(dataset.dataset_config)
            if isinstance(dataset.dataset_config, dict)
            else {}
        )
        current_status = dataset_config.get("file_processing_status")
        if current_status == "completed":
            return False
        if only_if_active and current_status not in ACTIVE_FILE_IMPORT_STATUSES:
            return False

        current_attempt = dataset_config.get("file_processing_attempt_id")
        if expected_attempt_id is not _UNSET:
            if expected_attempt_id is None:
                if current_attempt is not None:
                    return False
            elif current_attempt != expected_attempt_id:
                if not (allow_unset_attempt_id and current_attempt is None):
                    return False

        current_workflow = dataset_config.get("file_processing_workflow_id")
        has_workflow = isinstance(current_workflow, str) and bool(current_workflow)
        if require_unset_workflow_id and has_workflow:
            return False
        if (
            expected_workflow_id is not None
            and current_workflow != expected_workflow_id
        ):
            if not (
                allow_unset_workflow_id and not has_workflow and current_attempt is None
            ):
                return False

        if require_stale_age is not None:
            since = _import_started_at(dataset, dataset_config)
            if since is None or timezone.now() - since < require_stale_age:
                return False

        purged = purge_incomplete_import_data(dataset.id)
        dataset_config.update(
            {
                "file_processing_status": "failed",
                "file_processing_error": message,
                "file_processing_failed_at": timezone.now().isoformat(),
            }
        )
        dataset.dataset_config = dataset_config
        dataset.column_order = []
        dataset.column_config = {}
        dataset.save(
            update_fields=[
                "dataset_config",
                "column_order",
                "column_config",
                "updated_at",
            ]
        )

    if any(purged.values()):
        logger.warning(
            "dataset_import_failed_purged_partial_data",
            dataset_id=str(dataset_id),
            purged_cells=purged["cells"],
            purged_rows=purged["rows"],
            purged_columns=purged["columns"],
        )
    return True


def _import_started_at(dataset: Any, config: dict[str, Any]) -> datetime | None:
    """Return the latest import start/queue timestamp, or dataset.created_at."""
    for key in ("file_processing_started_at", "file_processing_queued_at"):
        raw = config.get(key)
        if isinstance(raw, str) and raw:
            parsed = parse_datetime(raw)
            if parsed is not None:
                return (
                    timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
                )
    created_at = getattr(dataset, "created_at", None)
    if isinstance(created_at, datetime):
        return (
            timezone.make_aware(created_at)
            if timezone.is_naive(created_at)
            else created_at
        )
    return None


def _describe_import_workflow_status(workflow_id: str) -> str | None:
    """Query Temporal for ``workflow_id`` and return a normalized state string."""
    from temporalio.client import WorkflowExecutionStatus
    from temporalio.service import RPCError, RPCStatusCode

    from tfc.temporal.common.client import _run_async_in_sync_context, get_client

    async def _describe() -> str | None:
        async def _query() -> Any:
            client = await get_client()
            handle = client.get_workflow_handle(workflow_id)
            return await handle.describe()

        try:
            description = await asyncio.wait_for(
                _query(),
                timeout=WORKFLOW_DESCRIBE_TIMEOUT_SECONDS,
            )
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                return "not_found"
            raise

        wf_status = description.status
        if wf_status in (
            WorkflowExecutionStatus.RUNNING,
            WorkflowExecutionStatus.CONTINUED_AS_NEW,
        ):
            return "running"
        if wf_status == WorkflowExecutionStatus.COMPLETED:
            return "completed"
        if wf_status == WorkflowExecutionStatus.FAILED:
            return "failed"
        if wf_status == WorkflowExecutionStatus.TIMED_OUT:
            return "timed_out"
        if wf_status == WorkflowExecutionStatus.TERMINATED:
            return "terminated"
        if wf_status == WorkflowExecutionStatus.CANCELED:
            return "canceled"
        return None

    try:
        return _run_async_in_sync_context(
            _describe,
            timeout=WORKFLOW_DESCRIBE_TIMEOUT_SECONDS + 1.0,
        )
    except Exception as exc:  # noqa: BLE001 - Temporal is unavailable; the status read goes on
        logger.debug(
            "dataset_import_workflow_status_unavailable",
            workflow_id=workflow_id,
            error_class=type(exc).__name__,
        )
        return None


def refresh_file_import_status(dataset: Any) -> dict[str, Any]:
    """Reconcile an active file import against Temporal and bounded age limits.

    Fast-paths non-active datasets with zero database or Temporal queries.
    Never starts or retries work on a read.
    """
    config = (
        dict(dataset.dataset_config)
        if isinstance(getattr(dataset, "dataset_config", None), dict)
        else {}
    )
    if config.get("file_processing_status") not in ACTIVE_FILE_IMPORT_STATUSES:
        return config

    dataset_id = getattr(dataset, "id", None)
    if dataset_id is None:
        return config

    since = _import_started_at(dataset, config)
    age = (timezone.now() - since) if since is not None else None
    stale = age is not None and age >= MAX_FILE_IMPORT_AGE

    observed_attempt_id = config.get("file_processing_attempt_id")
    workflow_id = config.get("file_processing_workflow_id")
    failure_message: str | None = None
    expected_workflow_id: str | None = None
    expected_attempt_id: Any = _UNSET
    require_unset_workflow_id = False
    require_stale_age: timedelta | None = None

    if isinstance(workflow_id, str) and workflow_id:
        wf_status = _describe_import_workflow_status(workflow_id)
        if wf_status == "running":
            return config
        if wf_status in _TERMINAL_FAILURE_WORKFLOW_STATUSES:
            failure_message = IMPORT_INTERRUPTED_ERROR_MESSAGE
            expected_workflow_id = workflow_id
        elif wf_status == "not_found":
            if stale or (age is not None and age >= MISSING_WORKFLOW_GRACE_PERIOD):
                failure_message = IMPORT_INTERRUPTED_ERROR_MESSAGE
                expected_workflow_id = workflow_id
        elif wf_status == "completed":
            fresh = Dataset.no_workspace_objects.filter(id=dataset_id).first()
            if fresh is None:
                return config
            fresh_config = (
                dict(fresh.dataset_config)
                if isinstance(fresh.dataset_config, dict)
                else {}
            )
            if (
                fresh_config.get("file_processing_status")
                not in ACTIVE_FILE_IMPORT_STATUSES
            ):
                dataset.dataset_config = fresh_config
                return fresh_config
            if stale or (age is not None and age >= MISSING_WORKFLOW_GRACE_PERIOD):
                failure_message = IMPORT_INTERRUPTED_ERROR_MESSAGE
                expected_workflow_id = workflow_id
        elif stale:
            failure_message = IMPORT_STALE_ERROR_MESSAGE
            expected_workflow_id = workflow_id
            expected_attempt_id = observed_attempt_id
            require_stale_age = MAX_FILE_IMPORT_AGE
    elif stale:
        failure_message = IMPORT_STALE_ERROR_MESSAGE
        require_unset_workflow_id = True
        expected_attempt_id = observed_attempt_id
        require_stale_age = MAX_FILE_IMPORT_AGE

    if failure_message is None:
        return config

    mark_file_import_failed(
        dataset_id,
        error_message=failure_message,
        expected_attempt_id=expected_attempt_id,
        expected_workflow_id=expected_workflow_id,
        require_unset_workflow_id=require_unset_workflow_id,
        require_stale_age=require_stale_age,
        only_if_active=True,
    )
    fresh = Dataset.no_workspace_objects.filter(id=dataset_id).first()
    if fresh is not None:
        fresh_config = (
            dict(fresh.dataset_config) if isinstance(fresh.dataset_config, dict) else {}
        )
        dataset.dataset_config = fresh_config
        return fresh_config
    return config
