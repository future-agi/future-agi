"""Bounded latest live system spans and completed evals for deployment comparisons."""

from tracer.services.read_deadlines import ReadDeadline
from tracer.services.topics.change_dimensions import (
    canonical_dimensions,
    deployment_query,
    deployment_rows,
    span_dimensions,
    trace_batch,
)
from tracer.services.trajectdb.query_builders.why_compare import TRACE_LOOKBACK
from tracer.services.trajectdb.query_builders.why_events import (
    EVAL_COUNTED,
    EVAL_TABLE,
    MAX_RESULT_ROWS,
    PASS_FAIL,
    bounded_params,
    eval_rows_sql,
    eval_window_sql,
    timed_rows,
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
            "failed": row["failed"],
        }
        for row in deployment_rows(events.connected_rows(sql, params))
    ]


def _eval_query(metric, start, end, limit):
    """The newest eval rows the eval series counts, with the verdict of a
    pass/fail eval and the definition that scored each one."""
    if not 1 <= limit <= MAX_RESULT_ROWS:
        raise ValueError("Invalid deployment sample size")
    if metric["output"] not in EVAL_COUNTED:
        raise ValueError("Unsupported eval output")
    # Never fill a row that recorded no definition from today's template version.
    definition = (
        "definition_hash"
        if eval_lane._has_hash_column(EVAL_TABLE, events.connected_rows)
        else "''"
    )
    sql = f"""
        SELECT created_ns AS observed_at, eval_trace AS trace_key, output_bool,
            {definition} AS definition_hash
        FROM {eval_rows_sql(eval_window_sql())} AS scored
        WHERE {EVAL_COUNTED[metric["output"]]}
        ORDER BY created_ns DESC, log_id
        LIMIT {{cap:UInt64}}
    """  # noqa: S608 - trusted schema constants and bound values
    params = bounded_params(metric["id"], start, end)
    params["config_id"] = params.pop("project_id")
    params["cap"] = int(limit)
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
    rows = timed_rows(
        events.connected_rows(*_eval_query(metric, start, end, limit)),
        ("observed_at",),
    )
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
                "failed": not row["output_bool"]
                if metric["output"] == PASS_FAIL
                else None,
            }
        )
    return result
