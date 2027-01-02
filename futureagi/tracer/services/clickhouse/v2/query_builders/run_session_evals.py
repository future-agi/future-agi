"""Eval results for a report run's sessions: one eval config's pass rate or
mean score per session, per day and over all of them, in one bounded read.

The eval table comes from ``eval_logger_source()``. Each read is bounded by
the eval config and, on ``created_at``, from the run's window start to
``EVAL_LATE_DAYS`` past its end, so an eval written after the window of a
session inside it still counts. Only the run's sessions count: session-level
rows match on ``trace_session_id``, and trace- and span-level rows reach
their session through the project's spans, bounded by project, the run's
window itself and the same session ids. The eval table has no project
column, so the caller checks each config belongs to the run's project first.
"""

from datetime import timedelta

from tracer.services.clickhouse.eval_logger_table import (
    eval_completed_predicate,
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.v2.query_builders.why_events import naive_utc

# Ceilings for one read: the application read policy clears client-side caps.
MAX_READ_BYTES = 2 * 1024**3
MAX_RESULT_ROWS = 50_000

# An eval is often written after the window of the session it answers: a
# session answered once it goes quiet, or an eval run later over a report's
# sessions. Eval rows are read up to this many days past the window's end; an
# eval written later is not counted. The session and span bounds keep the
# rows to the run's own sessions.
# What the bound saves depends on the eval table. tracer_eval_logger_v2 is
# ordered by config, then created_at, so there it limits the rows scanned.
# The default tracer_eval_logger is ordered by trace first and partitioned by
# month of created_at, so there it skips whole months only, and the extra
# days can add a month's partition to a read. A larger value reads more and
# makes the MAX_READ_BYTES cap, which the view answers with a 503, more likely
# to stop the read.
EVAL_LATE_DAYS = 30

# Eval output type -> the value the dashboard's eval graph plots, in percent
# (eval_metrics.py). Follows the dashboard, not the Why series, which counts
# only completed rows with an output (why_series.EVAL_COUNTED).
EVAL_VALUES = {
    PASS_FAIL: "avgIf(if(output_bool = 1, 100.0, 0.0),"
    " output_bool IS NOT NULL AND row_completed)",
    SCORE: "avg(output_float) * 100",
}
OUTPUTS = frozenset(EVAL_VALUES)

# group_by_use_nulls leaves the key a grouping set does not hold NULL, so a
# row says which total it is: (session, NULL) per session, (NULL, day) per
# day and (NULL, NULL) over every session.
STATEMENT_SETTINGS = """
    SETTINGS group_by_use_nulls = 1,
        max_bytes_to_read = %(read_bytes)s, read_overflow_mode = 'throw',
        max_result_rows = %(result_rows)s, result_overflow_mode = 'throw'"""

_SESSION_IDS = "(SELECT arrayJoin(CAST(%(session_ids)s, 'Array(UUID)')))"


def run_session_evals_query(
    project_id, config_id, output, session_ids, start, end
) -> tuple[str, dict]:
    """One eval config over a run's sessions, in ``[start, end)``.

    The sessions and their spans are those of ``[start, end)``; their eval
    rows are read from ``start`` to ``EVAL_LATE_DAYS`` past ``end``.
    ``value`` is the pass rate of a pass/fail eval, or the mean score of a
    score eval, in percent; ``units`` counts every live row, as the
    dashboard does. Rows come out per session (``day`` NULL), per UTC day
    of the eval row (``session_id`` NULL; a late eval's day can fall after
    ``end``) and once over all (both NULL).

    The newest version of each eval row is kept without ``FINAL``: the
    config and window prune first, then ``LIMIT 1 BY id``; the live and
    completed predicates are read on that newest version, so an older live
    version never comes back. A span links a trace to its session only while
    its newest version is not deleted.
    """
    if output not in EVAL_VALUES:
        raise ValueError(f"Unsupported eval output: {output}")
    table, live = eval_logger_source(include_cdc_tombstone_guard=True)
    completed = eval_completed_predicate(table)
    version = eval_logger_version_column(table)
    sql = f"""
    WITH run_traces AS (
        SELECT trace_id, any(span_session_id) AS session_id
        FROM (
            SELECT trace_id, id,
                argMax(toString(trace_session_id), _version) AS span_session_id
            FROM spans
            PREWHERE project_id = %(project_id)s
              AND start_time >= %(start)s AND start_time < %(end)s
            WHERE trace_session_id IN {_SESSION_IDS}
            GROUP BY trace_id, id
            HAVING argMax(is_deleted, _version) = 0
        )
        GROUP BY trace_id
    )
    SELECT session_id, day,
        ifNotFinite({EVAL_VALUES[output]}, NULL) AS value, count() AS units
    FROM (
        SELECT
            if(latest.target_type = 'session',
               toString(latest.trace_session_id),
               run_traces.session_id) AS session_id,
            toStartOfDay(latest.created_at, 'UTC') AS day,
            latest.output_bool AS output_bool,
            latest.output_float AS output_float,
            latest.row_completed AS row_completed
        FROM (
            SELECT id, created_at, target_type, trace_id, trace_session_id,
                output_bool, output_float,
                ({live}) AS row_live, ({completed}) AS row_completed
            FROM {table}
            PREWHERE custom_eval_config_id = toUUID(%(config_id)s)
              AND created_at >= %(start)s AND created_at < %(evals_end)s
            WHERE (target_type = 'session'
                   AND trace_session_id IN {_SESSION_IDS})
               OR (target_type IN ('span', 'trace')
                   AND toString(trace_id) IN (SELECT trace_id FROM run_traces))
            ORDER BY {version} DESC
            LIMIT 1 BY id
        ) AS latest
        LEFT JOIN run_traces ON toString(latest.trace_id) = run_traces.trace_id
        WHERE latest.row_live
    )
    GROUP BY GROUPING SETS ((session_id), (day), ())
    ORDER BY session_id, day{STATEMENT_SETTINGS}
    """  # noqa: S608 - fragments built in code; values are bound
    params = {
        "project_id": str(project_id),
        "config_id": str(config_id),
        "session_ids": [str(session_id) for session_id in session_ids],
        "start": naive_utc(start),
        "end": naive_utc(end),
        "evals_end": naive_utc(end + timedelta(days=EVAL_LATE_DAYS)),
        "read_bytes": MAX_READ_BYTES,
        "result_rows": MAX_RESULT_ROWS,
    }
    return sql, params
