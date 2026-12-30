"""Eval results for a report run's sessions: one eval config's pass rate or
mean score per session, per day and over all of them, in one bounded read.

Each read is bounded by the eval config and, on when the eval row was made,
from the run's window start to ``EVAL_LATE_DAYS`` past its end, so an eval
written after the window of a session inside it still counts. Only the run's
sessions count: session-level rows match on their session, and trace- and
span-level rows reach their session through the project's spans, bounded by
project, the run's window itself and the same session ids. The eval table has
no project column, so the caller checks each config belongs to the run's
project first.

TrajectDB has no ``GROUPING SETS``: the three totals are three groupings of
one relation, joined with ``UNION ALL`` and told apart by ``level``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import timedelta
from typing import Any

from tracer.services.trajectdb.query_builders.why_events import (
    DAY_NS,
    PASS_FAIL,
    SCORE,
    SPAN_SCOPE,
    STATEMENT_BOUNDS,
    Row,
    Statement,
    bounded_params,
    bucket_sql,
    eval_rows_sql,
    eval_window_sql,
    timed_rows,
    to_ns,
)

# An eval is often written after the window of the session it answers: a
# session answered once it goes quiet, or an eval run later over a report's
# sessions. Eval rows are read up to this many days past the window's end; an
# eval written later is not counted.
EVAL_LATE_DAYS = 30

# Eval output type -> the value the dashboard's eval graph plots, in percent.
# Follows the dashboard, not the Why series, which counts only completed rows
# with an output (``why_events.EVAL_COUNTED``).
EVAL_VALUES = {
    PASS_FAIL: "avgIf(if(output_bool, 100.0, 0.0),"
    " output_bool IS NOT NULL AND row_completed)",
    SCORE: "avgIf(output_float, isFinite(ifNull(output_float, 0))) * 100",
}
OUTPUTS = frozenset(EVAL_VALUES)
# What a row totals. ``session_id`` and ``day`` are NULL where it does not
# group by them.
SESSION, DAY, TOTAL = "session", "day", "total"


def run_session_evals_query(
    project_id, config_id, output, session_ids, start, end
) -> Statement:
    """One eval config over a run's sessions, in ``[start, end)``.

    ``value`` is the pass rate of a pass/fail eval, or the mean score of a
    score eval, in percent; ``units`` counts every live row, as the dashboard
    does. Rows come out per session (``level`` 'session', ``day`` NULL), per
    UTC day of the eval row ('day', ``session_id`` NULL; a late eval's day can
    fall after ``end``) and once over all ('total', both NULL; no row when
    nothing was scored). Read them with ``run_session_evals_rows``.
    """
    if output not in EVAL_VALUES:
        raise ValueError(f"Unsupported eval output: {output}")
    totals = f"{EVAL_VALUES[output]} AS value, count() AS units"
    evals = eval_rows_sql(eval_window_sql(end="evals_end_ns"))
    sql = f"""
    WITH run_traces AS (
        SELECT trace_id AS run_trace, min(trace_session_id) AS run_session
        FROM spans
        WHERE {SPAN_SCOPE} AND trace_session_id IN {{session_ids:Array(String)}}
        GROUP BY run_trace
    ), scored AS (
        SELECT if(e.target_type = 'session', e.eval_session, r.run_session)
                AS scored_session,
            {bucket_sql(DAY_NS, "e.created_ns")} AS scored_day,
            e.output_bool AS output_bool, e.output_float AS output_float,
            e.row_completed AS row_completed
        FROM {evals} AS e
        LEFT JOIN run_traces AS r ON r.run_trace = e.eval_trace
        WHERE (e.target_type = 'session'
                AND e.eval_session IN {{session_ids:Array(String)}})
           OR (e.target_type IN ('span', 'trace') AND r.run_session IS NOT NULL)
    )
    SELECT level, session_id, day, value, units FROM (
        SELECT '{SESSION}' AS level, scored_session AS session_id,
            CAST(NULL AS Nullable(Int64)) AS day, {totals}
        FROM scored GROUP BY scored_session
        UNION ALL
        SELECT '{DAY}' AS level, CAST(NULL AS Nullable(String)) AS session_id,
            scored_day AS day, {totals}
        FROM scored GROUP BY scored_day
        UNION ALL
        SELECT '{TOTAL}' AS level, CAST(NULL AS Nullable(String)) AS session_id,
            CAST(NULL AS Nullable(Int64)) AS day, {totals}
        FROM scored HAVING count() > 0
    ) AS totals
    ORDER BY level, session_id, day{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    params = bounded_params(project_id, start, end)
    params["config_id"] = str(config_id)
    params["session_ids"] = [str(session_id) for session_id in session_ids]
    params["evals_end_ns"] = to_ns(end + timedelta(days=EVAL_LATE_DAYS))
    return sql, params


def run_session_evals_rows(rows: Iterable[Mapping[str, Any]]) -> list[Row]:
    """The rows with ``day`` as a UTC datetime, ``None`` where not by day."""
    return timed_rows(rows, ("day",))


__all__ = [
    "EVAL_LATE_DAYS",
    "EVAL_VALUES",
    "OUTPUTS",
    "run_session_evals_query",
    "run_session_evals_rows",
]
