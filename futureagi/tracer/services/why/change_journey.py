"""Compare the observed changes at a regression and at its return.

The detector owns the breakpoints. This module never changes the verdict.
Only allowlisted version identifiers, counts and aggregate readings enter
the snapshot. Release notes are resolved separately at read time so deleting
a marker removes the note from every existing explanation.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from statistics import fmean
from typing import Any, cast
from urllib.parse import urlsplit

import structlog
from django.db import transaction
from django.db.models.lookups import IsNull, Range

from tracer.models.why import SENT_KINDS, ChangeMarker
from tracer.services.topics import measures
from tracer.services.topics.change_dimensions import CHANGE_KEYS, canonical_dimensions
from tracer.services.why import (
    change_points,
    deployment_sample,
    lanes,
    series,
    topic_series,
)

logger = structlog.get_logger(__name__)

# Cap both the rows materialised and the categories considered. Never label
# the most recent N rows as the full distribution of a larger population.
ROW_LIMIT = 6000
MIN_SUPPORT = 5
MIN_OVERLAP = 10
MIN_SHARE_SHIFT = 0.10
MAX_MARKERS = 6
MAX_SYMPTOMS = 4
OUTCOMES = frozenset({"escalated", "unresolved", "abandoned", "partially_resolved"})
DURATION = {"hour": timedelta(hours=1), "day": timedelta(days=1)}


def _utc(value):
    return lanes.utc(datetime.fromisoformat(value) if isinstance(value, str) else value)


def _period(points, bucket, fewest=0):
    """The days (or hours) of one level, as the main chart's segments read
    them: the mean of its buckets, each counted alike, but for a rate's of
    under ``fewest`` rows, or the mean over all its rows when every bucket is
    one of those. ``n`` counts every row."""
    n = sum(int(p.get("n") or 0) for p in points)
    counted = change_points.settled(points, fewest)
    if counted or not n:
        value = fmean(float(p["value"]) for p in counted or points)
    else:
        value = sum(float(p["value"]) * int(p.get("n") or 0) for p in points) / n
    return {
        "start": _utc(points[0]["t"]),
        "end": _utc(points[-1]["t"]) + DURATION[bucket],
        "value": value,
        "n": n,
        "buckets": len(points),
    }


def _failed(metric, fact):
    """Only a measured binary outcome may supply a failure rate."""
    code = metric["id"]
    if not isinstance(metric.get("higher_is_better"), bool):
        return None
    if code.startswith("eval:"):
        if metric.get("output") != "PASS_FAIL":
            return None
        value = topic_series.eval_reading(metric, fact.get("evals"))
    elif code in (
        "error_share",
        "resolution_rate",
        "ended_badly",
        "escalation_rate",
        "unresolved_rate",
    ):
        value = measures.reduce_python(code, [fact])
    else:
        return None
    if value is None:
        return None
    return bool(value) != metric["higher_is_better"]


def _observations(facts, metric):
    """Apply the series denominator in SQL *before* enforcing the row cap."""
    code = metric["id"]
    if not code.startswith(measures.EVAL_PREFIX):
        return facts
    key = code.removeprefix(measures.EVAL_PREFIX)
    if metric.get("output") == "PASS_FAIL":
        return facts.filter(IsNull(measures._eval_passed(key, ""), False))
    if metric.get("output") == "SCORE":
        return facts.filter(Range(measures._eval_score(key, ""), (0.0, 1.0)))
    raise ValueError("Unsupported topic eval output")


def _symptom_keys(metric, row, failed):
    """Flags can overlap. Free-form failure descriptions never enter the result."""
    keys = []
    if failed and metric["id"].startswith(measures.EVAL_PREFIX):
        keys.append("evaluation_failed")
    # Any: mypy can't narrow the exact type check below, which keeps bool out.
    errors: Any = (row.get("metrics") or {}).get("error_count")
    if type(errors) in (int, float) and math.isfinite(errors) and errors > 0:
        keys.append("span_error")
    for key in ("no_tool", "silent_failure"):
        if row.get(key) is True:
            keys.append(key)
    outcome = row.get("outcome")
    if isinstance(outcome, str) and outcome in OUTCOMES:
        keys.append(outcome)
    return keys


def _symptoms(left, right):
    """Counts for the same periods as the deployment changes, even for a short incident."""
    if min(len(left), len(right)) < MIN_SUPPORT:
        return []
    a, b = [
        Counter(k for row in block for k in row.get("symptoms", ()))
        for block in (left, right)
    ]
    # Compare rates, so a larger cohort alone cannot create a new symptom.
    # Keep only differences supported by at least five observations on one side.
    changes = []
    for key in a.keys() | b.keys():
        gap = abs(a[key] / len(left) - b[key] / len(right))
        if max(a[key], b[key]) >= MIN_SUPPORT and gap >= 0.01:
            changes.append((-gap, key))
    return [
        {"key": key, "before": a[key], "after": b[key]}
        for _, key in sorted(changes)[:MAX_SYMPTOMS]
    ]


def _topic_row(metric, row):
    failed = _failed(metric, row)
    return {
        "time": row.get("time") or row["started_at"],
        "attrs": canonical_dimensions(row.get("attrs")),
        "failed": failed,
        "symptoms": _symptom_keys(metric, row, failed),
    }


def _days_between(request):
    """Where the days left out of both periods start and end: those between a
    day and the same day last week, which it is set against (``before_end``
    to ``split_at``). ``(None, None)`` for any other question."""
    if not request.get("before_end"):
        return None, None
    return _utc(request["before_end"]), _utc(request["split_at"])


def _records(explanation, start, end):
    request = explanation.request
    metric = request["metric"]
    filters = request.get("scope", {}).get("filters", [])
    project = explanation.project
    if metric["type"] == series.SYSTEM_METRIC:
        records = deployment_sample.sample(project, start, end, filters, ROW_LIMIT + 1)
        # Never compare span failures as if they were a latency measurement.
        for record in records:
            if metric["id"] != "error_rate":
                record["failed"] = None
            elif record.get("failed"):
                record["symptoms"] = ["span_error"]
        return records
    if metric["type"] == series.EVAL_METRIC:
        records = deployment_sample.sample_eval(
            project, metric, start, end, ROW_LIMIT + 1
        )
        for record in records:
            if metric.get("reverse_output") or metric.get("output") != "PASS_FAIL":
                record["failed"] = None
            elif record.get("failed"):
                record["symptoms"] = ["evaluation_failed"]
        return records
    if metric["type"] != topic_series.TYPE:
        return []
    if metric.get("run_id"):
        source = topic_series._saved(project, metric, start, end)
    else:
        scoped = {
            **metric,
            "topic_filters": request.get("scope", {}).get("topic_filters", []),
        }
        until, since = _days_between(request)
        # A read of the days after a boundary alone may start past them all.
        since = max(since or start, start)
        sides = (start, until or start), (since, end)
        source = (
            _observations(topic_series._two_sides(project, scoped, *sides), metric)
            .values(
                "started_at",
                "outcome",
                "metrics",
                "attrs",
                "failure_present",
                "evals",
                "no_tool",
                "silent_failure",
            )[: ROW_LIMIT + 1]
            .iterator(chunk_size=250)
        )
    return [_topic_row(metric, row) for row in source]


def _exposure(rows, key, label):
    group = [r for r in rows if r["attrs"].get(key) == label]
    known = [r["failed"] for r in group if r["failed"] is not None]
    return {
        "label": label,
        "n": len(group),
        "total": len(rows),
        "measured": len(known),
        "misses": sum(known) if len(known) >= MIN_SUPPORT else None,
    }


def _overlap(rows, key, old, new, bucket):
    # Describe concurrent deployments only. Never pool different times or
    # unmatched mixes of other known releases, environments or evaluators.
    # The tool called can itself be a consequence of the deployment.
    if key == "tool_name":
        return None
    cells: defaultdict[tuple, list[list[Any]]] = defaultdict(lambda: [[], []])
    controls = [k for k in CHANGE_KEYS if k not in (key, "tool_name")]
    for row in rows:
        attrs = row["attrs"]
        if row["failed"] is None or attrs.get(key) not in (old, new):
            continue
        t = _utc(row["time"]).replace(minute=0, second=0, microsecond=0)
        slot = t if bucket == "hour" else t.date()
        cell = (slot, *(attrs.get(k) for k in controls))
        cells[cell][int(attrs[key] == new)].append(row["failed"])
    # Use common stratum weights so changes in rollout share across buckets
    # cannot invert the displayed difference (Simpson's paradox).
    kept = [(a, b) for a, b in cells.values() if a and b]
    count = sum(min(len(a), len(b)) for a, b in kept)
    if count < MIN_OVERLAP:
        return None
    rates = [
        sum(min(len(a), len(b)) * fmean((a, b)[i]) for a, b in kept) / count
        for i in (0, 1)
    ]
    return {
        "old_rate": 100 * rates[0],
        "new_rate": 100 * rates[1],
        "overlap": count,
        "strata": len(kept),
    }


def differences(left, right, bucket):
    """Show a change in dominant version or a material partial rollout."""
    changes, stable = [], []
    for key in CHANGE_KEYS:
        a, b = [
            Counter(r["attrs"][key] for r in block if r["attrs"].get(key))
            for block in (left, right)
        ]
        n, m = sum(a.values()), sum(b.values())
        if min(n, m) < MIN_SUPPORT:
            continue
        old = max(a, key=lambda v: (a[v], v))
        if len(a | b) == 1:
            if n == len(left) and m == len(right):
                stable.append({"key": key, "label": old})
            continue
        shifts = {v: b[v] / m - a[v] / n for v in a.keys() | b.keys()}
        new = max(shifts, key=lambda v: (shifts[v], v))
        # Require a version to lose share as well as one to gain it.
        old = min(shifts, key=lambda v: (shifts[v], v))
        if (
            shifts[new] < MIN_SHARE_SHIFT
            or shifts[old] >= 0
            or min(a[old], b[new]) < MIN_SUPPORT
        ):
            continue
        before, after = _exposure(left, key, old), _exposure(right, key, new)
        changes.append(
            {
                "key": key,
                "before": before,
                "after": after,
                "coverage": [n, m],
                "from_share": a[new] / n,
                "to_share": b[new] / m,
                "overlap": _overlap(left + right, key, old, new, bucket),
            }
        )
    return {"changes": changes, "stable": stable}


def _direction(metric, delta):
    if metric["type"] == series.SYSTEM_METRIC:
        if metric["id"] == "span_count":
            return "movement"
        return "regression" if delta > 0 else "improvement"
    if metric["type"] == series.EVAL_METRIC:
        if metric.get("output") != "PASS_FAIL" or metric.get("reverse_output"):
            return "movement"
        return "regression" if delta < 0 else "improvement"
    hib = metric.get("higher_is_better")
    if not isinstance(hib, bool):
        return "movement"
    return "regression" if hib == (delta < 0) else "improvement"


def _rows_in(points) -> int:
    return sum(int(p.get("n") or 0) for p in points)


def _nearest(left, right):
    """The buckets either side of a boundary whose records one read covers:
    all of them, or those nearest it that hold at most ROW_LIMIT together, a
    side that needs less than half leaving the rest to the other. None when
    even the two at the boundary hold more."""
    if _rows_in(left) + _rows_in(right) <= ROW_LIMIT:
        return left, right

    def within(points, room):
        kept, held = [], 0
        for point in points:
            held += _rows_in([point])
            if held > room:
                break
            kept.append(point)
        return kept

    half = ROW_LIMIT // 2
    before = within(reversed(left), max(half, ROW_LIMIT - _rows_in(right)))[::-1]
    after = within(right, max(half, ROW_LIMIT - _rows_in(left)))
    return (before, after) if before and after else None


def _asked(explanation, period, follow_up):
    """``period`` inside the window asked about, for a topic: its series counts
    only the sessions of that window, which need not start or end at a midnight,
    so its first and last day hold part of a day. A later check reads on past
    the window's end."""
    if explanation.request["metric"]["type"] != topic_series.TYPE:
        return period
    window = explanation.request["window"]
    start = max(period["start"], _utc(window["start"]))
    end = period["end"] if follow_up else min(period["end"], _utc(window["end"]))
    return {**period, "start": start, "end": end}


def _evidence(explanation, periods, follow_up=False):
    """One bounded projection, cut into the periods given."""
    metric = explanation.request["metric"]
    if metric["type"] == series.ASK_ANSWER:
        return [], "no_exposure"
    periods = [_asked(explanation, period, follow_up) for period in periods]
    try:
        # Optional evidence must not invalidate the saved chart. A SQL error
        # is isolated from the caller's enclosing transaction as well.
        start = min(p["start"] for p in periods)
        with transaction.atomic():
            rows = _records(explanation, start, max(p["end"] for p in periods))
        if len(rows) > ROW_LIMIT:
            return [], "too_large"
        sections = [
            [r for r in rows if p["start"] <= r["time"] < p["end"]] for p in periods
        ]
        if any(len(a) != p["n"] for a, p in zip(sections, periods, strict=True)):
            return [], "population_changed"
        return sections, "observed" if any(r["attrs"] for r in rows) else "no_versions"
    except Exception as exc:  # noqa: BLE001 - preserve the primary investigation
        logger.warning("why_version_read_unavailable", error=type(exc).__name__)
        return [], "unavailable"


def _sections(explanation, sides, bucket, follow_up=False):
    """What each transition compares, ``(before rows, after rows, quality)``
    for each pair of ``sides`` (their buckets). One read serves them all when
    it can; else each reads the buckets nearest its own boundary."""
    whole = {id(block): block for pair in sides for block in pair}
    # A bucket of the first level is in what came after the change as well.
    buckets = {_utc(p["t"]): p for block in whole.values() for p in block}
    if _rows_in(buckets.values()) <= ROW_LIMIT:
        periods = {key: _period(block, bucket) for key, block in whole.items()}
        found, quality = _evidence(explanation, list(periods.values()), follow_up)
        rows = dict(zip(periods, found, strict=False))
        return [
            (rows.get(id(left), []), rows.get(id(right), []), quality)
            for left, right in sides
        ]
    out: list[tuple[list, list, str]] = []
    for left, right in sides:
        near = _nearest(left, right)
        if near is None:
            out.append(([], [], "too_large"))
            continue
        spans = [_period(block, bucket) for block in near]
        found, quality = _evidence(explanation, spans, follow_up)
        old, new = found or ([], [])
        out.append((old, new, quality))
    return out


def build(explanation, points, recovered_at=None, *, follow_up=False):
    """Adjacent periods, anchored on the detector's first accepted change.

    Rechecks supply only the incident and return. A later truth check cannot
    rewrite the original evidence. A positive change is never called a failure.
    """
    request = explanation.request
    bucket = request["window"]["bucket"]
    change = explanation.result.get("change") or {}
    onset = change.get("onset")
    if not onset or not onset.get("delta") or change.get("is_noise"):
        return None
    start = _utc(onset["t"])
    until = _days_between(request)[0] or start
    cut = _utc(recovered_at) if recovered_at else None
    if cut and cut <= start:
        cut = None
    if follow_up and not cut:
        return None
    blocks: list[list[dict[str, Any]]] = [[], [], []]
    for point in sorted(points, key=lambda p: _utc(p["t"])):
        t = _utc(point["t"])
        if not isinstance(point.get("value"), (int, float)) or not math.isfinite(
            point["value"]
        ):
            continue
        if t < start and t + DURATION[bucket] > until:
            continue
        blocks[0 if t < start else 2 if cut and t >= cut else 1].append(point)
    before, since, returned = blocks
    if not since or (cut and not returned) or not (before or follow_up):
        return None
    levels: list[dict | None] = list(change.get("segments") or [])
    was, moved_to = (levels + [None, None])[:2]
    sides = [] if follow_up else [(_held(was, before), _held(moved_to, since))]
    if cut:
        sides.append((since, returned))
    kind = _direction(request["metric"], float(onset["delta"]))
    rate = (explanation.result.get("series") or {}).get("unit") == "%"
    few = change_points.FEW_ROWS if rate else 0
    transitions = []
    read = _sections(explanation, sides, bucket, follow_up)
    for i, ((left, right), (old, new, quality)) in enumerate(
        zip(sides, read, strict=True)
    ):
        came_back = follow_up or i > 0
        earlier, after = _period(left, bucket, few), _period(right, bucket, few)
        if not came_back:
            earlier, after = _titled(was, earlier), _titled(moved_to, after)
        step = {
            "kind": ("recovery" if kind == "regression" else "return")
            if came_back
            else kind,
            "at": after["start"] if came_back else start,
            "before": earlier,
            "after": after,
            "quality": quality,
            "symptoms": _symptoms(old, new) if old and new else [],
            **(
                differences(old, new, bucket)
                if old and new
                else {"changes": [], "stable": []}
            ),
        }
        if old and new and len(old) + len(new) < step["before"]["n"] + after["n"]:
            # The records nearest the boundary stand in for all of them.
            step["read"] = {"before": len(old), "after": len(new)}
        transitions.append(step)
    return {"transitions": transitions, "bucket": bucket}


def _held(segment, points):
    """The buckets of one level of the change, as the detector split it: the
    level its page is titled with, not the mean of every one before the
    change or since. A level read over a whole stretch of sessions, which
    says how many (``n``), has all of its side's buckets."""
    if not segment or segment.get("n") is not None:
        return points
    if not segment.get("start") or not segment.get("end"):
        return points
    start, end = _utc(segment["start"]), _utc(segment["end"])
    return [point for point in points if start <= _utc(point["t"]) <= end] or points


def _titled(segment, period):
    """``period`` at the level its page is titled with. One read over a whole
    stretch of sessions (``change_points.level_split``) has that stretch's own
    times and count: its split can fall inside a day, and a day of two
    sessions weighs two sessions in it."""
    if not segment or not isinstance(segment.get("mean"), (int, float)):
        return period
    found = {**period, "value": float(segment["mean"])}
    if segment.get("n") is not None:
        found["n"] = int(segment["n"])
        found["start"] = _utc(segment["start"])
        # A stretch's own end is the second before the next one.
        found["end"] = _utc(segment["end"]) + timedelta(seconds=1)
    return found


def _marker_url(value):
    """Keep a public HTTPS link intact, or omit it entirely."""
    if (
        not isinstance(value, str)
        or not value.isprintable()
        or any(c.isspace() for c in value)
        or any(c in value for c in ("?", "#", "\\"))
    ):
        return None
    try:
        parts = urlsplit(value)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or "%" in parts.netloc
            or parts.netloc.endswith(":")
            or parts.port == 0
        ):
            return None
    except ValueError:
        return None
    return value


def context(explanation, transitions):
    """Find the nearest notes per boundary, never truncate a dense calendar first."""
    if not transitions:
        return []
    instants = [_utc(step["at"]) for step in transitions[:2]]
    pad = DURATION[explanation.request["window"]["bucket"]]
    window = timedelta(hours=24)
    markers = ChangeMarker.no_workspace_objects.filter(
        project_id=explanation.project_id,
        organization_id=explanation.organization_id,
        workspace_id=explanation.workspace_id,
        kind__in=SENT_KINDS,
        deleted=False,
    ).values("at", "kind", "name", "metadata", "source")
    result = []
    for index, instant in enumerate(instants):
        # The (project, at) index serves both scans. Each query returns at
        # most MAX_MARKERS, even when thousands of releases separate the
        # onset and the first recovered bucket.
        before = markers.filter(at__gte=instant - window, at__lte=instant).order_by(
            "-at", "pk"
        )[:MAX_MARKERS]
        after = markers.filter(at__gt=instant, at__lt=instant + pad).order_by(
            "at", "pk"
        )[:MAX_MARKERS]
        nearby = sorted([*before, *after], key=lambda r: abs(r["at"] - instant))
        count = 0
        for row in nearby:
            at = row["at"]
            valid = [i for i, t in enumerate(instants) if t - window <= at < t + pad]
            if min(valid, key=lambda i: abs(instants[i] - at)) != index:
                continue
            # A values() row is a plain dict; its metadata is not sent on.
            meta = cast(dict[str, Any], row).pop("metadata") or {}
            fields = {
                key: meta[key][:240]
                for key in ("component", "previous", "current", "summary", "kind_note")
                if isinstance(meta.get(key), str)
            }
            if link := _marker_url(meta.get("url")):
                fields["url"] = link
            result.append(
                {
                    **row,
                    **fields,
                    "transition": index,
                    "after_boundary": at > instant,
                }
            )
            count += 1
            if count == MAX_MARKERS:
                break
    return result
