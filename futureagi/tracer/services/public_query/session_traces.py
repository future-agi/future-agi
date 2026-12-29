"""The live traces of one session, for the public session delete.

A session's traces come from two places. Traces ingested through the app have
a Postgres ``Trace`` row whose ``session`` points at the session. Traces
ingested by the collector exist only as ClickHouse spans, whose
``trace_session_id`` carries the session (the thread read groups on the same
column). Both are read here, scoped to one project, and merged.
"""

from __future__ import annotations

import uuid

from tracer.models.observation_span import ObservationSpan
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2 import collector_tombstones
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

# A session larger than this is refused rather than deleted in part.
MAX_SESSION_TRACES = 10_000
CHUNK = 1000
# The statement deadline of every ClickHouse read here, sent to the server as
# max_execution_time (``timeout_ms`` alone is no statement deadline).
READ_CAP_MS = collector_tombstones._READ_TIMEOUT_MS

# ``trace_session_id`` is mutable row state, so the session predicate applies
# to each span's newest version: first the (immutable) trace ids that ever
# carried the session, then the live spans of those traces whose latest state
# still carries it. A trace belongs to the session when any of its live spans
# does. Membership is the latest-state session per span id. The thread read
# collapses on the full physical key, which is finer, so every trace this read
# returns is also one the thread read counts, but not always the reverse: the
# route can under-delete a session, never over-delete it.
#
# The session and the deleted flag come from ONE winning row per span: argMax
# over the Nullable ``trace_session_id`` alone skips NULLs, so a span whose
# newest version left the session would still match, and two separate argMax
# calls can pick different rows on a tied version. A tuple is never NULL.
_SESSION_TRACES_SQL = """
SELECT DISTINCT trace_id
FROM (
    SELECT trace_id,
           argMax(tuple(trace_session_id, is_deleted), _version) AS latest
    FROM spans
    PREWHERE project_id = %(project_id)s
    WHERE trace_id IN (
        SELECT DISTINCT trace_id
        FROM spans
        PREWHERE project_id = %(project_id)s
        WHERE trace_session_id = toUUID(%(public_session_id)s)
    )
    GROUP BY project_id, trace_id, id
    HAVING latest.2 = 0
       AND latest.1 = toUUID(%(public_session_id)s)
)
ORDER BY trace_id
LIMIT %(public_limit)s
"""


def live_session_trace_ids(project, session_id: str, limit: int) -> list[str]:
    """Up to ``limit`` live trace ids of the session in ``project``, sorted.

    Raises whatever the ClickHouse read raises (a time-out included), so the
    caller can answer 503 instead of deleting from a partial list. The read
    runs under the delete path's own settings (``live_span_counts``) and a
    server execution cap of ``READ_CAP_MS``, which surfaces as
    ``ReadDeadlineExceeded``; ``limit`` bounds the result, so the caller's
    trace cap answers 413.
    """
    found = {
        str(pk)
        for pk in Trace.no_workspace_objects.filter(
            project=project, session_id=uuid.UUID(str(session_id)), deleted=False
        ).values_list("id", flat=True)[:limit]
    }
    if collector_tombstones.clickhouse_reads_enabled():
        found.update(clickhouse_session_trace_ids(project.id, session_id, limit))
    return sorted(found)[:limit]


def clickhouse_session_trace_ids(project_id, session_id: str, limit: int) -> list[str]:
    """Up to ``limit`` trace ids with a live ClickHouse span in the session.

    The ClickHouse half of ``live_session_trace_ids``, by project id, so a
    worker holding only ids (the session delete's tombstone task) reads the
    same membership as the public session delete. Raises what the read raises.
    """
    result = V2AnalyticsQueryService().execute_ch_query(
        _SESSION_TRACES_SQL,
        {
            "project_id": str(project_id),
            "public_session_id": str(session_id),
            "public_limit": int(limit),
        },
        timeout_ms=collector_tombstones._READ_TIMEOUT_MS,
        settings={"max_threads": 1},
        server_execution_cap_ms=READ_CAP_MS,
    )
    return [str(row["trace_id"]) for row in result.data or []]


def live_span_total(project, trace_ids: list[str]) -> int:
    """Live spans across ``trace_ids``: Postgres rows plus ClickHouse-only.

    Each ClickHouse count runs under the ``READ_CAP_MS`` server execution cap.
    """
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
    missing = [t for t in trace_ids if t not in pg_ids]
    if missing and collector_tombstones.clickhouse_reads_enabled():
        for start in range(0, len(missing), CHUNK):
            total += sum(
                collector_tombstones.live_span_counts(
                    project.id,
                    missing[start : start + CHUNK],
                    server_execution_cap_ms=READ_CAP_MS,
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
    "clickhouse_session_trace_ids",
    "live_session_trace_ids",
    "live_span_total",
    "max_session_spans",
]
