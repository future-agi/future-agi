"""Run summary of Observe projects over one window, in one statement.

A run is a trace whose root starts in ``[window_start, window_end)``; it is
represented by its earliest live root span (``parent_span_id = ''``), exactly
like the public daily trace metrics. Its error, latency and start come from
that root; its estimated USD total from every live, additive span of the trace
in the same project. Spans are read through the span-list builder's
latest-state collapse (``argMax(tuple(...), _version)`` over the
ReplacingMergeTree key), so duplicate stored rows and tombstones never count.

Every project is a row of the same statement (``project_id IN
%(project_ids)s ... GROUP BY project_id``): the batch form costs one
ClickHouse query whatever the number of projects.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)
from tracer.services.public_query.builder import _ADDITIVE_SQL, _epoch_us

# The trace list's error statuses: its status filter accepts exactly these,
# compared case-insensitively.
RUN_ERROR_STATUSES = ("ERROR", "ERRORED", "FAILED")


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


class RunSummaryQueryBuilderV2(SpanListQueryBuilderV2):
    """Per-project runs, errors, root latency, estimated USD and last run."""

    def __init__(
        self,
        *,
        project_ids: list[str],
        window_start: datetime,
        window_end: datetime,
    ) -> None:
        if not project_ids:
            raise ValueError("a run summary needs at least one project")
        super().__init__(project_ids=[str(project_id) for project_id in project_ids])
        self.window_start = window_start
        self.window_end = window_end

    def build(self, *args: Any, **kwargs: Any) -> tuple[str, dict[str, Any]]:
        return self.build_run_summary()

    def build_run_summary(self) -> tuple[str, dict[str, Any]]:
        # ``start_date``/``end_date`` scope the latest-state source by start
        # hour; the exact half-open window is applied to the root below, as
        # epoch microseconds so the driver cannot shift it to the server zone.
        self.params["start_date"] = _naive_utc(self.window_start)
        self.params["end_date"] = _naive_utc(self.window_end)
        self.params["run_summary_start_us"] = _epoch_us(self.window_start)
        self.params["run_summary_end_us"] = _epoch_us(self.window_end)
        self.params["run_error_statuses"] = RUN_ERROR_STATUSES
        root = "parent_span_id = ''"
        root_order = "tuple(start_time, id)"
        body = f"""
        SELECT toString(project_id) AS project_id_text,
               count() AS runs,
               countIf(upper(root_status) IN %(run_error_statuses)s) AS errors,
               quantileExact(0.5)(root_latency_ms) AS latency_p50,
               quantileExact(0.95)(root_latency_ms) AS latency_p95,
               max(root_start_time) AS last_run_at,
               sum(usd_span_count) AS usd_span_count,
               sum(usd_total) AS usd_total
        FROM (
            SELECT project_id,
                   trace_id,
                   countIf({root}) AS root_rows,
                   argMinIf(start_time, {root_order}, {root}) AS root_start_time,
                   argMinIf(latency_ms, {root_order}, {root}) AS root_latency_ms,
                   argMinIf(status, {root_order}, {root}) AS root_status,
                   countIf({_ADDITIVE_SQL} AND cost > 0) AS usd_span_count,
                   sumIf(cost, {_ADDITIVE_SQL}) AS usd_total
            FROM {{source}}
            {self.project_where()}
            GROUP BY project_id, trace_id
            HAVING root_rows > 0
        ) AS run_summary_traces
        WHERE toUnixTimestamp64Micro(root_start_time) >= %(run_summary_start_us)s
          AND toUnixTimestamp64Micro(root_start_time) < %(run_summary_end_us)s
        GROUP BY project_id
        {self._FILTER_READ_SETTINGS}
        """
        source = self._normal_span_source_sql(consumer_sql=body)
        return body.replace("{source}", source, 1), self.params
