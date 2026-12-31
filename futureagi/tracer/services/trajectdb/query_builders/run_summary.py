"""Run summary of Observe projects over one window, in one statement.

A run is a trace whose root starts in ``[window_start, window_end)``; it is
represented by its earliest live root span, exactly like the public daily
trace metrics. Its error, latency and start come from that root; its estimated
USD total from every live, additive span of the trace in the same project.

Every project is a row of the same statement: the batch form costs one query
whatever the number of projects. A project with no run has no row.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder
from tracer.services.trajectdb.query_builders.why_events import (
    Row,
    Statement,
    timed_rows,
    to_ns,
    touched_hours,
)

# The trace list's error statuses: its status filter accepts exactly these,
# compared case-insensitively.
RUN_ERROR_STATUSES = ("ERROR", "ERRORED", "FAILED")

_ROOT = "ifNull(parent_span_id, '') = ''"
_ROOT_ORDER = "tuple(start_ns, span_id)"
# A span that says its usage repeats another's adds nothing. A missing
# attribute is NULL, and ``NULL != 'none'`` would drop every ordinary span.
ADDITIVE_SQL = "ifNull(toString(attributes['fi.usage.contribution']), '') != 'none'"


class RunSummaryQueryBuilder(BaseQueryBuilder):
    """Per-project runs, errors, root latency, estimated USD and last run."""

    def __init__(
        self,
        *,
        project_ids: Iterable[Any],
        window_start: datetime,
        window_end: datetime,
        **kwargs: Any,
    ) -> None:
        ids = [str(project_id) for project_id in project_ids]
        if not ids:
            raise ValueError("a run summary needs at least one project")
        super().__init__(project_ids=ids, **kwargs)
        self.window_start = window_start
        self.window_end = window_end

    def build(self) -> Statement:
        return self.build_run_summary()

    def build_run_summary(self) -> Statement:
        """``project_id_text``, ``runs``, ``errors``, ``latency_p50``,
        ``latency_p95``, ``last_run_at``, ``usd_span_count`` and ``usd_total``
        per project. Read the rows with ``run_summary_rows``: the server gives
        a time as a number of nanoseconds, whatever the statement casts it to.

        The spans of the whole hours the window touches are read; the exact
        half-open window then applies to the root, so a trace whose earliest
        root started before it is not a run of it."""
        window = {
            "start_ns": to_ns(self.window_start),
            "end_ns": to_ns(self.window_end),
        }
        hours = touched_hours(window)
        params = {
            "project_ids": list(self.project_ids or ()),
            "window_start_ns": window["start_ns"],
            "window_end_ns": window["end_ns"],
            "scan_start_ns": hours["start_ns"],
            "scan_end_ns": hours["end_ns"],
            "run_error_statuses": list(RUN_ERROR_STATUSES),
        }
        sql = f"""
        SELECT project_id AS project_id_text, count() AS runs,
            countIf(upper(root_status) IN {{run_error_statuses:Array(String)}})
                AS errors,
            quantileExact(0.5)(root_latency_ms) AS latency_p50,
            quantileExact(0.95)(root_latency_ms) AS latency_p95,
            max(root_start_ns) AS last_run_at,
            sum(additive_spans) AS usd_span_count, sum(usd) AS usd_total
        FROM (
            SELECT project_id, trace_id,
                minIf(start_ns, {_ROOT}) AS root_start_ns,
                argMinIf(duration_ms, {_ROOT_ORDER}, {_ROOT}) AS root_latency_ms,
                ifNull(argMinIf(status, {_ROOT_ORDER}, {_ROOT}), '') AS root_status,
                countIf(cost_usd > 0 AND {ADDITIVE_SQL}) AS additive_spans,
                sumIf(cost_usd, cost_usd != 0 AND {ADDITIVE_SQL}) AS usd
            FROM spans
            WHERE project_id IN {{project_ids:Array(String)}}
              AND start_ns >= {{scan_start_ns:Int64}}
              AND start_ns < {{scan_end_ns:Int64}} AND is_deleted = 0
            GROUP BY project_id, trace_id
        ) AS traces
        WHERE root_start_ns >= {{window_start_ns:Int64}}
          AND root_start_ns < {{window_end_ns:Int64}}
        GROUP BY project_id
        ORDER BY project_id_text
        """  # noqa: S608 - fragments built in code; values are bound
        return sql, params


def run_summary_rows(rows: Iterable[Mapping[str, Any]]) -> list[Row]:
    """The rows with ``last_run_at`` as a UTC datetime."""
    return timed_rows(rows, ("last_run_at",))


RunSummaryQueryBuilderV2 = RunSummaryQueryBuilder

__all__ = [
    "ADDITIVE_SQL",
    "RUN_ERROR_STATUSES",
    "RunSummaryQueryBuilder",
    "RunSummaryQueryBuilderV2",
    "run_summary_rows",
]
