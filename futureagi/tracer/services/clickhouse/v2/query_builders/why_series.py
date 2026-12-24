"""Read-only metric series for change explanations, one point per hour or day.

System metrics read the spans hourly aggregate states, with the same merge
expressions as the dashboard's unfiltered graphs. Eval metrics read the eval
logger table, bounded by one eval config and the window; that table has no
project column, so the caller checks the config belongs to the project first.
Eval series count only completed rows with an output, so a score series can
differ from the dashboard graph, which averages every live score. Buckets
are UTC hours or days, whatever the server's time zone.

A system series can be narrowed to the spans with given attribute or service
values (``scope_filters``). A narrowed series reads each span's latest live
version first, then applies the bound predicates to it, so a span whose
attributes changed, or that was deleted, counts only as it now stands. With
no filters the statement is unchanged.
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
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    _validate_attribute_key,
    compile_span_attribute_row_predicate,
)
from tracer.services.clickhouse.v2.query_builders.filters import rewrite_v1_sql_to_v2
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
# Eval output type -> the eval rows the Why metric counts: completed rows with
# a usable output. The series, its per-segment breakdown and the version sample
# all read these rows, so a point's units are the denominator of its value.
EVAL_COUNTED = {
    PASS_FAIL: "output_bool IS NOT NULL AND row_completed",
    SCORE: "output_float IS NOT NULL AND isFinite(output_float) AND row_completed",
}
# Eval output type -> the value of one counted row, in percent. Counted rows
# all have a finite score, so sums over them are numbers.
EVAL_ROW_VALUES = {
    PASS_FAIL: "if(output_bool = 1, 100.0, 0.0)",
    SCORE: "assumeNotNull(output_float) * 100",
}
# Scope filter keys: the service name, or a span attribute as "attr:<key>".
SERVICE_NAME = "service_name"
ATTRIBUTE_PREFIX = "attr:"
SCOPE_OPS = ("eq",)
MAX_SCOPE_FILTERS = 3


def _bucket(bucket, column) -> str:
    return f"{BUCKETS[bucket]}({column}, 'UTC')"


def scope_attribute(key) -> str | None:
    """The span attribute a scope filter key names, or None for the service
    name. Raises ``ValueError`` for any other key, and for an attribute key
    the exact-key check refuses; the key is only ever bound as data."""
    if key == SERVICE_NAME:
        return None
    if not isinstance(key, str) or not key.startswith(ATTRIBUTE_PREFIX):
        raise ValueError("Use service_name or attr:<key>.")
    attribute: str = _validate_attribute_key(key[len(ATTRIBUTE_PREFIX) :])
    return attribute


def scope_predicate(filters) -> tuple[str, dict]:
    """``(predicate, params)`` over raw span rows for ``[{key, op, value}]``,
    every filter an equality, all of them required. Text compares as the
    span filters compare it, ignoring case. Keys and values are bound
    parameters, never statement text."""
    clauses: list[str] = []
    params: dict = {}
    for index, item in enumerate(filters):
        if item.get("op") not in SCOPE_OPS or not isinstance(item.get("value"), str):
            raise ValueError("A scope filter is an equality on text.")
        attribute = scope_attribute(item.get("key"))
        if attribute is None:
            name = f"scope_service_{index}"
            clauses.append(f"lowerUTF8(toString(service_name)) = %({name})s")
            params[name] = item["value"].lower()
            continue
        clause, found = compile_span_attribute_row_predicate(
            {
                "column_id": attribute,
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": item["value"],
                },
            },
            index=index,
        )
        # The shared compiler names the legacy attribute maps.
        clauses.append(f"({rewrite_v1_sql_to_v2(clause)})")
        params.update(found)
    return " AND ".join(clauses), params


def scoped_state_source(clause: str) -> str:
    """The hourly states of the project's spans in ``[start, end)`` that
    match ``clause``, in the shape ``hourly_aggregate_state_source`` emits.

    Each span is read at its latest version (``FINAL``) over the whole hours
    the window touches, so every version of a span is in the read, and a
    tombstone is dropped after that version is chosen. The singleton
    ``ARRAY JOIN`` keeps the time, the deletion mark and the match of the
    chosen version together, as ``latest_span_membership_source_sql`` does,
    so an older version that matched never counts. Bounds are whole seconds,
    as for the unscoped source."""
    window_start = "toDateTime(%(start)s, 'UTC')"
    window_end = "toDateTime(%(end)s, 'UTC')"
    return f"""(
            SELECT toStartOfHour(winner.1) AS hour, winner.4 AS status,
                countState() AS n,
                sumState(winner.5) AS cost_sum,
                quantilesTDigestState(0.5, 0.95, 0.99)(winner.6) AS latency_q
            FROM (
                SELECT tuple(start_time, is_deleted, toUInt8({clause}), status,
                             cost, latency_ms) AS span_state
                FROM spans FINAL
                PREWHERE project_id = %(project_id)s
                  AND toStartOfHour(start_time) >= toStartOfHour({window_start})
                  AND toStartOfHour(start_time) < {window_end}
            )
            ARRAY JOIN [span_state] AS winner
            WHERE winner.1 >= {window_start} AND winner.1 < {window_end}
              AND winner.2 = 0 AND winner.3 = 1
            GROUP BY hour, status
        )"""  # noqa: S608 - fragments built in code; values are bound


def system_series_query(
    project_id, metric, start, end, bucket, filters=()
) -> tuple[str, dict]:
    """A system metric's points; with ``filters``, only over the spans whose
    latest live version matches every one of them."""
    value, _ = SYSTEM_METRICS[metric]
    scoped: dict = {}
    if filters:
        clause, scoped = scope_predicate(filters)
        source = scoped_state_source(clause)
    else:
        source = hourly_aggregate_state_source(
            "project_id = %(project_id)s", start_param="start", end_param="end"
        )
    sql = f"""
    SELECT {_bucket(bucket, "hour")} AS t, {value} AS value, countMerge(n) AS units
    FROM {source}
    GROUP BY t
    ORDER BY t{STATEMENT_BOUNDS}"""
    return sql, {**scoped, **bounded_params(project_id, start, end)}


def eval_series_query(config_id, start, end, bucket, output) -> tuple[str, dict]:
    """Pass rate of a pass/fail eval, or the mean score of a score eval, as a
    percentage; ``units`` counts the completed, scored rows the value is
    computed over (``EVAL_COUNTED``).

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
    counted = EVAL_COUNTED[output]
    sql = f"""
    SELECT {_bucket(bucket, "created_at")} AS t,
        ifNotFinite(avgIf({EVAL_ROW_VALUES[output]}, {counted}), NULL) AS value,
        countIf({counted}) AS units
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
