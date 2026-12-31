"""The live traces of one session, for the public session delete.

A session's traces are in two places. Those ingested through the app have a
Postgres ``Trace`` row whose ``session`` is the session. Those of the collector
are only spans in TrajectDB, whose ``trace_session_id`` is the session. Both are
read, for one project, and merged.

The ClickHouse migration merged sessions, and a trace keeps the session id it
was stored with. So both are read under every id of the session: a delete by one
of them would otherwise leave the traces of the others.
"""

from __future__ import annotations

import uuid
from typing import Any

from tracer.models.observation_span import ObservationSpan
from tracer.models.trace import Trace
from tracer.services.trajectdb.query_builders.merged_ids import (
    SESSION_REMAP,
    every_id_sql,
    stored_id,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.writers import deletes

# A session larger than this is refused rather than deleted in part.
MAX_SESSION_TRACES = 10_000
CHUNK = 1000
# The wall of every TrajectDB read here.
READ_CAP_MS = deletes.READ_TIMEOUT_MS


def merged_session_ids(session_id: Any) -> list[str]:
    """Every id the session is stored under: its own and those merged with it.
    A failed read is raised, never taken for "not merged"."""
    own = stored_id(session_id)
    rows = (
        TrajectDbQueryService()
        .execute(
            "SELECT DISTINCT asked_id FROM "  # noqa: S608 - fixed SQL
            f"{every_id_sql(SESSION_REMAP, '{ids:Array(String)}')} AS every_id",
            {"ids": [own]},
            timeout_ms=READ_CAP_MS,
        )
        .rows
    )
    # An empty or all-zero id is that of the spans without a session.
    merged = {str(row[0]) for row in rows if str(row[0] or "").strip("0-")}
    return sorted(merged | {own})


def live_session_trace_ids(project, session_id: str, limit: int) -> list[str]:
    """Up to ``limit`` live trace ids of the session in ``project``, sorted.

    A failed read is raised, so that the caller answers 503 and does not delete
    from a partial list.
    """
    session_ids = merged_session_ids(uuid.UUID(str(session_id)))
    found = {
        str(pk)
        for pk in Trace.no_workspace_objects.filter(
            project=project, session_id__in=session_ids, deleted=False
        ).values_list("id", flat=True)[:limit]
    }
    found.update(_stored_trace_ids(project.id, session_ids, limit))
    return sorted(found)[:limit]


def stored_session_trace_ids(project_id: Any, session_id: str, limit: int) -> list[str]:
    """Up to ``limit`` trace ids with a live span in the session, sorted. For a
    worker that holds only ids."""
    return _stored_trace_ids(project_id, merged_session_ids(session_id), limit)


def _stored_trace_ids(project_id: Any, session_ids: list[str], limit: int) -> list[str]:
    result = TrajectDbQueryService().execute(
        "SELECT trace_id, count() FROM spans "
        "WHERE project_id = {project_id:String} "
        "AND trace_session_id IN {session_ids:Array(String)} AND is_deleted = 0 "
        "GROUP BY trace_id ORDER BY trace_id LIMIT {limit:UInt32}",
        {
            "project_id": str(project_id),
            "session_ids": session_ids,
            "limit": int(limit),
        },
        timeout_ms=READ_CAP_MS,
    )
    return [str(row[0]) for row in result.rows]


def live_span_total(project, trace_ids: list[str]) -> int:
    """Live spans of ``trace_ids``: the Postgres rows, and the stored spans of
    the traces without a Postgres row."""
    total = 0
    pg_ids: set[str] = set()
    for start in range(0, len(trace_ids), CHUNK):
        part = trace_ids[start : start + CHUNK]
        pg_ids.update(
            str(pk)
            for pk in Trace.no_workspace_objects.filter(
                project=project, id__in=part, deleted=False
            ).values_list("id", flat=True)
        )
    for start in range(0, len(trace_ids), CHUNK):
        part = [t for t in trace_ids[start : start + CHUNK] if t in pg_ids]
        total += ObservationSpan.no_workspace_objects.filter(
            trace_id__in=part, deleted=False
        ).count()
    stored_only = [t for t in trace_ids if t not in pg_ids]
    if stored_only:
        total += sum(
            deletes.live_span_counts(
                project.id, stored_only, timeout_ms=READ_CAP_MS
            ).values()
        )
    return total


def max_session_spans() -> int:
    from tracer.services.trace_delete import max_delete_spans

    return max_delete_spans()


__all__ = [
    "CHUNK",
    "MAX_SESSION_TRACES",
    "READ_CAP_MS",
    "live_session_trace_ids",
    "live_span_total",
    "max_session_spans",
    "merged_session_ids",
    "stored_session_trace_ids",
]
