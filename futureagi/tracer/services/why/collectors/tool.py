"""Tool lane: tools that got slower or started failing more often, from the
hourly calls of each tool span name."""

import math
from datetime import timedelta
from itertools import pairwise
from statistics import median

from tracer.services.clickhouse.v2.query_builders.why_events import tool_shift_query
from tracer.services.why import change_points, gate, lanes

FROM_SPANS = "from tool spans"
LATENCY = "latency"
ERRORS = "errors"
LABELS = {LATENCY: "{} slower", ERRORS: "{} errors up"}
# An hour with fewer calls of a tool than this says too little about it.
MIN_CALLS = 5
# A tool is slower when the latency of its slowest 1 in 20 calls steps up by
# at least this share of its usual level, and never by less than
# MIN_SLOWER_MS. Its errors are up when its error rate steps up by at least
# MIN_ERROR_STEP.
SLOWER_SHARE = 0.5
MIN_SLOWER_MS = 100.0
MIN_ERROR_STEP = 0.05
# The event carries the tool's hours this long either side of its step.
SERIES_SPAN = timedelta(days=3)
HOUR = timedelta(hours=1)


def _finite(value, digits):
    if value is None:
        return None
    value = float(value)
    return round(value, digits) if math.isfinite(value) else None


def _hours(rows) -> list[dict]:
    """One tool's hours in time order."""
    hours = [
        {
            "t": lanes.utc(row["hour"]),
            "n": int(row["n"]),
            "errors": int(row["errors"]),
            "p95_ms": _finite(row["p95_ms"], 1),
        }
        for row in rows
    ]
    return sorted(hours, key=lambda hour: hour["t"])


def _points(hours, metric) -> list[dict]:
    """The metric per hour, for the hours with enough calls to read it."""
    points = []
    for hour in hours:
        if hour["n"] < MIN_CALLS:
            continue
        if metric == LATENCY:
            value = hour["p95_ms"]
        else:
            value = hour["errors"] / hour["n"]
        if value is not None:
            points.append({"t": hour["t"], "value": value, "n": hour["n"]})
    return points


def _min_effect(metric, usual: float | None) -> float:
    """The smallest step up that counts: a fixed rise in the error rate, or a
    share of the tool's ``usual`` latency (the floor when it is not known)."""
    if metric == ERRORS:
        return MIN_ERROR_STEP
    if usual is None:
        return MIN_SLOWER_MS
    return max(MIN_SLOWER_MS, SLOWER_SHARE * usual)


def _steps(hours, metric, start) -> list[tuple]:
    """``(at, segment before, segment after)`` for every step up in the
    window from ``start``. The usual latency is read before the window when
    the tool ran then; otherwise each step is measured against the segment
    before it, never against hours after it."""
    points = _points(hours, metric)
    earlier = [point["value"] for point in points if point["t"] < start]
    usual = median(earlier) if earlier else None
    min_effect = _min_effect(metric, usual)
    segments = change_points.detect(points, min_effect=min_effect)["segments"]
    found: list[tuple] = []
    for before, after in pairwise(segments):
        at = lanes.utc(after["start"])
        need = _min_effect(metric, before["mean"] if usual is None else usual)
        if at >= start and after["mean"] - before["mean"] >= need:
            found.append((at, before, after))
    return found


def _mean(values: list[float]) -> float | None:
    return float(sum(values)) / len(values) if values else None


def _side(hours, since, until) -> dict:
    """Calls, error rate and typical slowest-1-in-20 latency over
    ``[since, until)``, from the hours with enough calls to read, each hour
    weighing the same: the hours and weights the step was found on."""
    inside = [
        hour for hour in hours if since <= hour["t"] < until and hour["n"] >= MIN_CALLS
    ]
    rate = _mean([hour["errors"] / hour["n"] for hour in inside])
    p95 = _mean([hour["p95_ms"] for hour in inside if hour["p95_ms"] is not None])
    return {
        "n": sum(hour["n"] for hour in inside),
        "error_rate": round(rate, 4) if rate is not None else None,
        "p95_ms": round(p95, 1) if p95 is not None else None,
    }


def _event(name, metric, hours, at, before, after) -> dict:
    label = LABELS[metric].format(name)
    found = lanes.event("tool", f"{name}:{metric}", at, label, FROM_SPANS, name)
    found["diff"] = {
        "tool": name,
        "metric": metric,
        "before": _side(hours, lanes.utc(before["start"]), at),
        "after": _side(hours, at, lanes.utc(after["end"]) + HOUR),
        "series": [
            {**hour, "t": hour["t"].isoformat()}
            for hour in hours
            if at - SERIES_SPAN <= hour["t"] < at + SERIES_SPAN
        ],
    }
    return found


def collect(project, start, end, run) -> tuple[str, list[dict]]:
    """The lane's origin ("" when no tool span has a name) and its events.

    Off for the project's organization, it raises ``lanes.SwitchedOff``
    before any read. The read starts ``lanes.LOOKBACK`` before ``start``, so
    a tool's usual level comes from before the window. More than
    ``lanes.MAX_KEYS`` tool names, or more than ``lanes.MAX_NEW_KEYS``
    changes, raise ``lanes.TooManyKeys``. On long windows the read's own row
    cap binds first (``tool_shift_query``); either way the lane reads
    unavailable.
    """
    organization = project.organization if project.organization_id else None
    if not gate.enabled_for(organization):
        raise lanes.SwitchedOff
    rows = run(*tool_shift_query(project.id, start - lanes.LOOKBACK, end))
    by_tool: dict[str, list] = {}
    for row in rows:
        if row["tool"]:
            by_tool.setdefault(str(row["tool"]), []).append(row)
    if not by_tool:
        return "", []
    if len(by_tool) > lanes.MAX_KEYS:
        raise lanes.TooManyKeys(f"{len(by_tool)} tool names")
    start = lanes.utc(start)
    events = []
    for name, tool_rows in sorted(by_tool.items()):
        hours = _hours(tool_rows)
        for metric in (LATENCY, ERRORS):
            for step in _steps(hours, metric, start):
                events.append(_event(name, metric, hours, *step))
                if len(events) > lanes.MAX_NEW_KEYS:
                    raise lanes.TooManyKeys(f"over {lanes.MAX_NEW_KEYS} tool changes")
    return FROM_SPANS, events
