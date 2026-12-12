"""Read-only metric series for change explanations, one point per hour or day.

System metrics read the spans hourly aggregate states, with the same merge
expressions as the dashboard's unfiltered graphs. Eval metrics read the eval
logger table, bounded by one eval config and the window; that table has no
project column, so the caller checks the config belongs to the project first.
Buckets are UTC hours or days, whatever the server's time zone.
"""

from tracer.services.clickhouse.eval_logger_table import (
    eval_completed_predicate,
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.query_builders.hourly_aggregate_states import (
    ERROR_RATE_MERGE_EXPRESSION,
    hourly_aggregate_state_source,
)
from tracer.services.clickhouse.v2.query_builders.why_events import (
    STATEMENT_BOUNDS,
    bounded_params,
)

BUCKETS = {"hour": "toStartOfHour", "day": "toStartOfDay"}
_LATENCY = "(quantilesTDigestMerge(0.5, 0.95, 0.99)(latency_q))"
# metric id -> (merge expression, unit)
SYSTEM_METRICS = {
    "error_rate": (ERROR_RATE_MERGE_EXPRESSION, "%"),
    "latency_p50": (f"{_LATENCY}[1]", "ms"),
    "latency_p95": (f"{_LATENCY}[2]", "ms"),
    "cost": ("sumMerge(cost_sum)", "USD"),
    "span_count": ("countMerge(n)", "spans"),
}
# Eval output type -> the value the dashboard's eval graph plots, in percent.
EVAL_VALUES = {
    PASS_FAIL: "avgIf(if(output_bool = 1, 100.0, 0.0),"
    " output_bool IS NOT NULL AND row_completed)",
    SCORE: "avg(output_float) * 100",
}


def _bucket(bucket, column) -> str:
    return f"{BUCKETS[bucket]}({column}, 'UTC')"


def system_series_query(project_id, metric, start, end, bucket) -> tuple[str, dict]:
    value, _ = SYSTEM_METRICS[metric]
    source = hourly_aggregate_state_source(
        "project_id = %(project_id)s", start_param="start", end_param="end"
    )
    sql = f"""
    SELECT {_bucket(bucket, "hour")} AS t, {value} AS value, countMerge(n) AS units
    FROM {source}
    GROUP BY t
    ORDER BY t{STATEMENT_BOUNDS}"""
    return sql, bounded_params(project_id, start, end)


def eval_series_query(config_id, start, end, bucket, output) -> tuple[str, dict]:
    """Pass rate of a pass/fail eval, or the mean score of a score eval, as a
    percentage; ``units`` counts every live row, as the dashboard does.

    The read keeps the newest version of each row without ``FINAL``: the
    config and window prune first (the legacy table's sort key does not lead
    with the config, so only its bloom index can), then ``LIMIT 1 BY id``
    keeps each row's newest version. The live and completed predicates are
    computed per version and applied to that newest one, so an older live
    version never comes back.
    """
    table, live = eval_logger_source(include_cdc_tombstone_guard=True)
    completed = eval_completed_predicate(table)
    version = eval_logger_version_column(table)
    sql = f"""
    SELECT {_bucket(bucket, "created_at")} AS t,
        ifNotFinite({EVAL_VALUES[output]}, NULL) AS value, count() AS units
    FROM (
        SELECT id, created_at, output_bool, output_float,
            ({live}) AS row_live, ({completed}) AS row_completed
        FROM {table}
        PREWHERE custom_eval_config_id = toUUID(%(config_id)s)
          AND created_at >= %(start)s AND created_at < %(end)s
        ORDER BY {version} DESC
        LIMIT 1 BY id
    )
    WHERE row_live
    GROUP BY t
    ORDER BY t{STATEMENT_BOUNDS}"""
    params = bounded_params(config_id, start, end)
    params["config_id"] = params.pop("project_id")
    return sql, params
