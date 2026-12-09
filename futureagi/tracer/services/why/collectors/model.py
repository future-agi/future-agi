"""Model lane: models and providers that started serving LLM spans."""

from tracer.services.clickhouse.v2.query_builders.why_events import model_ramp_query
from tracer.services.why import lanes

FROM_SPANS = "from span model and provider"


def _key(row) -> str:
    if not row["model"]:
        return ""
    if row["provider"]:
        return f"{row['provider']}/{row['model']}"
    return str(row["model"])


def collect(project, start, end, run) -> tuple[str, list[dict]]:
    """The lane's origin ("" when no LLM span names a model) and its events.

    The ramp reads from ``lanes.LOOKBACK`` before ``start``, so a model that
    already served then is not reported as new.
    """
    rows = run(*model_ramp_query(project.id, start - lanes.LOOKBACK, end))
    if not any(_key(row) for row in rows):
        return "", []
    events = [
        lanes.event("model", key, first, key, FROM_SPANS, key, ramp)
        for key, first, ramp in lanes.appeared(rows, _key, start)
    ]
    return FROM_SPANS, events
