"""One hourly aggregate-state source for every unfiltered span-metric read.

Both unfiltered read paths — the Observe system-metric graph and the dashboard
time-series widgets — used to read ``spans_hourly_rollup``, an
``AggregatingMergeTree`` fed by a materialized view that fires once per insert
*delivery*.  ``spans`` is a ``ReplacingMergeTree``: a replayed batch collapses
back to one row per dedup key at merge time, but a delivered ``countState()``
can never be retracted, so the rollup keeps counting deliveries the base table
no longer holds.  Measured on production, the unfiltered graphs read up to
3.5x the base table's rows across a month and 1.70x across the trailing year
for the highest-volume tenant, while every filtered graph — which reads
``spans`` — showed the smaller, correct number.

``spans`` already carries aggregate projections keyed on ``(project_id,
toStartOfHour(start_time), ...)``.  A projection lives *inside* the table and
is rebuilt with the part it belongs to (``deduplicate_merge_projection_mode =
'rebuild'``), so a replayed batch stops counting once its parts are merged,
instead of counting forever.  Measured against the base table on the months
where the rollup is wrong, it agrees exactly.

That is agreement with the merged parts, not with the latest live row.  A
projection is per part: it applies no latest-version reduction and cannot
filter ``is_deleted``.  So this source is an approximation, and every caller
publishes it with ``query_exact`` false:

* Until a merge, every version of a corrected row is counted, each at its own
  values.
* ``ReplacingMergeTree(_version, is_deleted)`` keeps the tombstone as the
  surviving row of an ordinary merge (the table does not enable delete
  cleanup), so a deleted row is counted at its tombstone's values even after
  ``OPTIMIZE ... FINAL``.

``test_hourly_aggregate_state_exactness_ch25`` pins both on a real
ClickHouse against the ``FINAL ... is_deleted = 0`` answer.

Why the aggregates below are written as ``-State`` rather than plainly: a
``PROJECTION`` body applies ``-State`` implicitly, and these projections were
declared with a second explicit one.  They therefore store
``AggregateFunction(countState)``, not ``AggregateFunction(count)``.  A query
asking for ``count()`` looks for ``AggregateFunction(count)`` and can never
match; a query asking for ``countState()`` matches immediately.  The caller
applies the paired ``-Merge`` combinator on top of this source.

Three details are load-bearing and must not be "tidied":

* No ``toInt64()`` around the token columns.  The retired rollup's view body
  cast them; the projections store ``sumState`` over the raw ``Int32``, and a
  cast makes the aggregate signature stop matching.
* The window is exact at its edges and still reads the projection for every
  whole hour.  The projection is keyed on ``toStartOfHour(start_time)``, and
  a predicate must sit on that key expression for it to match, so the whole
  hours are filtered there, between the start rounded up and the end rounded
  down to the hour (constant expressions of the bound parameters).  The two
  partial hours at the edges, ``[start, aligned_start)`` and ``[aligned_end,
  end)``, are aggregated from raw rows with the same state columns and
  unioned in, so a window that is not hour-aligned counts exactly the spans
  with ``start_time`` in ``[start, end)``, the rows the list shows.  Bounds
  are whole seconds: the driver renders a datetime without microseconds, so a
  sub-second bound is floored, as it was before the edges were split.  The
  edge read also carries redundant bounds on ``toStartOfHour(start_time)`` so
  the primary key prunes it to the edge hours.  A window
  inside one hour reads only the first edge range; an aligned one has no
  edge rows.
* ``status`` is in the ``GROUP BY`` so ``error_rate`` can be merged
  conditionally, and ``countState()`` is always selected so the shape is
  constant regardless of which metrics the caller asks for.

Nothing here names a projection, deliberately.  The optimiser chooses, and
with a real ``WHERE`` the cost model may legitimately prefer a different one
of the projections on ``spans``; all of them are maintained inside the same
table and see the same merged parts.  Write the shape, not the target.

One semantic the projections cannot express: ``is_deleted``.  It is not a
projection column, so a predicate on it would stop the query matching, and
merging does not clear a tombstone: it is the row a merge keeps.  The states
alone therefore count a deleted span, and count a span that moved to another
hour, service or type under its old key as well as its new one.

A caller that must leave those out reads the hours holding a tombstone from
the spans themselves.  ``deleted_hours_query`` finds them (nothing but index
analysis where there is none), ``hours_to_replay`` keeps as many as one read
can afford, and ``hourly_aggregate_state_source`` leaves those hours out of
both halves above and adds them back from each span's latest live version.
The arithmetic holds per hour, because every version of a sort key shares its
hour:

* a deleted span leaves its tombstone in its hour, which is replayed, and the
  replay drops it;
* a span moved to another hour leaves a tombstone in the hour it left, which
  is replayed and drops it, and one live row in its new hour, counted once;
* a span written again after its deletion is the newest version of its key: the
  replay counts it once, and once merged it has replaced the tombstone, so its
  hour is read from the states again.

A span that was only updated leaves no tombstone and is counted per version
until a merge, as above.
"""

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

SPANS_TABLE = "spans"
TRACE_COUNT_ROLLUP_TABLE = "trace_count_rollup"

# The most hours one read replays from the spans, and the most stored rows those
# hours may hold together. The hours are written into the statement three times,
# about 130 KB of ClickHouse's 256 KiB limit, and the replay reads narrow columns
# only. Hours past either limit keep their hourly states, deleted spans included.
EXACT_HOURS_LIMIT = 2_000
EXACT_HOURS_MAX_SPANS = 10_000_000

# The aggregate-state aliases below intentionally reuse the retired rollup's
# column names so every ``*Merge()`` expression at the call sites is unchanged.
HOURLY_STATE_ALIASES = (
    "n",
    "cost_sum",
    "total_tokens_sum",
    "prompt_tokens_sum",
    "completion_tokens_sum",
    "latency_q",
)

# Merge-side expression for the share of ERROR spans in a bucket, paired with
# the ``status`` key this source keeps in its ``GROUP BY``.
ERROR_RATE_MERGE_EXPRESSION = (
    "countMergeIf(n, status = 'ERROR') * 100.0 / greatest(countMerge(n), 1)"
)


def hourly_aggregate_state_source(
    project_predicate: str,
    *,
    table: str = SPANS_TABLE,
    start_param: str = "start_date",
    end_param: str = "end_date",
    exact_hours_param: str = "",
) -> str:
    """Return the parenthesised hourly aggregate-state subquery over *table*.

    Args:
        project_predicate: A code-owned project scope, e.g.
            ``project_id = %(project_id)s`` or ``project_id IN %(project_ids)s``,
            optionally ANDed with row filters whose keys and values are bound
            parameters. No request value is interpolated here by any caller.
            A filter on a column outside the projection key stops the whole
            hours matching the projection, so both halves then read raw rows.
        table: Physical span table. Only the default carries the projections.
        start_param: Name of the inclusive window-start query parameter.
        end_param: Name of the exclusive window-end query parameter.
        exact_hours_param: Name of the parameter holding the hours to read from
            each span's latest live version instead (``hours_to_replay``), or
            empty for none. The replay applies *project_predicate* before it
            picks a version, so with hours it must be a project scope alone.

    Returns:
        A subquery emitting rows per ``(project_id, hour, status)`` whose
        metric columns are aggregate *states*, to be combined by the caller
        with the matching ``-Merge`` combinators.  Whole hours of the window
        come from the hourly projection; the partial hours at either edge come
        from raw rows, so the window is ``[start, end)`` at whole-second
        precision: sub-second bounds are floored to the second, so
        ``[10:15:00.700, 14:15:00.300)`` reads ``[10:15:00, 14:15:00)``.  An
        edge hour appears only in the raw half, never in both.
    """

    whole_hours = _whole_hours_predicate(
        "toStartOfHour(start_time)", start_param, end_param
    )
    edge_rows = _edge_rows_predicate(start_param, end_param)
    replayed_hours = ""
    if exact_hours_param:
        # On the projection's own key, so the whole hours still match it.
        other_hours = (
            "\n              AND toStartOfHour(start_time)"
            f" NOT IN %({exact_hours_param})s"
        )
        whole_hours += other_hours
        edge_rows += other_hours
        replayed_hours = _latest_live_hours(
            project_predicate,
            table=table,
            hours_param=exact_hours_param,
            start_param=start_param,
            end_param=end_param,
        )
    columns = """
                project_id,
                toStartOfHour(start_time) AS hour,
                status,
                countState() AS n,
                sumState(cost) AS cost_sum,
                sumState(total_tokens) AS total_tokens_sum,
                sumState(prompt_tokens) AS prompt_tokens_sum,
                sumState(completion_tokens) AS completion_tokens_sum,
                quantilesTDigestState(0.5, 0.95, 0.99)(latency_ms) AS latency_q"""

    return f"""(
            SELECT{columns}
            FROM {table}
            WHERE {project_predicate}
              AND {whole_hours}
            GROUP BY project_id, hour, status
            UNION ALL
            SELECT{columns}
            FROM {table}
            WHERE {project_predicate}
              AND {edge_rows}
            GROUP BY project_id, hour, status{replayed_hours}
        )"""


def _latest_live_hours(
    project_predicate: str,
    *,
    table: str,
    hours_param: str,
    start_param: str,
    end_param: str,
) -> str:
    """Return the ``UNION ALL`` branch replaying the hours in *hours_param*.

    Each span is read at its latest version (``FINAL``) over whole hours, so
    every version of its sort key is in the read; the window and the deletion
    mark apply to the version chosen. The singleton ``ARRAY JOIN`` keeps that
    version's columns together, so no filter reaches the rows before one is
    chosen and an older live version never counts. The columns are those of the
    other two branches, over the raw types.
    """

    window_start, window_end, _, _ = _window_bounds(start_param, end_param)
    return f"""
            UNION ALL
            SELECT
                winner.1 AS project_id,
                toStartOfHour(winner.2) AS hour,
                winner.4 AS status,
                countState() AS n,
                sumState(winner.5) AS cost_sum,
                sumState(winner.6) AS total_tokens_sum,
                sumState(winner.7) AS prompt_tokens_sum,
                sumState(winner.8) AS completion_tokens_sum,
                quantilesTDigestState(0.5, 0.95, 0.99)(winner.9) AS latency_q
            FROM (
                SELECT tuple(project_id, start_time, is_deleted, status, cost,
                             total_tokens, prompt_tokens, completion_tokens,
                             latency_ms) AS span_state
                FROM {table} FINAL
                PREWHERE {project_predicate}
                  AND toStartOfHour(start_time) IN %({hours_param})s
            )
            ARRAY JOIN [span_state] AS winner
            WHERE winner.2 >= {window_start}
              AND winner.2 < {window_end}
              AND winner.3 = 0
            GROUP BY project_id, hour, status"""


def deleted_hours_query(
    project_predicate: str,
    *,
    table: str = SPANS_TABLE,
    start_param: str = "start_date",
    end_param: str = "end_date",
) -> str:
    """Return the statement listing the window's hours that hold a tombstone.

    One row per hour, the most recent first and at most ``EXACT_HOURS_LIMIT``:
    ``deleted_hour``, the hour as UTC text, and ``stored_spans``, the rows
    *table* stores for it, for ``hours_to_replay``. The inner lookup is bounded
    by the project, the window's hours and ``is_deleted``, whose minmax index
    leaves only the granules holding a tombstone; the counts come from the
    hourly projection of the hours it finds.
    """

    window_start, window_end, _, _ = _window_bounds(start_param, end_param)
    return f"""
        SELECT toString(hour) AS deleted_hour, countMerge(n) AS stored_spans
        FROM (
            SELECT project_id, toStartOfHour(start_time) AS hour, countState() AS n
            FROM {table}
            WHERE {project_predicate}
              AND toStartOfHour(start_time) IN (
                  SELECT toStartOfHour(start_time)
                  FROM {table}
                  WHERE {project_predicate}
                    AND toStartOfHour(start_time) >= toStartOfHour({window_start})
                    AND toStartOfHour(start_time) < {window_end}
                    AND is_deleted = 1
              )
            GROUP BY project_id, hour
        )
        GROUP BY hour
        ORDER BY hour DESC
        LIMIT {EXACT_HOURS_LIMIT}
    """


def hours_to_replay(rows: Iterable[Mapping[str, Any]]) -> tuple[datetime, ...]:
    """Return the hours of a ``deleted_hours_query`` answer one read replays.

    The most recent first, each taken where the rows it stores still fit what is
    left of ``EXACT_HOURS_MAX_SPANS``. They are naive UTC datetimes: a long list
    of strings would leave the statement for a table of text
    (``externalize_id_sets``), and the hour key would be compared as text.
    """

    hours: list[datetime] = []
    left = EXACT_HOURS_MAX_SPANS
    for row in rows:
        stored = int(row["stored_spans"])
        if stored <= left:
            left -= stored
            hours.append(datetime.fromisoformat(str(row["deleted_hour"])))
    return tuple(hours)


def trace_count_state_source(
    project_predicate: str,
    *,
    table: str = SPANS_TABLE,
    rollup_table: str = TRACE_COUNT_ROLLUP_TABLE,
    start_param: str = "start_date",
    end_param: str = "end_date",
) -> str:
    """Return the parenthesised hourly trace-count state subquery.

    The same window split as :func:`hourly_aggregate_state_source`, so a
    widget's span metrics and trace count cover the same ``[start, end)``.
    Whole hours come from *rollup_table*, keyed on ``(project_id, hour)``;
    the partial edge hours are aggregated from the root spans of *table* with
    the rollup's own view body: ``uniqExactState(trace_id)`` over rows with
    ``is_deleted = 0`` and an empty or null ``parent_span_id``, at
    ``toStartOfHour(start_time)``.  ``trace_id`` is ``String`` on the span
    table, so the raw state is ``AggregateFunction(uniqExact, String)``, the
    rollup column's type; ``hour`` is cast to the rollup column's
    ``DateTime('UTC')`` so both halves of the ``UNION ALL`` agree.

    Like the span states this is not latest-live: the rollup's view fires per
    insert and never retracts a root later deleted, while the raw edge stops
    counting a deleted root once the tombstone has replaced it in a merge.

    Args:
        project_predicate: A code-owned project scope, as for
            :func:`hourly_aggregate_state_source`.
        table: Physical span table the rollup's view reads.
        rollup_table: Hourly trace-count rollup table.
        start_param: Name of the inclusive window-start query parameter.
        end_param: Name of the exclusive window-end query parameter.

    Returns:
        A subquery emitting ``(project_id, hour, uniq_traces_state)`` rows, to
        be combined by the caller with ``uniqExactMerge``.  Bounds are whole
        seconds, as for the span states.
    """

    whole_hours = _whole_hours_predicate("hour", start_param, end_param)
    edge_rows = _edge_rows_predicate(start_param, end_param)
    return f"""(
            SELECT project_id, hour, uniq_traces_state
            FROM {rollup_table}
            WHERE {project_predicate}
              AND {whole_hours}
            UNION ALL
            SELECT
                project_id,
                toDateTime(toStartOfHour(start_time), 'UTC') AS hour,
                uniqExactState(trace_id) AS uniq_traces_state
            FROM {table}
            WHERE {project_predicate}
              AND is_deleted = 0
              AND (parent_span_id = '' OR parent_span_id IS NULL)
              AND {edge_rows}
            GROUP BY project_id, hour
        )"""


def _window_bounds(start_param: str, end_param: str) -> tuple[str, str, str, str]:
    """Return the window and its hour-aligned inner bounds as SQL expressions.

    ``(start, end, aligned_start, aligned_end)``: the bound parameters as
    whole-second ``DateTime('UTC')`` values, the first whole hour at or after
    the start, and the start of the hour holding the end.
    """

    window_start = f"toDateTime(%({start_param})s, 'UTC')"
    window_end = f"toDateTime(%({end_param})s, 'UTC')"
    # First whole hour at or after the start (whole-second values, so adding
    # 3599 s before truncating rounds up and leaves an aligned start alone;
    # a sub-second input is floored to the second first).
    aligned_start = f"toStartOfHour({window_start} + toIntervalSecond(3599))"
    aligned_end = f"toStartOfHour({window_end})"
    return window_start, window_end, aligned_start, aligned_end


def _whole_hours_predicate(hour_key: str, start_param: str, end_param: str) -> str:
    """Return the predicate on *hour_key* selecting the window's whole hours."""

    _, _, aligned_start, aligned_end = _window_bounds(start_param, end_param)
    return (
        f"{hour_key} >= {aligned_start}\n              AND {hour_key} < {aligned_end}"
    )


def _edge_rows_predicate(start_param: str, end_param: str) -> str:
    """Return the raw-row predicate selecting the window's partial edge hours.

    ``[start, least(aligned_start, end))`` and ``[greatest(aligned_end,
    aligned_start), end)``, with redundant bounds on
    ``toStartOfHour(start_time)`` so the primary key prunes to the edge hours.
    """

    window_start, window_end, aligned_start, aligned_end = _window_bounds(
        start_param, end_param
    )
    return f"""toStartOfHour(start_time) >= toStartOfHour({window_start})
              AND toStartOfHour(start_time) <= toStartOfHour({window_end})
              AND (
                (start_time >= {window_start}
                  AND start_time < least({aligned_start}, {window_end}))
                OR (start_time >= greatest({aligned_end}, {aligned_start})
                  AND start_time < {window_end})
              )"""
