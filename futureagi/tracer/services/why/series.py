"""One metric of a project as a series of hourly or daily points."""

import math
from datetime import UTC, datetime, timedelta

from tracer.services.clickhouse.v2.query_builders import why_series
from tracer.services.why import events
from tracer.services.why.lanes import utc

SYSTEM_METRIC = "system_metric"
EVAL_METRIC = "eval_metric"
METRIC_TYPES = (SYSTEM_METRIC, EVAL_METRIC)
# Metrics that are zero when no span arrives; a stop in traffic must show.
ZERO_WHEN_EMPTY = frozenset({"cost", "span_count"})


def _floor(value, bucket):
    value = utc(value).replace(minute=0, second=0, microsecond=0)
    return value.replace(hour=0) if bucket == "day" else value


def _zero_filled(points, start, end, step, now) -> list[dict]:
    """``points`` with a zero point for each empty bucket that has started."""
    seen = {point["t"] for point in points}
    t, filled = start, list(points)
    while t < end and t <= now:
        if t not in seen:
            filled.append({"t": t, "value": 0.0, "n": 0})
        t += step
    return sorted(filled, key=lambda point: point["t"])


def build(project, metric, start, end, bucket, run=None, now=None) -> dict:
    """``{points: [{t, value, n}], unit}`` over whole UTC buckets covering the
    window. A bucket with no rows has no point, except for cost and span count,
    where each bucket that has started counts as zero. An eval metric's id is
    an eval config the caller has checked belongs to ``project``, and its
    ``output`` is that eval's output type (pass/fail or score). Raises
    ``events.NotConnected`` when there is no cluster to read."""
    run = run or events.connected_rows
    step = timedelta(days=1) if bucket == "day" else timedelta(hours=1)
    start = _floor(start, bucket)
    end = _floor(end - timedelta(microseconds=1), bucket) + step
    if metric["type"] == EVAL_METRIC:
        query = why_series.eval_series_query(
            metric["id"], start, end, bucket, metric["output"]
        )
        unit = "%"
    else:
        query = why_series.system_series_query(
            project.id, metric["id"], start, end, bucket
        )
        unit = why_series.SYSTEM_METRICS[metric["id"]][1]
    points = [
        {"t": utc(row["t"]), "value": float(row["value"]), "n": int(row["units"])}
        for row in run(*query)
        if row["value"] is not None and math.isfinite(row["value"])
    ]
    if metric["type"] == SYSTEM_METRIC and metric["id"] in ZERO_WHEN_EMPTY:
        now = now or datetime.now(UTC)
        points = _zero_filled(points, start, end, step, now)
    return {"points": points, "unit": unit}
