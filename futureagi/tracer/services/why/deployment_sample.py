"""Bounded latest live system spans and completed evals for deployment comparisons."""

from tracer.services.clickhouse.eval_logger_table import (
    eval_completed_predicate,
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.query_builders.base import _unix_microseconds
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2.query_builders.why_compare import TRACE_LOOKBACK
from tracer.services.clickhouse.v2.query_builders.why_events import (
    MAX_RESULT_ROWS,
    STATEMENT_BOUNDS,
    bounded_params,
)
from tracer.services.topics.change_dimensions import (
    canonical_dimensions,
    deployment_query,
    span_dimensions,
    trace_batch,
)
from tracer.services.why import events, lanes
from tracer.services.why.collectors import eval as eval_lane

# The traces one statement may name (``deployment_query``).
TRACES_PER_READ = 500


def sample(project, start, end, filters, limit):
    """Return at most limit rows. Callers check for overflow via limit + 1."""
    sql, params = deployment_query(project.pk, start, end, limit, filters=filters)
    return [
        {
            "time": lanes.utc(row["observed_at"]),
            "attrs": {k: v for k, v in span_dimensions(row).items() if v is not None},
            "failed": bool(row["failed"]),
        }
        for row in events.connected_rows(sql, params)
    ]


def _eval_query(metric, start, end, limit):
    """Apply the validity tests after version collapse, as in the eval series."""
    if not 1 <= limit <= MAX_RESULT_ROWS:
        raise ValueError("Invalid deployment sample size")
    table, live = eval_logger_source(include_cdc_tombstone_guard=True)
    version = eval_logger_version_column(table)
    if metric["output"] == PASS_FAIL:
        scored = "output_bool IS NOT NULL"
        failed = "output_bool = 0"
    elif metric["output"] == SCORE:
        scored = "output_float IS NOT NULL AND isFinite(output_float)"
        failed = "CAST(NULL, 'Nullable(UInt8)')"
    else:
        raise ValueError("Unsupported eval output")
    # Newer installations record the definition that actually scored the
    # row. Never fill historical rows from today's template version.
    definition = (
        "ifNull(config_hash, '')"
        if eval_lane._has_hash_column(table, events.connected_rows)
        else "''"
    )
    sql = f"""
        SELECT created_at AS observed_at, toString(trace_id) AS trace_key,
            failed, definition_hash
        FROM (
            SELECT id, trace_id, created_at, ({failed}) AS failed,
                ({live}) AS row_live, ({scored}) AS row_scored,
                ({eval_completed_predicate(table)}) AS row_completed,
                {definition} AS definition_hash
            FROM {table}
            PREWHERE custom_eval_config_id = toUUID(%(config_id)s)
              AND created_at >= fromUnixTimestamp64Micro(%(start_us)s, 'UTC')
              AND created_at < fromUnixTimestamp64Micro(%(end_us)s, 'UTC')
            ORDER BY {version} DESC
            LIMIT 1 BY id
        )
        WHERE row_live AND row_scored AND row_completed
        ORDER BY created_at DESC, id
        LIMIT %(cap)s
        {STATEMENT_BOUNDS}, max_result_bytes = 16777216
    """  # noqa: S608 - trusted schema constants and bound values
    params = bounded_params(metric["id"], start, end)
    params["config_id"] = params.pop("project_id")
    params.update(
        start_us=_unix_microseconds(start),
        end_us=_unix_microseconds(end),
        cap=int(limit),
    )
    return sql, params


def sample_eval(project, metric, start, end, limit):
    """Return one record per observed eval. Missing trace links remain unknown.

    A bounded projection of the traces that produced the evaluations shares
    the comparison service's lookback. Never mistake an incomplete scan for
    the population, or conflate a mean score with a boolean failure.
    """
    config_id = str(metric["id"])
    if metric["type"] != "eval_metric" or config_id not in eval_lane._configs(
        project, config_id
    ):
        raise ValueError("Eval is unavailable for this project")
    deadline = ReadDeadline.start(events.READ_CAP_MS)
    rows = events.connected_rows(*_eval_query(metric, start, end, limit))
    ids = sorted({str(r["trace_key"]) for r in rows if r.get("trace_key")})
    linked: dict = {}
    window = (start - TRACE_LOOKBACK, end)
    # Every batch shares the one deadline: read them all, or compare nothing.
    for first in range(0, len(ids), TRACES_PER_READ):
        batch = ids[first : first + TRACES_PER_READ]
        found = trace_batch(project.pk, batch, window, deadline)
        if found is None:
            raise ValueError("The deployment trace comparison was incomplete")
        linked.update(found)
    result = []
    for row in rows:
        trace = linked.get(str(row.get("trace_key") or ""), {})
        attrs = {
            k: v for k, v in trace.items() if v is not None and k != "evaluator_version"
        }
        attrs.update(
            canonical_dimensions({"evaluator_version": row.get("definition_hash")})
        )
        result.append(
            {
                "time": lanes.utc(row["observed_at"]),
                "attrs": attrs,
                "failed": bool(row["failed"])
                if metric["output"] == PASS_FAIL
                else None,
            }
        )
    return result
