"""Write a trace's own fields to TrajectDB ``curated_traces``.

TrajectDB's ``traces`` is a rollup it computes from ``spans``: it takes no
insert, and has no name, tags, metadata or error. Those are kept here, one row
per project and trace, the newest ``version`` winning. The row is written
whole, so an edit starts from ``live_trace_rows``.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.params import datetime_text
from tracer.services.trajectdb.writers.adapter import json_text, trace_key, trace_row

if TYPE_CHECKING:
    from tracer.services.trajectdb.client import TrajectDbClient

logger = structlog.get_logger(__name__)

TABLE = "curated_traces"
TRACE_COLUMNS = (
    "project_id",
    "trace_id",
    "project_version_id",
    "name",
    "trace_session_id",
    "external_id",
    "tags",
    "metadata",
    "input",
    "output",
    "error",
    "error_analysis_status",
    "created_at",
    "updated_at",
    "version",
    "is_deleted",
)
REQUEST_TIMEOUT_SECONDS = 15.0
_QUEUE_TIMEOUT_SECONDS = 5
# Traces read back at a time: each holds the trace's full input and output.
_CHUNK = 500


def insert_trace_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    client: TrajectDbClient | None = None,
    timeout_seconds: float | None = None,
) -> int:
    """Insert whole rows (``adapter.trace_row``). Raises ``TrajectDbError``."""
    client = client or get_trajectdb_client()
    return client.insert_rows(TABLE, rows, timeout_seconds=timeout_seconds)


def live_trace_rows(
    project_ids: Iterable[Any],
    trace_ids: Iterable[Any],
    *,
    columns: Sequence[str] = TRACE_COLUMNS,
    timeout_seconds: float = 5.0,
    client: TrajectDbClient | None = None,
) -> list[dict[str, Any]]:
    """The newest live row of each trace in each of the projects.

    A trace id is chosen by its sender, so two projects can each have one.
    """
    if unknown := set(columns) - set(TRACE_COLUMNS):
        raise ValueError(f"not a {TABLE} column: {sorted(unknown)}")
    projects = list(dict.fromkeys(str(project_id) for project_id in project_ids))
    ids = list(dict.fromkeys(trace_key(trace_id) for trace_id in trace_ids))
    if not projects or not ids:
        return []
    client = client or get_trajectdb_client()
    return client.query(
        f"""
        SELECT {", ".join(columns)}
        FROM {TABLE} FINAL
        WHERE project_id IN {{project_ids:Array(String)}}
          AND trace_id IN {{trace_ids:Array(String)}}
          AND is_deleted = 0
        """,
        {"project_ids": projects, "trace_ids": ids},
        timeout_seconds=timeout_seconds,
    ).as_dicts()


def with_tags(row: Mapping[str, Any], names: Sequence[str]) -> dict[str, Any]:
    """``row`` with these tag names and a newer version, ready to insert."""
    return {
        **row,
        "tags": json_text(list(names)),
        "updated_at": datetime_text(datetime.now(UTC)),
        "version": max(time.time_ns(), int(row["version"]) + 1),
    }


def write_stored_traces(
    trace_ids: Iterable[Any],
    *,
    client: TrajectDbClient | None = None,
    timeout_seconds: float | None = None,
) -> int:
    """Write what Postgres holds of these traces now, deleted ones included.
    Raises ``TrajectDbError``; repeating it is harmless."""
    from tracer.models.trace import Trace

    ids = list(dict.fromkeys(str(trace_id) for trace_id in trace_ids if trace_id))
    written = 0
    for start in range(0, len(ids), _CHUNK):
        # Taken before the read: of two overlapping writes of one trace, the
        # one that read it last then wins.
        version = time.time_ns()
        traces = Trace.all_objects.using("default").filter(
            id__in=ids[start : start + _CHUNK]
        )
        written += insert_trace_rows(
            [trace_row(trace, version_ns=version) for trace in traces],
            client=client,
            timeout_seconds=timeout_seconds,
        )
    return written


def store_traces(trace_ids: Iterable[Any]) -> bool:
    """``write_stored_traces`` after a Postgres commit; a failure queues a
    retried job. Returns whether they are stored now. Raises only when neither
    TrajectDB nor the queue took them."""
    ids = [str(trace_id) for trace_id in trace_ids if trace_id]
    try:
        write_stored_traces(ids, timeout_seconds=REQUEST_TIMEOUT_SECONDS)
        return True
    except TrajectDbError as error:
        from tracer.tasks.span_tombstones import store_traces_task

        # The class only: a server error can quote trace content.
        logger.warning(
            "trajectdb_traces_write_queued",
            n_traces=len(ids),
            error_type=type(error).__name__,
        )
        try:
            store_traces_task.apply_async(
                args=[ids], dispatch_timeout_seconds=_QUEUE_TIMEOUT_SECONDS
            )
        except Exception as queue_error:
            logger.error(
                "trajectdb_traces_not_stored",
                n_traces=len(ids),
                error_type=type(queue_error).__name__,
            )
            raise error from queue_error
        return False


def store_traces_on_commit(trace_ids: Iterable[Any]) -> None:
    """``store_traces`` once the caller's transaction commits; at once outside
    one."""
    from django.db import transaction

    ids = [str(trace_id) for trace_id in trace_ids if trace_id]
    if ids:
        transaction.on_commit(lambda: store_traces(ids))


__all__ = [
    "TRACE_COLUMNS",
    "insert_trace_rows",
    "live_trace_rows",
    "store_traces",
    "store_traces_on_commit",
    "with_tags",
    "write_stored_traces",
]
