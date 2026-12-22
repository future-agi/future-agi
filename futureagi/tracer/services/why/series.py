"""One metric of a project as a series of hourly or daily points."""

import math
from datetime import UTC, datetime, timedelta

from django.db import connection

from tracer.models.eval_task import EvalTask
from tracer.models.instant_eval import InstantEvalRun
from tracer.services.clickhouse.v2.query_builders import why_series
from tracer.services.why import events
from tracer.services.why.lanes import utc

SYSTEM_METRIC = "system_metric"
EVAL_METRIC = "eval_metric"
# The share of one answer among an Ask run's answered rows:
# ``{type, task_id, config_id, label}``, read from Postgres.
ASK_ANSWER = "ask_answer"
METRIC_TYPES = (SYSTEM_METRIC, EVAL_METRIC, ASK_ANSWER)
# Metrics that are zero when no span arrives; a stop in traffic between two
# readings must show. Hours after the latest rows are not read as zero: rows
# not ingested yet are no evidence the number fell (``_zero_filled``).
ZERO_WHEN_EMPTY = frozenset({"cost", "span_count"})
# Labels an Ask row records when it has no answer; never an answer's share.
ASK_NO_ANSWER = ("__error__", "__skipped__", "__pending__")
# A user question rolls its sessions up into users, so the share of its
# sessions is not the share its page shows.
ASK_ROLLED_UP = "users"
_ASK_GRAIN = {"hour": "hour", "day": "day"}
# One answer's share per bucket among the run's rows answered in it. Only a
# task of the project, not deleted, is read.
_ASK_SHARE = """
SELECT date_trunc(%(grain)s, r.time AT TIME ZONE 'UTC') AS t,
       count(*) FILTER (WHERE a.label = %(label)s) AS hits,
       count(*) AS units
FROM tracer_instant_eval_answer a
JOIN tracer_instant_eval_row r ON r.id = a.row_id AND r.task_id = a.task_id
JOIN tracer_eval_task t ON t.id = a.task_id
WHERE a.task_id = %(task)s
  AND a.config_id = %(config)s::uuid
  AND t.project_id = %(project)s
  AND t.deleted = false
  AND a.label <> ALL(%(no_answer)s)
  AND r.time >= %(start)s
  AND r.time < %(end)s
GROUP BY 1
ORDER BY 1
"""


def ask_question_readable(project_id, metric) -> bool:
    """Whether an Ask answer's run is one of the project's own, not deleted,
    asked the question named, which is not deleted either, and is not a user
    question."""
    tasks = EvalTask.no_workspace_objects.filter(
        id=metric["task_id"],
        project_id=project_id,
        deleted=False,
        instant_run__isnull=False,
        evals__id=metric["config_id"],
        evals__deleted=False,
    ).exclude(instant_run__unit=ASK_ROLLED_UP)
    return bool(tasks.exists())


def _ask_points(project, metric, start, end, bucket) -> list[dict]:
    """The answer's share in percent for each bucket with an answered row,
    inside both ``[start, end)`` and the window the run read."""
    found = InstantEvalRun.objects.filter(eval_task_id=metric["task_id"])
    run = found.values("date_from", "date_to").first()
    if run and run.get("date_from"):
        start = max(start, utc(run["date_from"]))
    if run and run.get("date_to"):
        end = min(end, utc(run["date_to"]))
    if end <= start:
        return []
    with connection.cursor() as cur:
        cur.execute(
            _ASK_SHARE,
            {
                "grain": _ASK_GRAIN[bucket],
                "label": metric["label"],
                "task": str(metric["task_id"]),
                "config": str(metric["config_id"]),
                "project": str(project.id),
                "no_answer": list(ASK_NO_ANSWER),
                "start": start,
                "end": end,
            },
        )
        rows = cur.fetchall()
    return [
        {"t": utc(t), "value": 100.0 * hits / units, "n": int(units)}
        for t, hits, units in rows
        if units
    ]


def _floor(value, bucket):
    value = utc(value).replace(minute=0, second=0, microsecond=0)
    return value.replace(hour=0) if bucket == "day" else value


def _zero_filled(points, start, end, step, now) -> list[dict]:
    """``points`` with a zero point for each empty bucket between the first
    and the last bucket that read rows: a stop in traffic between them shows.
    The buckets before the first rows and after the latest ones are not
    filled: rows not ingested yet (or a project not sending yet) are no
    evidence the number fell to zero, so the series ends at its latest row.
    With no rows at all, each bucket that has started is zero."""
    seen = {point["t"] for point in points}
    t, filled = start, list(points)
    last = min(end - step, now)
    if seen:
        t, last = max(t, min(seen)), min(last, max(seen))
    while t <= last:
        if t not in seen:
            filled.append({"t": t, "value": 0.0, "n": 0})
        t += step
    return sorted(filled, key=lambda point: point["t"])


def unit_of(metric) -> str:
    """The unit a metric's points are in."""
    if metric["type"] in (EVAL_METRIC, ASK_ANSWER):
        return "%"
    return str(why_series.SYSTEM_METRICS[metric["id"]][1])


def build(
    project, metric, start, end, bucket, run=None, now=None, filters=None
) -> dict:
    """``{points: [{t, value, n}], unit}`` over whole UTC buckets covering the
    window. A bucket with no rows has no point, except for cost and span count,
    where each bucket between the first and the latest bucket with rows (each
    bucket that has started, when none has rows) counts as zero. An eval
    metric's id is
    an eval config the caller has checked belongs to ``project``, and its
    ``output`` is that eval's output type (pass/fail or score). ``filters``
    (``[{key, op, value}]``) narrow a system metric to the spans that match
    them all; an eval metric cannot be narrowed. An Ask answer's run is one
    the caller has checked belongs to ``project`` (``ask_question_readable``);
    its points come from Postgres, and a bucket with no answered row has none.
    Raises ``events.NotConnected`` when there is no cluster to read."""
    run = run or events.connected_rows
    step = timedelta(days=1) if bucket == "day" else timedelta(hours=1)
    start = _floor(start, bucket)
    end = _floor(end - timedelta(microseconds=1), bucket) + step
    if metric["type"] == ASK_ANSWER:
        points = _ask_points(project, metric, start, end, bucket)
        return {"points": points, "unit": unit_of(metric)}
    if metric["type"] == EVAL_METRIC:
        if filters:
            raise ValueError("Scope filters apply to system metrics only.")
        query = why_series.eval_series_query(
            metric["id"], start, end, bucket, metric["output"]
        )
    else:
        query = why_series.system_series_query(
            project.id, metric["id"], start, end, bucket, filters or ()
        )
    unit = unit_of(metric)
    points = [
        {"t": utc(row["t"]), "value": float(row["value"]), "n": int(row["units"])}
        for row in run(*query)
        if row["value"] is not None and math.isfinite(row["value"])
    ]
    if metric["type"] == SYSTEM_METRIC and metric["id"] in ZERO_WHEN_EMPTY:
        now = now or datetime.now(UTC)
        points = _zero_filled(points, start, end, step, now)
    return {"points": points, "unit": unit}
