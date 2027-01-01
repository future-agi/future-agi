"""Bounded read of one project's root spans, for scoring traces already sent.

A "traces I already have" run reads the ROOT spans (no parent) of ONE Observe
project, optionally inside a time window and an attribute-equality filter, and
needs from each its identity, start time, latency, token usage, input/output
text, status and attributes. It returns at most ``limit`` rows (callers pass
their cap + 1 to detect an overflow).

The read has two steps, so its cost follows the cap and not the project's
traffic:

1. ``build_root_spans_query`` finds the identities of the live root spans,
   oldest first, at most ``limit``. It groups only the light columns (parent,
   tombstone, the filtered attributes) and only for span ids that have a
   parentless version in the window; it never reads input, output or
   attributes_extra.
2. ``build_root_span_content_query`` reads the content of those identities,
   in batches of ``HYDRATE_BATCH_SIZE`` exact physical identities (as
   ``trace_root_reads`` hydrates a root).

When step 1 reaches ``limit`` the read is an overflow: its identities are
returned without content and step 2 never runs.

Rules match ``trace_root_reads``: a span's latest version wins, a tombstone is
never resurrected, and a root is a span whose latest parent id is empty. A
statement that fails on a read budget or a query error fails the read closed
(``TraceDetailReadUnavailable``). Reads never write.

All statements of one read share one wall (``ROOT_SPANS_WALL_MS``): each is sent
with the time left on it as the server's own limit, and none is sent after it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from tracer.services.clickhouse.read_budget import (
    ReadDeadline,
    WallCappedAnalytics,
    is_clickhouse_query_error,
    is_read_budget_error,
)
from tracer.services.clickhouse.v2.trace_detail_reads import (
    TraceDetailReadUnavailable,
    _Analytics,
    _read_settings,
)

MAX_ATTRIBUTE_FILTERS = 10
HYDRATE_BATCH_SIZE = 200
# One read is up to 26 statements over a window the caller chose. The wall is far
# above a normal read, so it stops only one whose caller is no longer waiting.
ROOT_SPANS_WALL_MS = 120_000
_MIN_STATEMENT_MS = 25
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class AttributeEquals:
    key: str
    value: str


@dataclass(frozen=True)
class RootSpanIdentity:
    """One physical root span version: (trace id, span id, start in us)."""

    trace_id: str
    span_id: str
    start_us: int

    @property
    def start_time(self) -> datetime:
        return _EPOCH + timedelta(microseconds=self.start_us)


def build_root_spans_query(
    *,
    project_id: str,
    start: datetime | None,
    end: datetime | None,
    filters: tuple[AttributeEquals, ...],
    limit: int,
) -> tuple[str, dict[str, Any]]:
    """The identities of the live root spans of one project, oldest first."""
    params: dict[str, Any] = {
        "trace_run_project_id": project_id,
        "trace_run_limit": limit,
    }
    window = ["project_id = %(trace_run_project_id)s"]
    if start is not None:
        window.append("start_time >= %(trace_run_start)s")
        params["trace_run_start"] = start
    if end is not None:
        window.append("start_time < %(trace_run_end)s")
        params["trace_run_end"] = end
    prewhere = " AND ".join(window)
    matches = ""
    conditions = ["latest_is_deleted = 0", "latest_parent_span_id = ''"]
    for index, flt in enumerate(filters):
        key, value = f"trace_run_fk{index}", f"trace_run_fv{index}"
        params[key], params[value] = flt.key, flt.value
        matches += (
            ",\n                argMax("
            f"(mapContains(attrs_string, %({key})s) "
            f"AND attrs_string[%({key})s] = %({value})s) "
            f"OR (mapContains(attrs_number, %({key})s) "
            f"AND toString(attrs_number[%({key})s]) = %({value})s), "
            f"_version) AS latest_match_{index}"
        )
        conditions.append(f"latest_match_{index} = 1")
    return (
        f"""
        SELECT
            grouped_trace_id AS trace_id,
            grouped_id AS id,
            toUnixTimestamp64Micro(grouped_start_time) AS start_us
        FROM (
            SELECT
                trace_id AS grouped_trace_id,
                id AS grouped_id,
                start_time AS grouped_start_time,
                argMax(tuple(parent_span_id), _version).1 AS latest_parent_span_id,
                argMax(is_deleted, _version) AS latest_is_deleted{matches}
            FROM spans
            PREWHERE {prewhere}
              AND id IN (
                  SELECT id
                  FROM spans
                  PREWHERE {prewhere}
                  WHERE parent_span_id = '' AND is_deleted = 0
              )
            GROUP BY trace_id, id, start_time
        ) AS latest_root_identities
        WHERE {" AND ".join(conditions)}
        ORDER BY grouped_start_time ASC, grouped_id ASC
        LIMIT %(trace_run_limit)s
        """,
        params,
    )


def build_root_span_content_query(
    *, project_id: str, identities: list[RootSpanIdentity]
) -> tuple[str, dict[str, Any]]:
    """The latest content of the given root span identities of one project."""
    return (
        """
        SELECT
            grouped_trace_id AS trace_id,
            grouped_id AS id,
            grouped_start_time AS start_time,
            latest_name AS name,
            latest_status AS status,
            latest_status_message AS status_message,
            latest_latency_ms AS latency_ms,
            latest_prompt_tokens AS prompt_tokens,
            latest_completion_tokens AS completion_tokens,
            latest_total_tokens AS total_tokens,
            latest_input AS input,
            latest_output AS output,
            latest_attributes_extra AS span_attributes,
            latest_attrs_string AS attrs_string,
            latest_attrs_number AS attrs_number,
            latest_attrs_bool AS attrs_bool
        FROM (
            SELECT
                trace_id AS grouped_trace_id,
                id AS grouped_id,
                start_time AS grouped_start_time,
                argMax(tuple(parent_span_id), _version).1 AS latest_parent_span_id,
                argMax(name, _version) AS latest_name,
                argMax(status, _version) AS latest_status,
                argMax(status_message, _version) AS latest_status_message,
                argMax(latency_ms, _version) AS latest_latency_ms,
                argMax(prompt_tokens, _version) AS latest_prompt_tokens,
                argMax(completion_tokens, _version) AS latest_completion_tokens,
                argMax(total_tokens, _version) AS latest_total_tokens,
                argMax(input, _version) AS latest_input,
                argMax(output, _version) AS latest_output,
                argMax(tuple(attributes_extra), _version).1
                    AS latest_attributes_extra,
                argMax(attrs_string, _version) AS latest_attrs_string,
                argMax(attrs_number, _version) AS latest_attrs_number,
                argMax(attrs_bool, _version) AS latest_attrs_bool,
                argMax(is_deleted, _version) AS latest_is_deleted
            FROM spans
            PREWHERE project_id = %(trace_run_project_id)s
              AND trace_id IN %(trace_run_trace_ids)s
              AND id IN %(trace_run_span_ids)s
            WHERE toDate(start_time) IN %(trace_run_dates)s
              AND (trace_id, id, toUnixTimestamp64Micro(start_time))
                  IN %(trace_run_identities)s
            GROUP BY trace_id, id, start_time
        ) AS latest_root_spans
        WHERE latest_is_deleted = 0 AND latest_parent_span_id = ''
        ORDER BY grouped_start_time ASC, grouped_id ASC
        LIMIT %(trace_run_content_limit)s
        """,
        {
            "trace_run_project_id": project_id,
            "trace_run_trace_ids": tuple(dict.fromkeys(i.trace_id for i in identities)),
            "trace_run_span_ids": tuple(dict.fromkeys(i.span_id for i in identities)),
            "trace_run_dates": tuple(
                dict.fromkeys(i.start_time.date() for i in identities)
            ),
            "trace_run_identities": tuple(
                (i.trace_id, i.span_id, i.start_us) for i in identities
            ),
            "trace_run_content_limit": len(identities) + 1,
        },
    )


def read_project_root_spans(
    *,
    analytics: _Analytics,
    project_id: str,
    start: datetime | None = None,
    end: datetime | None = None,
    filters: tuple[AttributeEquals, ...] = (),
    limit: int,
    deadline_ms: int = ROOT_SPANS_WALL_MS,
) -> list[dict[str, Any]]:
    """The live root spans of one project, oldest first, at most ``limit``.

    When ``limit`` root spans match, the rows carry only ``trace_id``, ``id``
    and ``start_time``: the caller asked for its cap + 1 to learn that the
    read overflows, and its content is never read.
    """
    if not project_id:
        return []
    if len(filters) > MAX_ATTRIBUTE_FILTERS:
        raise ValueError("too many span filters")
    limit = max(1, int(limit))
    project_id = str(project_id)
    capped = WallCappedAnalytics(
        analytics, ReadDeadline.start(deadline_ms), floor_ms=_MIN_STATEMENT_MS
    )

    def execute(query: str, params: dict[str, Any], *, max_rows: int) -> list[dict]:
        try:
            result = capped.execute_ch_query(
                query,
                params,
                timeout_ms=deadline_ms,
                settings=_read_settings(max_rows),
            )
        except Exception as exc:
            if is_read_budget_error(exc):
                raise TraceDetailReadUnavailable("read_budget_exceeded") from None
            if is_clickhouse_query_error(exc):
                raise TraceDetailReadUnavailable("clickhouse_query_failed") from None
            raise
        return [dict(row) for row in (result.data or [])]

    query, params = build_root_spans_query(
        project_id=project_id,
        start=start,
        end=end,
        filters=tuple(filters),
        limit=limit,
    )
    # The SQL LIMIT bounds this result. No row cap is sent: ClickHouse may
    # apply max_result_rows to the candidate-id subquery as well, which holds
    # every root span id of the window.
    identities = [
        RootSpanIdentity(
            trace_id=str(row["trace_id"]),
            span_id=str(row["id"]),
            start_us=int(row["start_us"]),
        )
        for row in execute(query, params, max_rows=0)
    ]
    if len(identities) >= limit:
        return [
            {"trace_id": i.trace_id, "id": i.span_id, "start_time": i.start_time}
            for i in identities
        ]
    rows: list[dict[str, Any]] = []
    for offset in range(0, len(identities), HYDRATE_BATCH_SIZE):
        batch = identities[offset : offset + HYDRATE_BATCH_SIZE]
        query, params = build_root_span_content_query(
            project_id=project_id, identities=batch
        )
        rows.extend(execute(query, params, max_rows=params["trace_run_content_limit"]))
    return rows


__all__ = [
    "HYDRATE_BATCH_SIZE",
    "MAX_ATTRIBUTE_FILTERS",
    "AttributeEquals",
    "RootSpanIdentity",
    "build_root_span_content_query",
    "build_root_spans_query",
    "read_project_root_spans",
]
