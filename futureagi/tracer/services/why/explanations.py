"""Build and save change explanations, one stage at a time.

Each stage reads what the stages before it kept on the explanation's
``result`` and adds its own part; the last one freezes the result as the
snapshot. The Temporal activities in ``tfc.temporal.why`` call these, so a
retried stage starts over from what the last one kept. Stages write only
while the run is open, and none reads ClickHouse except through the other
why services.

The compare, decompose and behaviour services load on first use, through
``_compare``, ``_decompose`` and ``_behaviour``.

Two sweeps keep saved explanations honest after their run: ``settle_lost_runs``
fails a run whose workflow is gone, and ``due_rechecks`` with ``mark_tried``
and ``recheck`` recomputes whether a saved change still holds.
"""

import math
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import F, Q, Window
from django.db.models.expressions import OrderBy
from django.db.models.functions import RowNumber
from django.utils import timezone

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.why import (
    COMPLETED,
    FAILED,
    OPEN,
    RECOVERED,
    RUNNING,
    STILL_TRUE,
    UNKNOWN,
    WhyExplanation,
)
from tracer.services.analysis_retention import (
    deleted_source_ids,
    source_generation,
    source_time,
)
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.why import (
    change_journey,
    change_points,
    events,
    explain,
    groups,
    lanes,
    series,
    topic_series,
)
from tracer.services.why.collectors import agent as agent_lane
from tracer.services.why.collectors import eval as eval_lane
from tracer.services.why.collectors import model as model_lane

# A topic measure that is one of the project's evals (``eval:<config id>``).
EVAL_MEASURE = "eval:"

SERIES = "series"
EVENTS = "events"
COMPARE = "compare"
DECOMPOSE = "decompose"
EXPLAIN = "explain"
BEHAVIOUR = "behaviour"
SAVE = "save"
# In run order.
STAGES = (SERIES, EVENTS, COMPARE, DECOMPOSE, EXPLAIN, BEHAVIOUR, SAVE)
DONE = "done"

# How the metric reads in the verdict's sentence.
METRIC_NAMES = {
    "error_rate": "error rate",
    "latency_p50": "p50 latency",
    "latency_p95": "p95 latency",
    "cost": "cost",
    "span_count": "span count",
}
# Changes compared with the sessions on the same days that did not have them,
# nearest the onset first. Each comparison is one bounded read.
MAX_COMPARED = 3
# A question that sets two stretches of days apart has every change in them to
# choose from: beside those that landed where the number broke, it compares
# some that the two ran most unequally.
MAX_ACROSS = 5
COMPARED_KINDS = ("prompt", "model")
# The one lane an events read can answer without a part of
# (``model_lane.SPEECH_PART``).
MODEL_LANE = "model"
# A comparison reads from the change's own fit window to this long after the
# onset, inside the explanation's window.
COMPARE_AFTER = timedelta(days=7)
# The longest window events are read over, as the events API allows.
EVENTS_SPAN = timedelta(days=31)
SEGMENT_KEY = "service_name"
# The system metric whose change splits into tokens per trace and price per
# token (decompose.build) rather than by segment, so its split has no key.
COST_METRIC = "cost"
# Why a stage left its part empty.
NO_CHANGE = "no_change"
METRIC_NOT_SUPPORTED = "metric_not_supported"
NOT_FOUND = "not_found"
SESSIONS_ONLY = "sessions_only"
# More changes than MAX_COMPARED, and others said more about the two stretches.
LEFT_OUT = "left_out"
UNAVAILABLE = "unavailable"
TOO_MANY_SEGMENTS = "too_many_segments"
# A topic's behaviour part reads every topic's runs, and says so; its
# matched pairs are the topic's own sessions.
PROJECT_RUNS = "project"
TOPIC_SESSIONS = "topic"
# A split with no value of its key in the windows, or one value only.
NO_SEGMENTS = "no_segments"
ONE_SEGMENT = "one_segment"
NO_LEAD = "no_lead"
# The compare, decompose and behaviour reads cover the whole project, so a
# question asked inside scope filters leaves them out rather than set
# whole-project numbers beside the scoped series.
SCOPE_NOT_SUPPORTED = "scope_not_supported"
# The truth check reads at most this long before now, and a metric whose level
# is back past halfway has recovered once it was so for this many buckets.
TRUTH_WINDOW = timedelta(days=14)
RECOVERED_RUN = 3
# A saved explanation whose change is on record is rechecked once its truth is
# this old and no sweep took it in that time, for this long after its
# snapshot. A sweep hands out at most MAX_RECHECKED reads and looks at no more
# than MAX_TAKEN rows: a row whose licence is refused costs no read.
RECHECK_EVERY = timedelta(hours=1)
RECHECK_FOR = timedelta(days=30)
MAX_RECHECKED = 10
MAX_TAKEN = 5 * MAX_RECHECKED
# No workflow outlives this (tfc.temporal.why.client.RUN_TIMEOUT), so a run
# still open after it is not joined by the same question again.
ACTIVE_RUN_WINDOW = timedelta(minutes=75)
# An open run this quiet has its workflow looked up; one whose workflow is gone
# or closed (a Temporal restart, the run's time limit, a terminate) is failed.
LOST_AFTER = timedelta(minutes=2)
LOST_ERROR = "The explanation stopped before it finished. Ask again."
# What the window is read around: the window asked for, or the days either
# side of a recorded release.
AUTO = "auto"
BEFORE_MARKER = "before_marker"
# Or one group of sessions against another over the same days (``groups``).
GROUPS = groups.GROUPS
COMPARE_MODES = (AUTO, BEFORE_MARKER, GROUPS)
# Each side of a release is as long as the window asked for, up to this.
MARKER_SIDE = timedelta(days=21)
# What the change is read against: the same weekday over the weeks the normal
# band reads, or, with fewer weeks before the release, the plain before and
# after sides.
SAME_WEEKDAY = "same_weekday_4w"
BEFORE_AFTER = "before_after"
BASELINE = "baseline"
# Where a change between two stretches of a topic's days keeps what it is
# among the topics' changes (``topic_series.judged``): there from the first
# time it is judged so, None when it is judged by itself.
AMONG = "among"

logger = structlog.get_logger(__name__)


class Stopped(Exception):
    """The explanation is gone, its project or its eval deleted, or its run
    no longer open, so the stage wrote nothing."""


def _compare():
    from tracer.services.why import compare

    return compare


def _decompose():
    from tracer.services.why import decompose

    return decompose


def _behaviour():
    from tracer.services.why import behaviour

    return behaviour


def plain(value: Any) -> Any:
    """``value`` as JSON: times as ISO text in UTC, tuples as lists, and
    floats that are not finite as null, which Postgres JSON cannot hold."""
    if isinstance(value, datetime):
        return lanes.utc(value).isoformat()
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [plain(item) for item in value]
    if isinstance(value, UUID):
        return str(value)
    return value


def _at(text: str) -> datetime:
    at: datetime = lanes.utc(datetime.fromisoformat(text))
    return at


def _change_back(change: dict) -> dict:
    """A kept change-point result with its times as datetimes again."""
    onset = change.get("onset")
    if onset:
        onset = {**onset, "t": _at(onset["t"])}
    segments = [
        {**segment, "start": _at(segment["start"]), "end": _at(segment["end"])}
        for segment in change.get("segments") or []
    ]
    return {**change, "onset": onset, "segments": segments}


def _events_back(found: list[dict]) -> list[dict]:
    return [{**event, "at": _at(event["at"])} for event in found]


def _ships(event: dict, marker_id: str) -> bool:
    """Whether ``event`` is the change a recorded release shipped: the
    release itself, or the prompt version or model it was folded into."""
    if event.get("kind") == "agent" and str(event.get("ref") or "") == marker_id:
        return True
    folded = event.get(explain.FOLDED)
    # A release's event id holds the first part of its marker's id.
    key = f":{marker_id[:8]}:"
    return isinstance(folded, dict) and key in str(folded.get("id") or "")


def landed_at_release(request: dict, found: list[dict]) -> list[dict]:
    """``found`` as a question asked around a release reads it: the change
    that release shipped lands at the release. A prompt version timed a
    minute after its release (a release at 23:59, the version first seen in
    the next hour) is the change compared, not one that came after the
    drop. Any other question, and any other change, is kept as it is."""
    compare = request.get("compare") or {}
    marker_id = str(compare.get("marker_id") or "")
    if compare.get("mode") != BEFORE_MARKER or not marker_id or not compare.get("at"):
        return found
    at = _at(str(compare["at"]))
    read = []
    for event in found:
        if lanes.utc(event["at"]) > at and _ships(event, marker_id):
            event = {**event, "at": at}
        read.append(event)
    return read


def _read_events(explanation: WhyExplanation, found: list[dict]) -> list[dict]:
    """The kept events as the question reads them (``landed_at_release``)."""
    return landed_at_release(explanation.request or {}, _events_back(found))


def _onset(change: dict) -> dict | None:
    """The onset when something moved, as ``explain`` reads it."""
    onset = change.get("onset")
    if change.get("is_noise") or not onset or not onset.get("delta"):
        return None
    return dict(onset)


def _anchor(change: dict) -> datetime | None:
    """The onset, or with no break the last point, as ``explain`` reads it."""
    onset = _onset(change)
    segments = change.get("segments") or []
    if onset is None and not segments:
        return None
    at: datetime = lanes.utc(onset["t"] if onset is not None else segments[-1]["end"])
    return at


def request_for(
    metric: dict,
    label: str,
    start,
    end,
    bucket: str,
    compare: dict | None = None,
    filters: list[dict] | None = None,
    split_at: datetime | None = None,
    split: dict | None = None,
    before_end: datetime | None = None,
) -> dict:
    """What an explanation is asked about. The scope is the whole project
    (``{}``), or with ``filters`` (``[{key, op, value}]``, keys checked by
    the caller) the spans that match them all, kept in key order so the
    same filters ask the same question. ``compare``, from ``before_marker``,
    is kept only when the window is read around a release, or from
    ``groups.compare_part`` when two groups are compared; ``split``
    (``{key, a, b}``, checked by the caller) names those groups. ``split_at``
    is a time the change is read across instead of searched for: when an Ask
    page saw its share step, or the start of the last days compared with
    the days before them; ``before_end`` is where those days end when that
    is before ``split_at`` (the same day last week)."""
    scope: dict[str, Any] = {}
    if metric.get("type") == topic_series.TYPE:
        scope = {
            key: metric[key]
            for key in ("topic_id", "lens", "name", "run_id")
            if key in metric
        }
    if filters:
        scope["filters"] = sorted(
            (
                {"key": item["key"], "op": item["op"], "value": item["value"]}
                for item in filters
            ),
            key=lambda item: (item["key"], item["value"]),
        )
    asked: dict[str, Any] = {
        "metric": metric,
        "label": label,
        "window": {"start": start, "end": end, "bucket": bucket},
        "scope": scope,
    }
    if compare is not None:
        asked["compare"] = compare
    if split_at is not None:
        asked["split_at"] = split_at
    if before_end is not None and before_end != split_at:
        asked["before_end"] = before_end
    if split is not None:
        asked["split"] = {key: split[key] for key in ("key", "a", "b")}
    kept: dict = plain(asked)
    return kept


def scope_filters(asked: dict) -> list[dict]:
    """The scope filters a kept request names; none for the whole project."""
    filters = (asked.get("scope") or {}).get("filters") or []
    return list(filters)


def _topic_metric(explanation, metric):
    filters = (explanation.request.get("scope") or {}).get("topic_filters")
    return {**metric, "topic_filters": filters} if filters else metric


def _series(explanation: WhyExplanation, metric, start, end, bucket, now) -> dict:
    """The metric's series over the explanation's scope. A whole-project
    question reads exactly as before scopes existed."""
    if metric["type"] == topic_series.TYPE:
        built: dict = topic_series.build(
            explanation.project, _topic_metric(explanation, metric), start, end, bucket
        )
        return built
    filters = scope_filters(explanation.request)
    scoped: dict[str, Any] = {"filters": filters} if filters else {}
    found: dict = series.build(
        explanation.project, metric, start, end, bucket, now=now, **scoped
    )
    return found


def question_key(asked: dict) -> dict:
    """What decides whether two kept requests ask the same question. Around
    a release the after side's end can be clamped to a day after the hour it
    was asked in, so that end is left out: the release, the before side
    (which sets each side's length), the metric and the bucket decide it,
    and the same question asked again in the next hour joins the open run."""
    compare = asked.get("compare")
    if not compare:
        return asked
    window = {key: value for key, value in asked["window"].items() if key != "end"}
    sides = {key: value for key, value in compare.items() if key != "after"}
    return {**asked, "window": window, "compare": sides}


def before_marker(marker, length: timedelta, latest: datetime) -> dict:
    """The days either side of a recorded release at ``marker.at``: each side
    as long as ``length``, at most MARKER_SIDE, and the after side ending by
    ``latest``. A before side shorter than the weeks the same-weekday band
    reads cannot hold that band, so the change is read against the plain
    before and after sides instead."""
    at: datetime = lanes.utc(marker.at)
    side = min(length, MARKER_SIDE)
    weeks = timedelta(weeks=change_points.BAND_WEEKS)
    return {
        "mode": BEFORE_MARKER,
        "marker_id": marker.id,
        "name": marker.name,
        "at": at,
        "before": {"start": at - side, "end": at},
        "after": {"start": at, "end": min(at + side, latest)},
        "baseline": SAME_WEEKDAY if side >= weeks else BEFORE_AFTER,
    }


def _short_sides(change: dict) -> list[str]:
    """The sides of a release with too few closed points to compare."""
    sides = change.get("sides") or {}
    return [
        side
        for side in sides
        if int(sides[side].get("n") or 0) < change_points.MIN_SEGMENT
    ]


def _baseline_source(compare: dict, change: dict, bucket: str) -> dict:
    """The row in the sources that says what a change around a release was
    read against, and when the bucket the release landed in was left out or
    a side had too few points."""
    name = compare.get("name") or "the release"
    word = f"Before and after {name}, against the same weekday"
    if compare.get("baseline") == BEFORE_AFTER:
        word = (
            f"Before and after {name}; fewer than four weeks before it, "
            "so no same-weekday baseline"
        )
    after = (change.get("sides") or {}).get("after") or {}
    if after.get("start") and _at(after["start"]) > _at(compare["at"]):
        word += (
            f". The {bucket} it landed in holds time from both sides, so it is left out"
        )
    if _short_sides(change):
        word += ". Too few points to compare the two sides yet"
    return {
        "source": BASELINE,
        "state": compare.get("baseline"),
        "origin": "",
        "event_id": None,
        "word": word,
    }


def metric_label(metric: dict, name: str = "") -> str:
    """A system metric's words, an Ask answer's label, or an eval's own
    name."""
    if metric["type"] == series.SYSTEM_METRIC:
        return str(METRIC_NAMES.get(metric["id"], metric["id"]))
    if metric["type"] == series.ASK_ANSWER:
        return f"“{metric['label']}” answers"
    return name or "the eval"


def metric_phrase(metric: dict, label: str, bucket: str) -> str:
    """How the number reads inside the verdict's sentence. A topic's measure
    is one noun phrase, "the Refund status resolution rate" (an eval, "the
    Tone pass rate in Refund status"), never the page's "Refund status ·
    Resolution rate" label with its dot; a total of each bucket says so
    ("cost per hour"); any other number reads as its label, "the number" when
    it has none."""
    if metric.get("type") == series.SYSTEM_METRIC:
        if metric.get("id") in series.ZERO_WHEN_EMPTY and label:
            return f"{label} per {bucket}"
    if metric.get("type") != topic_series.TYPE:
        return label or "the number"
    name = str(metric.get("name") or "").strip()
    measure = str(metric.get("measure_label") or "").strip()
    if not name or not measure:
        return label or "the number"
    eval_prefix = "Eval · "
    if measure.startswith(eval_prefix):
        return f"the {measure[len(eval_prefix) :]} pass rate in {name}"
    if measure == "Eval":
        return f"the eval's pass rate in {name}"
    return f"the {name} {measure[:1].lower()}{measure[1:]}"


def _window(explanation: WhyExplanation) -> tuple[datetime, datetime, str]:
    window = explanation.request["window"]
    return _at(window["start"]), _at(window["end"]), window["bucket"]


def _open() -> Any:
    return WhyExplanation.no_workspace_objects.filter(status__in=OPEN)


def _metric_readable(explanation: WhyExplanation) -> bool:
    """Whether the metric asked about can still be read: an eval must still
    be one of the project's own and not deleted, as was checked when the
    explanation was saved, and so must an Ask answer's run. The eval reads
    filter on the eval config alone, so this is checked again at the start
    of each stage and each recheck."""
    metric = explanation.request.get("metric") or {}
    if metric.get("type") == topic_series.TYPE:
        return topic_series.resolve(explanation.project, metric) is not None
    if metric.get("type") == series.ASK_ANSWER:
        return series.ask_question_readable(explanation.project_id, metric)
    if metric.get("type") != series.EVAL_METRIC:
        return True
    configs = CustomEvalConfig.no_workspace_objects.filter(
        id=metric["id"], project_id=explanation.project_id, deleted=False
    )
    return bool(configs.exists())


def _begin(explanation_id: str, stage: str) -> WhyExplanation:
    """The open explanation, marked running ``stage``."""
    found = _open().filter(id=explanation_id, project__deleted=False)
    explanation: WhyExplanation | None = found.select_related("project").first()
    if explanation is None or not _metric_readable(explanation):
        raise Stopped
    rows = _open().filter(id=explanation.id)
    if not rows.update(status=RUNNING, stage=stage, updated_at=timezone.now()):
        raise Stopped
    explanation.status, explanation.stage = RUNNING, stage
    return explanation


def _keep(explanation: WhyExplanation, stage: str, **parts: Any) -> None:
    """Adds ``parts`` to the result and counts ``stage`` done, only while the
    run is still at ``stage``: an attempt that outlived its time limit and
    finishes after the next stage began would drop that stage's parts."""
    result = {**explanation.result, **plain(parts)}
    progress = {"step": STAGES.index(stage) + 1, "steps": len(STAGES)}
    rows = _open().filter(id=explanation.id, stage=stage)
    if not rows.update(result=result, progress=progress, updated_at=timezone.now()):
        raise Stopped
    explanation.result, explanation.progress = result, progress


def _per_item(metric: dict, span_metrics) -> bool:
    """Whether a metric is a mean over items the compare and decompose reads
    can split: an eval (one with choices never gets this far), or a span
    metric they name. An Ask answer's share is neither, so its verdict rests
    on timing alone."""
    if metric["type"] == series.ASK_ANSWER:
        return False
    return bool(metric["type"] == series.EVAL_METRIC or metric["id"] in span_metrics)


def _unavailable(exc: Exception) -> bool:
    return bool(is_clickhouse_api_read_unavailable_error(exc))


def _bucket_start(at: datetime, bucket: str) -> datetime:
    """The start of the UTC hour or day bucket ``at`` falls in."""
    start: datetime = lanes.utc(at).replace(minute=0, second=0, microsecond=0)
    return start.replace(hour=0) if bucket == "day" else start


def _closed(
    points: list[dict], start: datetime, now: datetime, bucket: str
) -> list[dict]:
    """The points from ``start`` on whose bucket had closed at ``now``, in
    time order."""
    last = now - explain.STEP[bucket]
    return sorted(
        (point for point in points if start <= lanes.utc(point["t"]) <= last),
        key=lambda point: lanes.utc(point["t"]),
    )


def _readings(points: list[dict]) -> list[dict]:
    """The points that read something: a bucket that says it held no rows
    (``n`` 0) writes 0 or $0 for its value, which is no evidence that the
    number came back, so it is left out of the recovery check."""
    return [
        point
        for point in points
        if "n" not in point or point["n"] is None or int(point["n"]) > 0
    ]


def _whole_buckets(
    start: datetime, end: datetime, bucket: str
) -> tuple[datetime, datetime]:
    """The whole buckets inside ``[start, end)``: from the first bucket
    boundary at or after ``start`` to the last at or before ``end``. Empty,
    with both ends the same, when no whole bucket fits."""
    first = _bucket_start(start, bucket)
    if first < start:
        first += explain.STEP[bucket]
    return first, max(first, _bucket_start(end, bucket))


def _across_release(
    explanation: WhyExplanation, metric: dict, compare: dict, bucket: str, now: datetime
) -> tuple[dict, dict]:
    """The series and the change read around a release at ``t``: the closed
    points of the before side ``[t - d, t)`` against those of the after side
    ``[t, t + d)``, split at ``t`` itself. No break is searched for, so a
    stronger change elsewhere in the window is not what this reports.

    The series holds whole hour or day buckets, which cannot be split, so
    only the buckets wholly inside a side are read. A release between bucket
    boundaries lands in a bucket that holds time from both sides, and a side
    whose outer edge falls between boundaries has a bucket holding time
    outside it: those buckets are left out rather than counted as either
    side. The change keeps, as ``sides``, the buckets each side read and how
    many closed points it had."""
    at = _at(compare["at"])
    before = _whole_buckets(_at(compare["before"]["start"]), at, bucket)
    after = _whole_buckets(at, _at(compare["after"]["end"]), bucket)
    points: list[dict] = []
    unit = (
        topic_series.unit_of(metric)
        if metric["type"] == topic_series.TYPE
        else series.unit_of(metric)
    )
    if before[0] < after[1]:
        found = _series(explanation, metric, before[0], after[1], bucket, now)
        points, unit = found["points"], found["unit"]
    last = now - explain.STEP[bucket]
    closed = sorted(
        (
            {**point, "t": lanes.utc(point["t"])}
            for point in points
            if lanes.utc(point["t"]) <= last
            and any(lo <= lanes.utc(point["t"]) < hi for lo, hi in (before, after))
        ),
        key=lambda point: point["t"],
    )
    same_weekday = compare.get("baseline") == SAME_WEEKDAY
    change = change_points.split_at(
        closed, at, same_weekday=same_weekday, **_few_rule(metric, unit)
    )
    change = _with_range(change, unit)
    change["sides"] = {
        name: {
            "start": lo,
            "end": hi,
            "n": sum(1 for point in closed if lo <= point["t"] < hi),
        }
        for name, (lo, hi) in (("before", before), ("after", after))
    }
    kept = {"points": closed, "unit": unit, "as_of": _bucket_start(now, bucket)}
    return kept, change


def _group_series(explanation, metric, start, end, bucket, now):
    """``(series, change)`` of a group comparison: each group's closed points
    over the window, and the gap between them as ``groups.read`` reads it.
    The series is group ``a``'s, the group asked about; group ``b``'s points
    and level are its ``reference``, the line it is held against."""
    asked = explanation.request
    last = now - explain.STEP[bucket]
    sides: dict[str, dict] = {}
    for side in groups.SIDES:
        if metric["type"] == topic_series.TYPE:
            narrowed = groups.side_metric(
                _topic_metric(explanation, metric), asked, side
            )
            found = topic_series.build(
                explanation.project, narrowed, start, end, bucket
            )
        else:
            found = series.build(
                explanation.project,
                metric,
                start,
                end,
                bucket,
                now=now,
                filters=groups.side_filters(asked, side),
            )
        closed = [point for point in found["points"] if lanes.utc(point["t"]) <= last]
        sides[side] = {**found, "points": closed}
    group_a, group_b = sides["a"], sides["b"]
    split = groups.split_of(asked)
    totals = metric["type"] == series.SYSTEM_METRIC
    totals = totals and metric.get("id") in series.ZERO_WHEN_EMPTY
    unit = str(group_a.get("unit") or "")
    change = groups.read(
        group_a["points"], group_b["points"], split, unit=unit, totals=totals
    )
    kept = {
        **group_a,
        "as_of": _bucket_start(now, bucket),
        "reference": {
            "label": split.get("b"),
            "points": group_b["points"],
            "level": change["groups"]["b"]["level"],
        },
    }
    return kept, change


def _compared_stretch(explanation) -> tuple[datetime, datetime] | None:
    """The window of a question that compares two stretches of a live topic's
    days, as its page does ("vs the previous 7 days"); None for any other.
    Whatever changed anywhere in it can set the two apart, so it is where
    changes are looked for, not only the days before the second stretch."""
    asked = explanation.request
    metric = asked.get("metric") or {}
    if metric.get("type") != topic_series.TYPE or metric.get("run_id"):
        return None
    if not asked.get("split_at") or asked.get("compare"):
        return None
    start, end, _ = _window(explanation)
    return start, end


def _compared_sides(explanation):
    """The two stretches of days ``_compared_stretch`` holds, ``(start, end)``
    each, the earlier first; None for any other question. The earlier one can
    end before the later one starts (``before_end``): today against the same
    day last week. The days between are in neither."""
    stretch = _compared_stretch(explanation)
    if stretch is None:
        return None
    asked = explanation.request
    split = _at(asked["split_at"])
    until = _at(asked["before_end"]) if asked.get("before_end") else split
    return (stretch[0], until), (split, stretch[1])


def _topic_change(explanation, metric, sides, closed) -> dict:
    """The change between the two stretches ``sides`` over a topic's
    sessions: each one's level over all of them, the change the topic's page
    shows, and whether that page and the Topics list call it one
    (``topic_series.judged``). ``among`` is what the change is among those of
    the topics tested with it, None for one judged by itself."""
    topic = _topic_metric(explanation, metric)
    before, after = (
        topic_series.level(explanation.project, topic, *side) for side in sides
    )
    found = topic_series.judged(explanation.project, topic, before, after)
    timed = [{**point, "t": lanes.utc(point["t"])} for point in closed]
    change: dict = change_points.level_split(
        timed,
        before,
        after,
        moved=found["moved"],
        p=found["p"],
        fewest=_fewest(topic_series.unit_of(topic)),
    )
    return {**change, AMONG: found["among"]}


def _by_chance(change: dict) -> bool:
    """Whether the gap would pass by itself and is only within what chance
    gives among the topics' changes. Its split still reads, in grey."""
    return bool(change.get("is_noise") and change.get(AMONG))


def _fewest(unit: str) -> int:
    """The rows a point holds at least to count as one, for the normal range
    and for whether the number moved or came back: a rate of a few rows reads
    0% or 100%."""
    return change_points.FEW_ROWS if unit == "%" else 0


def _few_rule(metric: dict, unit: str) -> dict[str, Any]:
    """How ``change_points`` reads a number's points of fewer than ``_fewest``
    rows. A project's own rate can change in them by the order they came in
    (``by_order``). A topic's and an Ask answer's go only by the rows they hold
    together: the Topics list and the Ask page call nothing a change from fewer
    than 30 rows a side."""
    rule: dict[str, Any] = {"fewest": _fewest(unit)}
    if rule["fewest"] and metric["type"] in (series.SYSTEM_METRIC, series.EVAL_METRIC):
        rule["by_order"] = True
    return rule


def _with_range(change: dict, unit: str) -> dict:
    """``change`` without a normal range that says nothing
    (``explain.says_nothing``), and ``wide`` when it had one, so the answer
    says why it shows none."""
    if not explain.says_nothing(change.get("normal_band"), unit):
        return change
    return {**change, "normal_band": change_points.NO_BAND, "wide": True}


def read_series(explanation_id: str, now: datetime | None = None) -> None:
    """The metric's closed points over the window, and where it changed. The
    bucket still filling at ``now`` is left out, as the truth check leaves it
    out: a count or a cost there holds only part of its spans, so it would
    read low and skew the fit and the last point. The series keeps
    ``as_of``, the end of the last bucket that had closed at ``now``: no
    bucket later than it was read, and for day buckets it can be most of a
    day before the snapshot time. Around a release, the change is the
    difference across it, as ``_across_release`` reads it."""
    explanation = _begin(explanation_id, SERIES)
    now = now or timezone.now()
    start, end, bucket = _window(explanation)
    metric = explanation.request["metric"]
    release = explanation.request.get("compare") or {}
    if release.get("mode") == BEFORE_MARKER:
        kept, change = _across_release(explanation, metric, release, bucket, now)
        _keep(explanation, SERIES, series=kept, change=change)
        return
    if groups.is_groups(explanation.request):
        kept, change = _group_series(explanation, metric, start, end, bucket, now)
        _keep(explanation, SERIES, series=kept, change=change)
        return
    found = _series(explanation, metric, start, end, bucket, now)
    last = now - explain.STEP[bucket]
    closed = [point for point in found["points"] if lanes.utc(point["t"]) <= last]
    # What the bucket still filling holds, so an empty series can say its
    # only readings are not closed yet.
    pending = sum(
        int(point.get("n") or 0)
        for point in found["points"]
        if lanes.utc(point["t"]) > last
    )
    compare = explanation.request.get("compare") or {}
    same_weekday = compare.get("baseline", SAME_WEEKDAY) == SAME_WEEKDAY
    few_rule = _few_rule(metric, found["unit"])
    split_at = explanation.request.get("split_at")
    sides = _compared_sides(explanation)
    if split_at and metric["type"] == series.ASK_ANSWER:
        # Across the time the Ask page saw the share step, by the rule the
        # page used, on the rows' counts rather than the hours' shares.
        change = change_points.share_split(
            closed, _at(split_at), same_weekday=same_weekday
        )
    elif sides is not None:
        # The two stretches a topic's page compares, by its own numbers and
        # its own rule for what counts as a change.
        change = _topic_change(explanation, metric, sides, closed)
    elif split_at:
        # Across the time asked for (Compare's "Previous 7 days"): the days
        # after it against the days before it, with no break searched for.
        timed = [{**point, "t": lanes.utc(point["t"])} for point in closed]
        change = change_points.split_at(
            timed, _at(split_at), same_weekday=same_weekday, **few_rule
        )
    else:
        # What moved the number most, not the first small move of the window.
        change = change_points.detect(
            closed, same_weekday=same_weekday, largest=True, **few_rule
        )
        onset = change.get("onset")
        if (
            onset
            and metric["type"] == series.ASK_ANSWER
            and bucket == "day"
            and _thin_side(closed, change) is None
        ):
            # A question answered only a few times an hour is read by whole
            # days (the page asks so), and a test that weighs a handful of
            # days the same makes a 1-SE wobble look like a step. A break
            # found there stands only by the Ask page's rule on the rows'
            # counts across it. A side with too few rows is left to decide,
            # which says so.
            change = change_points.share_split(
                closed, onset["t"], same_weekday=same_weekday
            )
    kept = {**found, "points": closed, "as_of": _bucket_start(now, bucket)}
    if pending:
        kept["pending_n"] = pending
    _keep(explanation, SERIES, series=kept, change=_with_range(change, found["unit"]))


def _chart_breaks(project, config_id, points, since, until, found, settings_since):
    """Keep annotations separate from candidate causes. Read only the measured
    eval in plotted hours not already covered, within the usual read budget."""
    times = [_at(point["t"]) for point in points]
    start, end = min(times), max(times)
    lo, hi = events.whole_hours(start, end + timedelta(microseconds=1))
    measured = [
        event
        for event in found["events"]
        if event["kind"] == "eval"
        and (event.get("diff") or {}).get("config_id") == config_id
    ]
    first, last = events.whole_hours(since, until)
    gaps = [(lo, min(first, hi)), (max(last, lo), hi)]
    if any(
        row["source"] == "eval" and row["state"] == lanes.UNAVAILABLE
        for row in found["sources"]
    ):
        gaps = [(lo, hi)]
    for lo, hi in gaps:
        while lo < hi:
            stop = min(hi, lo + EVENTS_SPAN)
            try:
                _, changes = eval_lane.collect(
                    project,
                    lo,
                    stop,
                    events.clickhouse_rows,
                    config_id=config_id,
                    settings_since=settings_since,
                )
            except Exception as exc:
                if not _unavailable(exc):
                    raise
            else:
                measured.extend(changes)
            lo = stop
    # A new hash can first score rows in the chunk after its version was
    # created. Use the same association window without changing cause events.
    versions = [event for event in measured if event["diff"].get("version") is not None]
    breaks = []
    for event in sorted(measured, key=lambda item: item["at"]):
        last_old_hour = settings_since.get(event["id"])
        if last_old_hour is not None:
            rollout = eval_lane.rollout_version(
                versions, config_id, last_old_hour, event["at"]
            )
            if rollout is not None:
                versions.remove(rollout)
                continue
        if start <= event["at"] <= end:
            # The eval's own name and version ("Tone v4"), as the chart labels
            # the break.
            breaks.append(
                {
                    "at": event["at"],
                    "version": event["diff"].get("version"),
                    "label": event.get("label") or "",
                }
            )
    return {"config_id": config_id, "points": breaks}


def _changes(project, since, until) -> dict:
    """The changes in ``[since, until)``, every one of them: days longer than
    one read covers (EVENTS_SPAN) are read in parts of it."""
    longer = {"longest": EVENTS_SPAN} if until - since > EVENTS_SPAN else {}
    found: dict = events.collect(project, since, until, **longer)
    return found


def collect_events(explanation_id: str) -> None:
    """The changes from the fit window before the onset to the window's end,
    or of the whole window when nothing moved, and every lane's state."""
    explanation = _begin(explanation_id, EVENTS)
    start, end, _ = _window(explanation)
    change = _change_back(explanation.result.get("change") or {})
    since = max(start, (_anchor(change) or end) - explain.FIT_BEFORE)
    if _onset(change) is None:
        # Nothing moved, so there is no day to look just before: a change
        # anywhere in the days read is named, never "No change", as far back
        # as one read covers.
        since = max(start, end - EVENTS_SPAN)
    until = min(end, since + EVENTS_SPAN)
    if _compared_stretch(explanation) is not None:
        # Every day compared, however many: read in parts of EVENTS_SPAN.
        since, until = start, end
    metric = explanation.request.get("metric") or {}
    chart = {}
    points = (explanation.result.get("series") or {}).get("points")
    if metric.get("type") == series.EVAL_METRIC and points:
        settings_since: dict[str, datetime] = {}
        found = events.collect(
            explanation.project, since, until, settings_since=settings_since
        )
        chart["eval_breaks"] = _chart_breaks(
            explanation.project,
            str(metric["id"]).lower(),
            points,
            since,
            until,
            found,
            settings_since,
        )
    else:
        found = _changes(explanation.project, since, until)
    if since > start:
        earlier = events.recorded(explanation.project, start, since)
        found = _with_recorded(found, earlier)
    _keep(
        explanation,
        EVENTS,
        lanes=_lane_rows(found),
        events=found["events"],
        events_window={"start": since, "end": until},
        **chart,
    )


def _lane_rows(found: dict) -> list[dict]:
    """The lanes' states an events read found, as a snapshot keeps them: the
    lane it read without one of its parts says which (``unchecked``). With
    nothing seen in the rest of it, whether the project has the lane is not
    known: it could not be read, rather than not connected."""
    parts = found.get("unchecked") or []

    def kept(row: dict) -> dict:
        if not parts or row["source"] != MODEL_LANE:
            return row
        if row["state"] == lanes.NOT_CONNECTED:
            return {**row, "state": lanes.UNAVAILABLE}
        return {**row, "unchecked": parts}

    return [kept(row) for row in found["sources"]]


def _with_recorded(found: dict, earlier: dict) -> dict:
    """``found`` with the changes Postgres holds earlier in the window
    (``events.recorded``): each one not already read, and the lanes they
    connect. A lane read as connected or unavailable keeps its state."""
    seen = {event["id"] for event in found["events"]}
    added = [event for event in earlier["events"] if event["id"] not in seen]
    connected = {
        row["source"]: row["origin"]
        for row in earlier["sources"]
        if row["state"] == lanes.CONNECTED
    }
    sources = []
    for row in found["sources"]:
        origin = connected.get(row["source"])
        if row["state"] == lanes.NOT_CONNECTED and origin:
            row = {**row, "state": lanes.CONNECTED, "origin": origin}
        sources.append(row)
    merged = sorted([*added, *found["events"]], key=lambda event: event["at"])
    return {**found, "sources": sources, "events": merged}


def _fits(event: dict, onset: datetime, bucket: str, stretch=None) -> bool:
    # A change folded with the release that shipped it fits from when the
    # release landed (around that release, it is the change at the split).
    at: datetime = explain.shipped_at(event)
    if stretch is not None:
        # Two stretches compared: any change in them (``_compared_stretch``).
        inside: bool = stretch[0] <= at < stretch[1]
        return inside
    return onset - explain.FIT_BEFORE <= at < explain.bucket_end(onset, bucket)


def span_release(event: dict) -> str | None:
    """The name the spans give a release that rolled out on them (it has a
    ramp): a release read from the spans by its name, a marked one by the
    name the spans matched it on. None for anything else, a release no span
    names among them."""
    if event["kind"] != "agent" or not event.get("ramp"):
        return None
    if event.get("origin") == agent_lane.FROM_SPANS:
        name = str(event.get("ref") or "").strip()
    elif event.get("origin") == agent_lane.FROM_MARKERS:
        # The spans' own name, as the agent lane kept it with the ramp.
        name = str(event.get(agent_lane.SPAN_NAME) or "").strip()
    else:
        return None
    return name or None


def _comparable(event: dict) -> bool:
    """A change the reads can split traces by: a prompt version Prompts
    knows, a model, or a release, that ramped up on spans. A label move or a
    version no span ran yet has no ramp, and "removed from" read as "with"
    would be backwards. A speech model is no trace's LLM model, so it is not
    split by."""
    if span_release(event) is not None:
        return True
    if event["kind"] not in COMPARED_KINDS or not event.get("ref"):
        return False
    if not event.get("ramp") or model_lane.is_speech(event):
        return False
    if event["kind"] == "prompt":
        try:
            UUID(str(event["ref"]))
        except ValueError:
            return False
    return True


def candidates(found: list[dict], onset: datetime, bucket: str) -> list[dict]:
    """The changes to compare: those that fit by timing and can be split,
    nearest the onset first, each prompt version or model once, at most
    MAX_COMPARED."""
    near = sorted(
        (event for event in found if _fits(event, onset, bucket)),
        key=lambda event: (abs(lanes.utc(event["at"]) - onset), event["id"]),
    )
    picked: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for event in near:
        key = (event["kind"], str(event.get("ref")))
        if key in seen or not _comparable(event):
            continue
        seen.add(key)
        picked.append(event)
    return picked[:MAX_COMPARED]


def topic_candidates(
    found: list[dict], onset: datetime, bucket: str, stretch=None
) -> list[dict]:
    """The changes to compare over a topic's own sessions, nearest the onset
    first: at most MAX_COMPARED of ``_topic_changes``."""
    return _topic_changes(found, onset, bucket, stretch)[:MAX_COMPARED]


def _topic_changes(
    found: list[dict], onset: datetime, bucket: str, stretch=None
) -> list[dict]:
    """The changes a topic's sessions can be split by: as ``candidates``,
    but a prompt version or a model needs no ramp on the spans. A topic's
    sessions keep what they ran themselves, so a version the sampled spans
    never named can still be compared over them; a version no session ran
    leaves the with group empty, and so stays unchecked. A label moved onto
    a version is not a new version, so it is never compared. A named release
    is compared too: a topic's sessions keep the release they ran. A question
    that compares two stretches of days (``stretch``) takes any change in
    them."""
    near = sorted(
        (event for event in found if _fits(event, onset, bucket, stretch)),
        key=lambda event: (abs(lanes.utc(event["at"]) - onset), event["id"]),
    )
    picked: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for event in near:
        key = (event["kind"], str(event.get("ref")))
        if key in seen or not (_named_version(event) or _named_release(event)):
            continue
        seen.add(key)
        picked.append(event)
    return picked


def _broke_at(explanation) -> datetime | None:
    """Where the number shifted most inside the days a question reads,
    whatever it sets against each other. With no shift that stands out, as one
    of the last days does not yet, it is where they part best
    (``change_points.parted_at``); None when they read the same throughout."""
    kept = explanation.result.get("series") or {}
    points = [{**point, "t": _at(point["t"])} for point in kept.get("points") or []]
    fewest = _fewest(str(kept.get("unit") or ""))
    onset = _onset(change_points.detect(points, largest=True, fewest=fewest))
    at = onset["t"] if onset else change_points.parted_at(points)
    return lanes.utc(at) if at else None


def _topic_picks(explanation, metric, found, at, bucket):
    """``(picked, left, shares)``: the changes to compare over a topic's own
    sessions, those left out of it, and how much of each compared stretch of
    days ran each of them. Any question but one across two stretches takes
    those nearest its onset, and says nothing of the others.

    Two stretches meet where the range asked about starts, which says nothing
    of where the number broke. So the changes that fit the day it shifted most
    by timing, as they would fit an onset, come first, at most MAX_COMPARED:
    one that came late holds a small share of the second stretch, however much
    it broke, while any that landed early and stayed holds nearly all of it.
    The rest go by how much more, or less, of the sessions had what they did
    in the second (``explain.differs``), which one read tells for all of them,
    so a version whose place an equal one took comes last."""
    stretch = _compared_stretch(explanation)
    if stretch is None:
        return topic_candidates(found, at, bucket), [], {}
    named = _topic_changes(found, at, bucket, stretch)
    # What became of a change is told by the later ones of its line, which the
    # snapshot may hold when ``found`` are only those read since.
    saved = _read_events(explanation, explanation.result.get("events") or [])
    held = {event["id"] for event in named}
    others = _topic_changes(saved, at, bucket, stretch)
    others = [event for event in others if event["id"] not in held]
    shares = _stretch_shares(explanation, metric, [*named, *others])
    broke = _broke_at(explanation) if len(named) > MAX_ACROSS else None

    def away(event) -> float:
        gap: timedelta = lanes.utc(event["at"]) - (broke or at)
        return abs(gap.total_seconds())

    def ran(event) -> bool:
        # A release of another service than the topic's sessions ran is none
        # of its changes, whenever it landed.
        found = shares.get(event["id"]) or {}
        own = found.get("before") or found.get("after")
        return not shares or bool(own or explain.differs(found))

    near: list[dict] = []
    if broke is not None:
        near = [event for event in named if ran(event) and _fits(event, broke, "day")]
    first = {event["id"] for event in sorted(near, key=away)[:MAX_COMPARED]}
    named.sort(
        key=lambda event: (
            event["id"] not in first,
            -explain.differs(shares.get(event["id"])),
            away(event),
        )
    )
    return named[:MAX_ACROSS], named[MAX_ACROSS:], shares


def _named_release(event: dict) -> bool:
    """A release with a name, as its marker or the spans name it: a topic's
    sessions keep the release they ran under that name. A note marked by
    hand is not a release."""
    if event["kind"] != "agent" or not str(event.get("label") or "").strip():
        return False
    return event.get("origin") in (
        agent_lane.FROM_MARKERS,
        agent_lane.FROM_SPANS,
    )


def _named_version(event: dict) -> bool:
    """A prompt version Prompts knows by its id, or a model: what a topic's
    sessions record they ran. A label moved onto a version is not one, and
    neither is a speech model."""
    if event["kind"] not in COMPARED_KINDS or not event.get("ref"):
        return False
    if str(event["id"]).startswith("prompt:label-") or model_lane.is_speech(event):
        return False
    if event["kind"] == "prompt":
        try:
            UUID(str(event["ref"]))
        except ValueError:
            return False
    return True


def _compare_window(event, onset, start, end) -> tuple[datetime, datetime]:
    """The days a change is compared over: from before it landed to some days
    after the onset, or after itself when it landed later still (in the second
    of two stretches compared)."""
    at = lanes.utc(event["at"])
    until = onset + COMPARE_AFTER
    if at >= until:
        until = at + COMPARE_AFTER
    return max(start, at - explain.FIT_BEFORE), min(end, until)


def _own_lane(explanation, event: dict, added: list[dict], peers) -> list[dict]:
    """The other changes of this one's lane, oldest first: each model, version
    of its template (``peers``) or named release, new or gone back to.
    ``added`` are changes read since the snapshot's own."""
    kind = event["kind"]

    def shares(other: dict) -> bool:
        if other["kind"] != kind:
            return False
        if kind == "agent":
            return _named_release(other) and other["label"] != event["label"]
        if not _named_version(other) or other["ref"] == event["ref"]:
            return False
        return kind != "prompt" or str(other["ref"]) in peers

    found = [*_events_back(explanation.result.get("events") or []), *added]
    return [other for other in _by_time(found) if shares(other)]


def _successors(event: dict, lane: list[dict]) -> list[dict]:
    """The changes of its ``lane`` that came after this one, oldest first."""
    at = lanes.utc(event["at"])
    return [other for other in lane if lanes.utc(other["at"]) > at]


def _first_seen(event: dict, lane: list[dict]) -> list[dict]:
    """The successors of this change that were not there before it, so what ran
    them says nothing of what it changed. Going back to a model or a release
    that ran before is not one, however the return was recorded: that is what
    this change is held against. It ran before when the return says so (a
    model used again, a release sent as a rollback), or when what this change
    replaced or an earlier change of the lane goes by its name (a model's
    without its provider, as another one can serve it)."""
    from tracer.services.why.topic_compare import model_values, values_of

    at = lanes.utc(event["at"])
    earlier = [other for other in lane if lanes.utc(other["at"]) < at]
    before = {name for other in earlier for name in values_of(other)}
    for other in (event, *earlier):
        if replaced := model_lane.replaced(other):
            before |= model_values(replaced)
    return [
        other
        for other in _successors(event, lane)
        if not (
            model_lane.is_return(other)
            or agent_lane.is_rollback(other)
            or values_of(other) & before
        )
    ]


def _held_over(explanation, event: dict, followers: list[dict]) -> list[tuple]:
    """The stretches of time a change's share of the metric is counted over,
    for its part of the move (``compare._later_share``). First the days the
    level after the move is read from, the ones the headline's change is
    measured over: no later one, on which the change may be rolled back and
    the number back where it was. Then the part of them before the next change
    of its lane came (``followers``), when one did: a version, a model or a
    release that went out on top of it takes nothing from what it did, and a
    part larger than the move is held to the move (``explain._decide``). A
    question that sets two stretches of days apart (``split_at``) is measured
    over the whole of the second, whatever happened in it, so there the first
    alone counts."""
    start, end, bucket = _window(explanation)
    change = _change_back(explanation.result.get("change") or {})
    onset = _onset(change)
    if onset is None:
        return []
    _, (since, until) = split_windows(change, onset, start, end, bucket)
    if followers and not explanation.request.get("split_at"):
        landed = max(since, lanes.utc(event["at"]))
        followed = min(until, lanes.utc(followers[0]["at"]))
        return [(since, until), (landed, followed)]
    return [(since, until)]


def _topic_comparisons(
    explanation: WhyExplanation, metric: dict, onset: dict | None, window, bucket
) -> tuple[dict[str, dict], dict[str, str], str | None, dict[str, dict | None]]:
    """``(comparisons, skipped, reason, left out)`` for a topic's measure: each
    candidate change's same-days comparison over the topic's own sessions
    (``topic_compare``), read up to the window's last closed bucket, and the
    shares of the changes two compared stretches left out (``_topic_picks``).
    A saved report's sample is not compared: its units are a sample, not the
    topic's sessions on each day. A percentile is not a mean of its sessions,
    so it is not compared either."""
    from tracer.services.why import topic_compare

    comparisons: dict[str, dict] = {}
    skipped: dict[str, str] = {}
    if metric.get("run_id"):
        return comparisons, skipped, SCOPE_NOT_SUPPORTED, {}
    if onset is None:
        return comparisons, skipped, NO_CHANGE, {}
    if not topic_compare.supported(metric):
        return comparisons, skipped, METRIC_NOT_SUPPORTED, {}
    at = lanes.utc(onset["t"])
    found = _read_events(explanation, explanation.result.get("events") or [])
    picked, left, shares = _topic_picks(explanation, metric, found, at, bucket)
    comparisons, skipped = _topic_reads(explanation, metric, picked, at, window, shares)
    skipped.update({event["id"]: LEFT_OUT for event in left})
    left_out = {event["id"]: shares.get(event["id"]) for event in left}
    return comparisons, skipped, None, left_out


def _topic_read(explanation, metric, event, added, peers, window) -> dict | None:
    """One change's same-days comparison over the topic's own sessions in
    ``window`` (``topic_compare.compare_change``). A later model or release
    that some of them ran before the change is one gone back to, also when
    nothing recorded says so (a deploy sends its marker whatever it ships)."""
    from tracer.services.why import topic_compare

    since, until = window
    lane = _own_lane(explanation, event, added, peers)
    followers = _first_seen(event, lane)
    if followers and event["kind"] != "prompt":
        ran = topic_compare.ran_before(explanation.project, metric, event, since)
        followers = [
            other for other in followers if not topic_compare.values_of(other) & ran
        ]
    read: dict | None = topic_compare.compare_change(
        explanation.project,
        metric,
        since,
        until,
        event,
        peers,
        after=_held_over(explanation, event, followers),
        followers=followers,
        successors=_successors(event, lane),
    )
    return read


def _topic_reads(explanation, metric, picked, at, window, shares, added=()):
    """``(comparisons, skipped)``: each picked change's same-days comparison
    over the topic's own sessions, with its ``shares`` of two compared
    stretches of days, or why it has none. ``added`` are changes the snapshot
    does not hold yet."""
    comparisons: dict[str, dict] = {}
    skipped: dict[str, str] = {}
    start, end = window
    for event in picked:
        peers: list[str] | None = []
        if event["kind"] == "prompt":
            peers = _compare().prompt_peers(explanation.project, str(event["ref"]))
            if peers is None:
                skipped[event["id"]] = NOT_FOUND
                continue
        days = _compare_window(event, at, start, end)
        try:
            read = _topic_read(explanation, metric, event, added, peers, days)
        except ValueError:
            # A filtered topic whose sessions could not all be resolved.
            skipped[event["id"]] = UNAVAILABLE
            continue
        except Exception as exc:
            if not _unavailable(exc):
                raise
            skipped[event["id"]] = UNAVAILABLE
            continue
        if read is None:
            skipped[event["id"]] = NOT_FOUND
        else:
            if event["id"] in shares:
                read["shares"] = shares[event["id"]]
            comparisons[event["id"]] = read
    return comparisons, skipped


def _stretch_shares(explanation, metric, changes) -> dict[str, dict]:
    """How much of each compared stretch of days ran each change
    (``topic_compare.shares``), which says what it explains of the gap
    between them; {} for any other question, or when it can't be read."""
    from tracer.services.why import topic_compare

    sides = _compared_sides(explanation)
    if sides is None or not changes:
        return {}
    try:
        return topic_compare.shares(explanation.project, metric, sides, changes)
    except ValueError:
        # A filtered topic whose sessions could not all be resolved.
        return {}
    except Exception as exc:
        if not _unavailable(exc):
            raise
        return {}


def _project_reads(explanation, metric, module, picked, at, window, added=()):
    """``(comparisons, skipped)``: each picked change's same-days comparison
    over the project's traces, or why it has none. ``added`` are changes the
    snapshot does not hold yet."""
    comparisons: dict[str, dict] = {}
    skipped: dict[str, str] = {}
    start, end = window
    for event in picked:
        kind, value = event["kind"], str(event["ref"])
        released = span_release(event)
        if released is not None:
            # A release splits traces by the name their spans carry.
            kind, value = module.why_compare.RELEASE, released
        candidate: dict = {"kind": kind, "value": value}
        peers: list[str] | None = []
        if kind == "prompt":
            peers = module.prompt_peers(explanation.project, value)
        if peers is None:
            skipped[event["id"]] = NOT_FOUND
            continue
        lane = _own_lane(explanation, event, added, peers)
        if released is not None:
            # Traces are split by the names the spans give: a marked release
            # that no span shows coming up is not a new one to them.
            lane = [other for other in lane if span_release(other)]
        followers = _first_seen(event, lane)
        later = [span_release(other) or str(other["ref"]) for other in followers]
        if kind == "prompt":
            candidate["peers"] = [peer for peer in peers if peer not in later]
        if later:
            candidate["later"] = later
        if replaced := model_lane.replaced(event):
            candidate["replaces"] = replaced
            if after_it := [str(other["ref"]) for other in _successors(event, lane)]:
                candidate["successors"] = after_it
        since, until = _compare_window(event, at, start, end)
        try:
            comparisons[event["id"]] = module.compare(
                explanation.project,
                metric,
                since,
                until,
                candidate,
                module.default_balance(kind),
                after=_held_over(explanation, event, followers),
            )
        except module.SessionsOnly:
            skipped[event["id"]] = SESSIONS_ONLY
        except Exception as exc:
            if not _unavailable(exc):
                raise
            skipped[event["id"]] = UNAVAILABLE
    return comparisons, skipped


def compare_candidates(explanation_id: str) -> None:
    """Each candidate change's same-days comparison, by event id; changes
    that could not be compared are kept with the reason, and so is the reason
    none was compared when nothing moved or the metric cannot be split."""
    explanation = _begin(explanation_id, COMPARE)
    start, end, bucket = _window(explanation)
    metric = explanation.request["metric"]
    onset = _onset(_change_back(explanation.result.get("change") or {}))
    comparisons: dict[str, dict] = {}
    skipped: dict[str, str] = {}
    reason: str | None = None
    if groups.is_groups(explanation.request):
        # No change is timed between two groups on the same days, so none is
        # compared; the gap is split by what the groups ran instead.
        _keep(
            explanation,
            COMPARE,
            comparisons=comparisons,
            compare_skipped=skipped,
            compare_reason=GROUPS,
        )
        return
    if metric["type"] == topic_series.TYPE:
        as_of = _at(explanation.result["series"]["as_of"])
        topic = _topic_metric(explanation, metric)
        comparisons, skipped, reason, left_out = _topic_comparisons(
            explanation, topic, onset, (start, min(end, as_of)), bucket
        )
        sides = _compared_sides(explanation)
        between = None
        if sides is not None and sides[0][1] < sides[1][0]:
            between = (sides[0][1], sides[1][0])
        _keep(
            explanation,
            COMPARE,
            comparisons=comparisons,
            compare_skipped=skipped,
            compare_reason=reason,
            not_compared=left_out,
            # Of two stretches of days, over all of both, as the headline.
            topic_evidence=topic_series.evidence(
                explanation.project,
                topic,
                start,
                end if sides is not None else min(end, as_of),
                between,
            ),
        )
        return
    if scope_filters(explanation.request):
        _keep(
            explanation,
            COMPARE,
            comparisons=comparisons,
            compare_skipped=skipped,
            compare_reason=SCOPE_NOT_SUPPORTED,
        )
        return
    # An Ask answer is decided before the compare service loads: its verdict
    # rests on timing alone, so the service is never needed for it.
    module = None if metric["type"] == series.ASK_ANSWER else _compare()
    if onset is None:
        reason = NO_CHANGE
    elif module is None or not _per_item(metric, module.why_compare.SYSTEM_METRICS):
        reason = METRIC_NOT_SUPPORTED
    else:
        at = lanes.utc(onset["t"])
        found = _read_events(explanation, explanation.result.get("events") or [])
        picked = candidates(found, at, bucket)
        comparisons, skipped = _project_reads(
            explanation, metric, module, picked, at, (start, end)
        )
    _keep(
        explanation,
        COMPARE,
        comparisons=comparisons,
        compare_skipped=skipped,
        compare_reason=reason,
    )


def split_change(explanation_id: str) -> None:
    """The change split by service: before the onset against after it, over
    windows of the same length where the window allows. Cost is split into
    its two factors instead, and keeps no segment key."""
    explanation = _begin(explanation_id, DECOMPOSE)
    start, end, bucket = _window(explanation)
    metric = explanation.request["metric"]
    change = _change_back(explanation.result.get("change") or {})
    onset = _onset(change)
    split: dict | None = None
    reason: str | None = None
    if groups.is_groups(explanation.request):
        _keep(
            explanation,
            DECOMPOSE,
            decompose=_group_split(explanation, metric, onset, start, end),
        )
        return
    if metric["type"] == topic_series.TYPE:
        _keep(
            explanation,
            DECOMPOSE,
            decompose=_topic_split(explanation, metric, change, onset, bucket),
        )
        return
    if scope_filters(explanation.request):
        _keep(
            explanation,
            DECOMPOSE,
            decompose={
                "segment_key": SEGMENT_KEY,
                "split": None,
                "reason": SCOPE_NOT_SUPPORTED,
            },
        )
        return
    # As in compare_candidates: an Ask answer never loads the service.
    module = None if metric["type"] == series.ASK_ANSWER else _decompose()
    cost = metric["type"] == series.SYSTEM_METRIC and metric["id"] == COST_METRIC
    key = None if cost else SEGMENT_KEY
    if onset is None:
        reason = NO_CHANGE
    elif module is None or not (
        cost or _per_item(metric, module.why_decompose.SPAN_VALUES)
    ):
        reason = METRIC_NOT_SUPPORTED
    else:
        before, after = split_windows(change, onset, start, end, bucket)
        try:
            split = module.build(explanation.project, metric, before, after, key)
        except module.TooManySegments:
            reason = TOO_MANY_SEGMENTS
        except Exception as exc:
            if not _unavailable(exc):
                raise
            reason = UNAVAILABLE
        if split is not None and not cost:
            reason = _too_few_values(split) or reason
    _keep(
        explanation,
        DECOMPOSE,
        decompose={"segment_key": key, "split": split, "reason": reason},
    )


def _group_split(explanation, metric, onset, start, end) -> dict:
    """The gap between two groups split by what their sessions ran
    (``groups.attribute``): a topic's measure only, over the days its series
    read. A system metric's spans keep no session's lanes to split by, and a
    gap the same-days test did not separate has nothing to split."""
    empty: dict[str, Any] = {"segment_key": None, "split": None, "lanes": []}
    if onset is None:
        return {**empty, "reason": NO_CHANGE}
    if metric["type"] != topic_series.TYPE or metric.get("run_id"):
        return {**empty, "reason": SCOPE_NOT_SUPPORTED}
    as_of = _at(explanation.result["series"]["as_of"])
    window = (start, min(end, as_of))
    topic = _topic_metric(explanation, metric)
    part: dict = groups.attribute(
        explanation.project, topic, explanation.request, window
    )
    return part


def split_windows(change: dict, onset: dict, start, end, bucket: str):
    """``(before, after)``: the windows the change is split over, the same
    days the headline's change reads its two levels from (the change point's
    segment before the onset and the one after it), so the split's
    "overall" is the headline's change and not that of a window of another
    length. Without those segments, a before window as long as the after
    one."""
    at = lanes.utc(onset["t"])
    segments = change.get("segments") or []
    first = next((s for s in segments if lanes.utc(s["end"]) < at), None)
    later = next((s for s in segments if lanes.utc(s["start"]) >= at), None)
    lo = max(start, lanes.utc(first["start"])) if first else max(start, at - (end - at))
    hi = min(end, lanes.utc(later["end"]) + explain.STEP[bucket]) if later else end
    return (lo, at), (at, max(at, hi))


def _too_few_values(split: dict) -> str | None:
    """Why a split has nothing to show: no value of the key in the windows,
    or one only, which has nothing to compare across."""
    values = sum(1 for row in split.get("segments") or [] if row["kind"] == "value")
    if values == 0:
        return NO_SEGMENTS
    return ONE_SEGMENT if values == 1 else None


def _topic_split(explanation, metric, change, onset, bucket) -> dict:
    """A topic's change split by the attribute its sessions moved most
    unevenly across (``topic_compare.auto_split``), over the same windows as
    the headline. The attributes a compared change is itself a value of are
    left out: a split by one would only draw the change again. A report's
    sample and a percentile are not split."""
    from tracer.services.why import topic_compare

    empty = {"segment_key": None, "split": None}
    if metric.get("run_id"):
        return {**empty, "reason": SCOPE_NOT_SUPPORTED}
    if onset is None and not _by_chance(change):
        return {**empty, "reason": NO_CHANGE}
    if not topic_compare.supported(metric):
        return {**empty, "reason": METRIC_NOT_SUPPORTED}
    start, end, _ = _window(explanation)
    as_of = (explanation.result.get("series") or {}).get("as_of")
    if as_of:
        end = min(end, _at(as_of))
    # Two stretches of days are split whole, the day still filling included, as
    # the headline reads them (``_topic_change``): one period, one total.
    before, after = _compared_sides(explanation) or split_windows(
        change, onset, start, end, bucket
    )
    found = _events_back(explanation.result.get("events") or [])
    compared = explanation.result.get("comparisons") or {}
    skip: set[str] = set()
    for event in found:
        if event["id"] in compared:
            skip |= topic_compare.OWN_KEYS.get(event["kind"], frozenset())
    topic = _topic_metric(explanation, metric)
    try:
        if topic_series.is_all_topics(metric):
            # Every topic's number moves with who is asking as well as with
            # how the agent answers: split by the lens's topics, as Explore's
            # "What moved" does.
            from tracer.services.why import topic_mix

            mixed: dict = topic_mix.split(explanation.project, topic, before, after)
            return mixed
        split = topic_compare.auto_split(
            explanation.project, topic, before, after, frozenset(skip)
        )
        if metric["id"] == topic_compare.COST:
            # Cost per session also splits into tokens per session and price
            # per token, as the whole project's cost does.
            factors = topic_compare.cost_factors(
                explanation.project, topic, before, after
            )
            if factors is not None:
                split["factors"] = factors
        return split
    except ValueError:
        # A filtered topic whose sessions could not all be resolved.
        return {**empty, "reason": UNAVAILABLE}
    except Exception as exc:
        if not _unavailable(exc):
            raise
        return {**empty, "reason": UNAVAILABLE}


# A topic step of a users verdict links to that topic's own explanation of
# the same measure from this long before at most.
LINKED_SINCE = timedelta(days=30)


def _link_topic_steps(explanation: WhyExplanation, waterfall: list[dict]) -> None:
    """Gives each topic step of a split by kind of request the newest saved
    explanation of that topic's same measure (``explanation_id``), so the
    rest of the change opens its own explanation. One read for every step."""
    wanted = {
        str(step["topic_id"])
        for step in waterfall
        if step.get("kind") == "step" and step.get("topic_id")
    }
    if not wanted:
        return
    measure = str((explanation.request.get("metric") or {}).get("id") or "")
    since = (explanation.created_at or timezone.now()) - LINKED_SINCE
    rows = (
        WhyExplanation.no_workspace_objects.filter(
            project_id=explanation.project_id,
            status=COMPLETED,
            created_at__gte=since,
            request__metric__id=measure,
            request__metric__topic_id__in=sorted(wanted),
        )
        .exclude(pk=explanation.pk)
        .order_by("-created_at")
        .values_list("id", "request__metric__topic_id")[: 4 * len(wanted)]
    )
    linked: dict[str, str] = {}
    for found, topic_id in rows:
        linked.setdefault(str(topic_id), str(found))
    for step in waterfall:
        if step.get("kind") == "step" and step.get("topic_id"):
            step["explanation_id"] = linked.get(str(step["topic_id"]))


def _scored_shares(found, points, sides, bucket, eval_config_id) -> dict[str, dict]:
    """``{event id: {"shares": {before, after}}}`` for each change to the eval
    the number is: how much of the readings of each compared stretch of days
    (``sides``) are of sessions from it on, which it scored. A day that one of
    those times cuts counts on each side by the part of it there."""
    step = explain.STEP[bucket]

    def read(since, until) -> float:
        rows = 0.0
        for point in points:
            at = _at(point["t"])
            inside = min(until, at + step) - max(since, at)
            if inside > timedelta(0):
                rows += int(point.get("n") or 0) * (inside / step)
        return rows

    whole = [read(*side) for side in sides]
    if not all(whole):
        return {}
    scored: dict[str, dict] = {}
    for event in found:
        config_id = str((event.get("diff") or {}).get("config_id"))
        if event["kind"] != explain.EVAL or config_id != eval_config_id:
            continue
        at = lanes.utc(event["at"])
        before, after = (
            read(max(since, at), until) / rows
            for (since, until), rows in zip(sides, whole, strict=True)
        )
        scored[event["id"]] = {"shares": {"before": before, "after": after}}
    return scored


def _explained(explanation: WhyExplanation, result: dict) -> dict:
    """``explain.explain`` over what ``result`` kept: its change, lanes,
    events and comparisons, read as the question asked."""
    _, _, bucket = _window(explanation)
    kept = result.get("series") or {}
    points = kept.get("points") or []
    metric = explanation.request.get("metric") or {}
    is_eval = metric.get("type") == series.EVAL_METRIC
    is_topic = metric.get("type") == topic_series.TYPE
    scoped = bool(scope_filters(explanation.request)) or is_topic
    # A topic's measure is compared over its own sessions (``_topic_comparisons``)
    # unless the compare stage kept why it was not.
    topic_compared = is_topic and "compare_reason" in result
    topic_compared = topic_compared and result.get("compare_reason") is None
    # A snapshot built without the compare stage says it compared by holding
    # its comparisons.
    if is_topic and "compare_reason" not in result:
        topic_compared = bool(result.get("comparisons"))
    # The eval the number is, for the eval lane: the whole project's eval,
    # or a topic's sessions read by one of the project's evals.
    eval_config_id = str(metric["id"]) if is_eval else ""
    if is_topic and str(metric.get("id") or "").startswith(EVAL_MEASURE):
        eval_config_id = str(metric["id"]).removeprefix(EVAL_MEASURE)
    # A number over every topic, split by kind of request (``topic_mix``).
    mix = None
    if is_topic and topic_series.is_all_topics(metric):
        mix = (result.get("decompose") or {}).get("mix")
    change = _change_back(result.get("change") or {})
    # Two stretches of days, unless the snapshot is from before their levels
    # were read over every session.
    stretch = _compared_stretch(explanation)
    if not all("n" in segment for segment in change["segments"]):
        stretch = None
    unit = str(kept.get("unit") or "")
    # The last point set against the normal range is one the range could be
    # read from: a rate's last day of two sessions is no reading of it.
    last = (change_points.settled(points, _fewest(unit)) or points or [None])[-1]
    events_read = _read_events(explanation, result.get("events") or [])
    comparisons = dict(result.get("comparisons") or {})
    for key, ran in (result.get("not_compared") or {}).items():
        comparisons.setdefault(key, {"left_out": True, "shares": ran})
    if stretch is not None and eval_config_id:
        sides = _compared_sides(explanation)
        comparisons.update(
            _scored_shares(events_read, points, sides, bucket, eval_config_id)
        )
    found: dict = explain.explain(
        change,
        result.get("lanes") or [],
        events_read,
        comparisons,
        bucket=bucket,
        metric=metric_phrase(metric, explanation.request.get("label") or "", bucket),
        latest=last["value"] if last else None,
        latest_at=_at(last["t"]) if last else None,
        eval_config_id=eval_config_id,
        # Any other scoped question reads no same-days comparison.
        compared=not scoped or topic_compared,
        # The groups' levels read in the series' unit ("56%"), as the page
        # writes them.
        unit=unit,
        mix=mix,
        stretch=stretch,
        units=str(metric.get("unit") or "sessions"),
    )
    return found


def _group_verdict(explanation: WhyExplanation, result: dict) -> dict:
    """``groups.decide`` over what ``result`` kept: the gap, its split by
    what the groups ran, and the lanes with their changes."""
    metric = explanation.request.get("metric") or {}
    _, _, bucket = _window(explanation)
    kept = result.get("series") or {}
    topic = metric.get("type") == topic_series.TYPE
    found: dict = groups.decide(
        _change_back(result.get("change") or {}),
        result.get("decompose"),
        result.get("lanes") or [],
        _read_events(explanation, result.get("events") or []),
        metric=metric_phrase(metric, explanation.request.get("label") or "", bucket),
        unit=str(kept.get("unit") or ""),
        units="sessions" if topic else "spans",
    )
    return found


def decide(explanation_id: str) -> None:
    """The family, verdict, confidence, lane states, waterfall and checks."""
    explanation = _begin(explanation_id, EXPLAIN)
    result = explanation.result
    _, _, bucket = _window(explanation)
    kept = result.get("series") or {}
    points = kept.get("points") or []
    scoped = bool(scope_filters(explanation.request))
    scoped = scoped or explanation.request["metric"].get("type") == topic_series.TYPE
    if groups.is_groups(explanation.request):
        _keep(explanation, EXPLAIN, **_group_verdict(explanation, result))
        return
    found = _explained(explanation, result)
    if (found.get("verdict") or {}).get("kind") == explain.MIX:
        _link_topic_steps(explanation, found.get("waterfall") or [])
    if (found.get("verdict") or {}).get("kind") == explain.OVERLAP:
        # Changes that landed together on cost: each factor of the split is
        # named by the one change among them that can move it.
        named = _decompose().attribute_factors(
            result.get("decompose"), found.get("waterfall") or []
        )
        if named is not None:
            found["decompose"] = named
    compare = explanation.request.get("compare")
    if compare:
        change = result.get("change") or {}
        short = _short_sides(change)
        if short:
            found.update(_too_few(found, compare, short, bucket))
        source = _baseline_source(compare, change, bucket)
        found["sources"] = [*found["sources"], source]
    metric = explanation.request["metric"]
    zero_when_empty = metric.get("id") in series.ZERO_WHEN_EMPTY
    if scoped and not points and not zero_when_empty:
        found.update(_no_matching(found))
        if metric.get("type") == topic_series.TYPE:
            headline, message = _no_topic_readings(explanation, kept, bucket)
            found["verdict"].update(headline=headline, sentence=message)
            if found["checks"]:
                found["checks"][0]["text"] = message
    elif not points and not zero_when_empty:
        # Nothing was measured: a number with no value is not normal ups
        # and downs.
        found.update(_no_data(found))
    elif metric.get("type") == series.ASK_ANSWER:
        answered = sum(int(point.get("n") or 0) for point in points)
        if answered < ASK_MIN_ROWS:
            found.update(_too_few_answers(found, answered))
        else:
            thin = _thin_side(points, result.get("change") or {})
            if thin is not None:
                found.update(_too_few_answers(found, *thin))
    _keep(explanation, EXPLAIN, **found)


def _thin_side(points: list[dict], change: dict) -> tuple[int, str] | None:
    """``(rows, side)`` when the change found in an Ask answer's share has
    fewer than SHARE_MIN_SIDE answered rows before it or after it, else
    None: a 5-row start of the window reads 0% and makes a "rise" out of
    an answer that never moved."""
    onset = (change.get("onset") or {}).get("t")
    if not onset:
        return None
    at = _at(onset) if isinstance(onset, str) else lanes.utc(onset)
    before = after = 0
    for point in points:
        t = point.get("t")
        if not t:
            continue
        when = _at(t) if isinstance(t, str) else lanes.utc(t)
        if when < at:
            before += int(point.get("n") or 0)
        else:
            after += int(point.get("n") or 0)
    if before < change_points.SHARE_MIN_SIDE:
        return before, "before"
    if after < change_points.SHARE_MIN_SIDE:
        return after, "after"
    return None


NO_DATA_HEADLINE = "No data in this window"
TOO_FEW_HEADLINE = "Too few readings yet"
# The answered rows an Ask answer's share needs in the window before a
# change in it, or its normal range, can be read: as many as a step needs on
# each side of it.
ASK_MIN_ROWS = 2 * change_points.SHARE_MIN_SIDE


def _too_few_answers(found: dict, answered: int, side: str | None = None) -> dict:
    """With too few answered rows in the window, or on one ``side`` of the
    change it found, an Ask answer's share has no change or normal range to
    read (a handful of rows reads 0% or 100% an hour): the answer says so,
    not that it stayed inside its range or moved."""
    rows = "row" if answered == 1 else "rows"
    if side:
        sentence = (
            f"Only {answered:,} answered {rows} fall {side} the change this "
            "window shows, too few to read a change in this answer's share. "
            "Ask over more of the days the question's run read."
        )
    else:
        sentence = (
            f"Only {answered:,} answered {rows} fall in this window, too few to "
            "read a change in this answer's share. Ask over the days the "
            "question's run read."
        )
    checks = [dict(check) for check in found.get("checks") or []]
    if checks:
        checks[0].update(state=explain.NOT_APPLICABLE, text=sentence)
    return {
        "family": None,
        "odds": None,
        "confidence": None,
        "confidence_capped_by": [],
        "verdict": {
            **(found.get("verdict") or {}),
            "headline": TOO_FEW_HEADLINE,
            "sentence": sentence,
        },
        "checks": checks,
    }


def _no_data(found: dict) -> dict:
    """With no point read in the whole window, there is no number to explain:
    the answer says so, not that the number stayed within its normal ups and
    downs."""
    sentence = (
        "Nothing was measured for this number in this window, so there is "
        "nothing to explain."
    )
    checks = [dict(check) for check in found.get("checks") or []]
    if checks:
        checks[0].update(state=explain.NOT_APPLICABLE, text=sentence)
    return {
        "family": None,
        "odds": None,
        "confidence": None,
        "confidence_capped_by": [],
        "verdict": {
            **(found.get("verdict") or {}),
            "headline": NO_DATA_HEADLINE,
            "sentence": sentence,
        },
        "checks": checks,
    }


def _no_topic_readings(explanation: WhyExplanation, kept: dict, bucket: str):
    """``(headline, sentence)`` for a topic with no closed reading in the
    window. Sessions in the bucket still filling are not read yet, so a
    topic whose only sessions inside its filters are from today says that,
    not that it has none."""
    unit = str((explanation.request.get("metric") or {}).get("unit") or "sessions")
    pending = int(kept.get("pending_n") or 0)
    if pending:
        noun = unit if pending != 1 else unit.rstrip("s")
        return (
            "Too few readings yet",
            f"The only {pending:,} {noun} of this topic in this window are from "
            f"a {bucket} that has not closed yet, so there is nothing to compare. "
            "Ask again once it has closed.",
        )
    if (explanation.request.get("scope") or {}).get("topic_filters"):
        return (
            "No topic readings",
            f"No {unit} of this topic match these filters in the selected window.",
        )
    return "No topic readings", "This topic has no readings in the selected window."


def _no_matching(found: dict) -> dict:
    """With no span inside the filters measured in the window, a rate or a
    latency has no value to read: the answer says so, not that the metric
    held steady."""
    sentence = "No spans inside these filters were measured in this window."
    checks = [dict(check) for check in found.get("checks") or []]
    if checks:
        checks[0].update(state=explain.NOT_APPLICABLE, text=sentence)
    return {
        "family": None,
        "odds": None,
        "confidence": None,
        "confidence_capped_by": [],
        "verdict": {
            **found["verdict"],
            "headline": "No matching spans in this window",
            "sentence": sentence,
        },
        "checks": checks,
    }


def _too_few(found: dict, compare: dict, short: list[str], bucket: str) -> dict:
    """With too few closed points on a side of a release, no change can be
    read across it: the answer says so, not that the metric held steady."""
    name = compare.get("name") or "the release"
    where = "either side of" if len(short) > 1 else short[0]
    sentence = (
        f"There are fewer than {change_points.MIN_SEGMENT} closed {bucket}s "
        f"of data {where} {name}, so the two sides cannot be compared yet."
    )
    checks = [dict(check) for check in found.get("checks") or []]
    if checks:
        checks[0].update(state=explain.NOT_APPLICABLE, text=sentence)
    return {
        "family": None,
        "odds": None,
        "verdict": {
            **found["verdict"],
            "headline": "Too few points to compare yet",
            "sentence": sentence,
        },
        "checks": checks,
    }


def _lead(result: dict) -> str | None:
    """The cause, or else the largest measured part."""
    if result.get("cause_event_id"):
        return str(result["cause_event_id"])
    steps = [step for step in result.get("waterfall") or [] if step["kind"] == "step"]
    return str(steps[0]["event_id"]) if steps else None


def _trace_gone(trace: str, gone: set[str]) -> bool:
    """Whether ``trace``, in any spelling, is among the deleted ``gone``."""
    try:
        parsed = UUID(trace)
    except ValueError:
        return trace in gone
    return bool({trace, str(parsed), parsed.hex} & gone)


def _pair_retired(project: Project, pair: dict, generation: int) -> bool:
    """Whether an example pair read while the project's source generation was
    ``generation`` may no longer be kept, as retirement would have removed
    it: either run's trace is marked deleted, or a trace or session of the
    project was deleted since the pair was read. The pair records its
    traces, not their sessions, so any deletion in that time may have
    reached it."""
    if project.analysis_source_generation != generation:
        return True
    traces = [
        str(side["trace_id"])
        for side in pair.values()
        if isinstance(side, dict) and side.get("trace_id")
    ]
    gone, _ = deleted_source_ids(project.id, traces)
    return any(_trace_gone(trace, gone) for trace in traces)


def _pair_expired(pair: dict, cutoff: datetime | None) -> bool:
    """Whether an example pair's runs arrived before the organization's
    retention ``cutoff``, or, under a finite policy (a ``cutoff``), at a time
    the pair does not record, as the retention sweep would retire it."""
    from tracer.services.why.pairs import ARRIVED

    if cutoff is None:
        return False
    stamp = source_time(pair.get(ARRIVED))
    return stamp is None or stamp < cutoff


def _keep_behaviour(explanation: WhyExplanation, part: dict, generation: int) -> None:
    """Keeps the behaviour part, its example pair only while the pair's runs
    are still kept (``_pair_retired``) and arrived inside the organization's
    trace retention, the cutoff the retention sweep reads (``_pair_expired``).
    A pair that is not is left out and the counts stay, as when a deleted run
    gives no example. A policy that cannot be read fails the stage. The
    cutoff is read before the project row is locked; the row is locked from
    the check to the write, as a source deletion locks it while it retires
    copies: a deletion lands wholly before the check, or after the write,
    where retirement finds the pair."""
    from tfc.ee_gates import trace_retention_cutoff

    summary = part.get("summary") or {}
    pair = summary.get("example_pair")
    cutoff = trace_retention_cutoff(explanation.organization_id) if pair else None
    with transaction.atomic(using="default"):
        project = (
            Project._base_manager.using("default")
            .select_for_update(no_key=True, of=("self",))
            .filter(id=explanation.project_id)
            .first()
        )
        if project is None or project.deleted:
            raise Stopped
        if pair and (
            _pair_expired(pair, cutoff) or _pair_retired(project, pair, generation)
        ):
            part = {**part, "summary": {**summary, "example_pair": None}}
        _keep(explanation, BEHAVIOUR, behaviour=part)


def summarise_behaviour(explanation_id: str) -> None:
    """How the agent behaves with the leading change against without it.
    The project's source generation is read before any run is, so a source
    deleted while the runs are read keeps their example pair out."""
    explanation = _begin(explanation_id, BEHAVIOUR)
    generation = source_generation(explanation.project_id)
    start, end, _ = _window(explanation)
    result = explanation.result
    lead = _lead(result)
    found = _events_back(result.get("events") or [])
    event = next((e for e in found if e["id"] == lead), None)
    onset = _onset(_change_back(result.get("change") or {}))
    summary: dict | None = None
    reason: str | None = None
    metric = explanation.request["metric"]
    # A topic's leading change is read across every topic's runs: the runs
    # keep which version or model they ran, not which topic they are in. The
    # part says so ("across"). Its matched pairs and their example are the
    # topic's own sessions (``_topic_pairs``). A report's sample has no runs
    # of its own.
    is_topic = metric["type"] == topic_series.TYPE
    usable = _topic_lead if is_topic else _comparable
    if scope_filters(explanation.request) or (is_topic and metric.get("run_id")):
        reason = SCOPE_NOT_SUPPORTED
    elif event is None or onset is None or not usable(event):
        reason = NO_LEAD
    elif event["kind"] in COMPARED_KINDS:
        module = _behaviour()
        value = str(event["ref"])
        if event["kind"] == "prompt":
            candidate = module.prompt_candidate(explanation.project, value)
        else:
            candidate = module.model_candidate(value)
        if candidate is None:
            reason = NOT_FOUND
        else:
            from tracer.services.why import pairs

            # An eval's pairs flip on its pass, as on the behaviour page.
            outcome = (
                pairs.outcome_for_metric(metric)
                if metric["type"] == series.EVAL_METRIC
                else None
            )
            since, until = _compare_window(event, lanes.utc(onset["t"]), start, end)
            try:
                summary = module.summarise(
                    explanation.project, since, until, candidate, outcome=outcome
                )
            except Exception as exc:
                if not _unavailable(exc):
                    raise
                reason = UNAVAILABLE
    across = is_topic and summary is not None
    in_topic = False
    if is_topic and event is not None and onset is not None and reason is None:
        matched = _topic_pairs(explanation, metric, event, onset, (start, end))
        # A release is not on the spans' version reads, so its part holds
        # the topic's pairs alone, named by the release.
        summary = {**(summary or _pairs_only(event)), **matched}
        in_topic = True
    part: dict = {"event_id": lead, "summary": summary, "reason": reason}
    if across:
        part["across"] = PROJECT_RUNS
    if in_topic:
        # The flips and the example are the topic's own sessions, and say so.
        part["pairs_across"] = TOPIC_SESSIONS
    _keep_behaviour(explanation, part, generation)


def _topic_lead(event: dict) -> bool:
    """A change a topic's sessions keep: a prompt version, a model or a named
    release."""
    return _named_version(event) or _named_release(event)


def _pairs_only(event: dict) -> dict:
    """A behaviour summary with no rows or path, for a change whose runs the
    spans' reads cannot split (a release): only its matched pairs."""
    return {
        "a": {"label": "Other releases"},
        "b": {"label": str(event.get("label") or "")},
        "rows": None,
        "path": None,
        "traces": None,
        "reason": None,
    }


def _topic_pairs(explanation, metric, event, onset, window) -> dict:
    """The leading change's matched pairs inside the topic, over the same
    window its same-days comparison read, up to the series' last closed
    bucket (``topic_pairs.compare``); an example only when the change made
    the measure worse."""
    from tracer.services.why import topic_pairs

    start, end = window
    as_of = (explanation.result.get("series") or {}).get("as_of")
    if as_of:
        end = min(end, _at(as_of))
    at = lanes.utc(onset["t"])
    since, until = _compare_window(event, at, start, end)
    peers: list[str] | None = []
    if event["kind"] == "prompt":
        peers = _compare().prompt_peers(explanation.project, str(event["ref"]))
    topic = _topic_metric(explanation, metric)
    hib = topic.get("higher_is_better")
    delta = float(onset.get("delta") or 0.0)
    worse = hib is not None and (delta < 0) == bool(hib)
    empty = {"flips": None, "example_pair": None}
    if peers is None or until <= since:
        return {**empty, "pairs_reason": topic_pairs.pairs.TOO_FEW_PAIRS}
    try:
        found: dict = topic_pairs.compare(
            explanation.project, topic, since, until, event, peers, worse_change=worse
        )
    except ValueError:
        # A filtered topic whose sessions could not all be resolved.
        return {**empty, "pairs_reason": topic_pairs.pairs.UNREADABLE}
    return found


def save(explanation_id: str, now: datetime | None = None) -> None:
    """Freezes the result as the snapshot, with whether the change still
    holds by the window's own points: a change the metric came back from
    inside the window has already recovered, from the first bucket back.
    With no change there is nothing to recover from. A save retried after it
    landed does nothing."""
    done = WhyExplanation.no_workspace_objects.filter(
        id=explanation_id, status=COMPLETED
    )
    if done.exists():
        return
    explanation = _begin(explanation_id, SAVE)
    now = now or timezone.now()
    _, _, bucket = _window(explanation)
    kept = (explanation.result.get("series") or {}).get("points") or []
    points = [{**point, "t": _at(point["t"])} for point in kept]
    if not groups.is_groups(explanation.request):
        truth, recovered_at = judge(
            explanation.result,
            bucket,
            points,
            now,
            min_rows=_back_rows(explanation),
            fewest=_back_fewest(explanation),
        )
        journey = change_journey.build(explanation, points, recovered_at)
    else:
        # A gap between two groups on the same days is not a change over
        # time: there is nothing to recover from, and no journey.
        truth, recovered_at, journey = UNKNOWN, None, None
    snapshot = explanation.result
    if journey:
        snapshot = {**snapshot, "change_journey": plain(journey)}
    completed = (
        _open()
        .filter(id=explanation.id, stage=SAVE)
        .update(
            status=COMPLETED,
            result=snapshot,
            stage=DONE,
            progress={"step": len(STAGES), "steps": len(STAGES)},
            snapshot_at=now,
            truth_status=truth,
            truth_checked_at=now,
            recovered_at=recovered_at,
            updated_at=now,
        )
    )
    if not completed:
        raise Stopped
    from tracer.services.why import lookup

    transaction.on_commit(lambda: lookup.saved_changed(explanation.project_id))


def fail(explanation_id: str, message: str, code: str = "") -> None:
    """Ends an open run as failed, with text written for people and, for a
    refusal only an administrator can fix, its code. The stage it stopped at
    and its progress are kept. A completed explanation is left as it is."""
    rows = _open().filter(id=explanation_id)
    fields: dict[str, Any] = {
        "status": FAILED,
        "error": message,
        "updated_at": timezone.now(),
    }
    if code:
        progress = rows.values_list("progress", flat=True).first()
        fields["progress"] = {**(progress or {}), "error_code": code}
    rows.update(**fields)


def _back_rows(explanation: WhyExplanation) -> int:
    """The answered rows the run of back buckets must hold together for an
    Ask answer to have recovered: an hour of one or two rows reads 0% or
    100%, so quiet hours alone are no evidence the share came back. Other
    metrics need none: a rate's buckets of a few rows count by
    ``_back_fewest``."""
    metric = explanation.request.get("metric") or {}
    if metric.get("type") == series.ASK_ANSWER:
        return change_points.SHARE_MIN_SIDE
    return 0


def _back_fewest(explanation: WhyExplanation) -> int:
    """The rows a bucket holds at least to say by itself that a rate is back
    (``_fewest``). An Ask answer goes by all of its rows (``_back_rows``)."""
    metric = explanation.request.get("metric") or {}
    if metric.get("type") == series.ASK_ANSWER:
        return 0
    kept = (explanation.result or {}).get("series") or {}
    return _fewest(str(kept.get("unit") or ""))


def _back_since(closed: list[dict], halfway: float, delta: float) -> int | None:
    """Where the metric came back: the index of the first reading back at the
    level it now holds, or None while that level is not back.

    The level is the mean since the series last shifted (``levels``), and the
    ones before it for as long as they are back too. A quiet hour of a noisy
    stretch is then no recovery, and a busy one does not undo it. With too few
    readings to find a shift in, it is back once the last RECOVERED_RUN are."""

    def is_back(value: float) -> bool:
        return (value - halfway) * delta < 0

    back = [is_back(float(point["value"])) for point in closed]
    first = len(back)
    if len(closed) < 2 * change_points.MIN_SEGMENT:
        while first > 0 and back[first - 1]:
            first -= 1
    else:
        for start, level in reversed(change_points.levels(closed)):
            if not is_back(level):
                break
            first = start
        while first < len(back) and not back[first]:
            first += 1
    return first if len(back) - first >= RECOVERED_RUN else None


def _back_by_rows(closed: list[dict], halfway: float, delta: float) -> int | None:
    """``_back_since`` over every reading, the ones of a few rows too, when
    those since then hold SHARE_MIN_SIDE rows together and their level over
    all of those rows is back: three days of one session each are three
    sessions, whatever they read. None otherwise."""
    first = _back_since(closed, halfway, delta)
    if first is None:
        return None
    since = closed[first:]
    rows = _rows_of(since)
    if rows < change_points.SHARE_MIN_SIDE:
        return None
    held = sum(float(point["value"]) * int(point["n"]) for point in since) / rows
    return first if (held - halfway) * delta < 0 else None


def _rows_of(points: list[dict]) -> int:
    return sum(int(point.get("n") or 0) for point in points)


def judge(
    result: dict,
    bucket: str,
    points: list[dict],
    now: datetime,
    known: datetime | None = None,
    cut: bool = False,
    min_rows: int = 0,
    fewest: int = 0,
) -> tuple[str, datetime | None]:
    """``(truth status, recovered at)`` from points of the metric.

    With no change in the snapshot there is nothing to recover from
    (``unknown``). Only points from the onset on count, and the bucket still
    open at ``now`` is left out. A value is back when it sits on the before
    side of halfway between the levels before and after the onset; the
    metric has recovered once the level it now holds is back
    (``_back_since``), and the buckets since hold at least ``min_rows`` rows
    (each point's ``n``) together, from the first bucket back. For a rate,
    only buckets of ``fewest`` rows or more say so by themselves; the others
    do by the rows they hold together (``_back_by_rows``).
    ``known`` is a recovery already on record: when every point read is
    back, the run may have begun before them, so the earlier time stands.
    ``cut`` says the points start after the onset: when every one is back
    and no recovery is on record, the run began at a time not read, so none
    is claimed.
    """
    change = _change_back(result.get("change") or {})
    onset = _onset(change)
    if onset is None or not change["segments"]:
        return UNKNOWN, None
    delta = float(onset["delta"])
    halfway = float(change["segments"][0]["mean"]) + delta / 2
    every = _readings(_closed(points, onset["t"], now, bucket))
    closed = change_points.settled(every, fewest)
    first = _back_since(closed, halfway, delta)
    if first is None and len(closed) < len(every):
        closed, first = every, _back_by_rows(every, halfway, delta)
    if first is None:
        return STILL_TRUE, None
    if _rows_of(closed[first:]) < min_rows:
        return STILL_TRUE, None
    if first == 0 and known is not None:
        return RECOVERED, min(lanes.utc(known), lanes.utc(closed[0]["t"]))
    if first == 0 and cut:
        return RECOVERED, None
    return RECOVERED, lanes.utc(closed[first]["t"])


def judge_again(explanation: WhyExplanation, now: datetime) -> bool:
    """Judges a saved change between two stretches of a topic's days as the
    Topics list and the topic's page judge it (``topic_series.judged``), once:
    an explanation saved before runs did so judged it by itself. Its levels,
    split and comparisons stay as saved. Where the list calls the change none,
    the answer is decided again from them, as a run decides it now. Returns
    whether that is so. Written through the base manager, as ``relane`` writes
    a lane read again."""
    result = dict(explanation.result or {})
    change = result.get("change") or {}
    kept = _change_back(change)
    segments = kept["segments"]
    if AMONG in change or _onset(kept) is None or _compared_sides(explanation) is None:
        return False
    if len(segments) != 2 or not all("n" in segment for segment in segments):
        return False
    before, after = (
        {
            "start": segment["start"],
            # A segment ends a second before the next one starts.
            "end": segment["end"] + timedelta(seconds=1),
            "value": segment["mean"],
            "n": segment["n"],
        }
        for segment in segments
    )
    topic = _topic_metric(explanation, explanation.request["metric"])
    try:
        found = topic_series.judged(explanation.project, topic, before, after)
    except ValueError:
        # A filtered topic whose sessions could not all be resolved.
        return False
    fresh = {**result, "change": {**change, AMONG: found["among"]}}
    fields: dict[str, Any] = {}
    if not found["moved"]:
        fresh["change"].update(
            onset=None, is_noise=True, normal_band=change_points.NO_BAND, p=found["p"]
        )
        fresh.pop("change_journey", None)
        fresh.update(_explained(explanation, fresh))
        fields = {
            "truth_status": UNKNOWN,
            "truth_checked_at": now,
            "recovered_at": None,
            "recovery_evidence": None,
            "updated_at": now,
        }
    fresh = plain(fresh)
    WhyExplanation._base_manager.filter(pk=explanation.pk, status=COMPLETED).update(
        result=fresh, **fields
    )
    explanation.result = fresh
    for name, value in fields.items():
        setattr(explanation, name, value)
    if not found["moved"]:
        from tracer.services.why import lookup

        transaction.on_commit(lambda: lookup.saved_changed(explanation.project_id))
    return not found["moved"]


def _seen_since(explanation: WhyExplanation, readings, bucket: str) -> bool:
    """Whether ``readings`` hold RECOVERED_RUN buckets that closed after the
    snapshot, one of them since the last check: the ones the explanation was
    made from can't show that its change held afterwards."""
    ends = [lanes.utc(point["t"]) + explain.STEP[bucket] for point in readings]
    saved, checked = explanation.snapshot_at, explanation.truth_checked_at
    newer = [end for end in ends if saved is not None and end > saved]
    if len(newer) < RECOVERED_RUN:
        return False
    return checked is None or max(newer) > checked


def recheck(explanation: WhyExplanation, now: datetime | None = None) -> str:
    """Recomputes whether a completed explanation's change still holds, from
    the series since its onset (at most TRUTH_WINDOW of it), and writes the
    truth fields; the snapshot itself never changes. A recovery already on
    record keeps its time while the metric stays back. A first recovery
    whose run began before a read cut to TRUTH_WINDOW has no time: the
    buckets before the read were never seen.

    A read with fewer than RECOVERED_RUN closed points (a quiet project or
    eval has no point for an empty bucket) is no evidence either way, nor is
    a rate's with so few of enough rows and too few rows in all, and
    an eval that is no longer the project's own is not read: in both cases
    the truth, its check time and any recovery on record stay as they were,
    and the status on record is returned. So is a change that still holds only
    by the readings it was saved from (``_seen_since``): its check time says
    when newer ones last showed it. Raises ``events.NotConnected`` when there
    is no cluster to read."""
    now = now or timezone.now()
    if explanation.status != COMPLETED or explanation.snapshot_at is None:
        return str(explanation.truth_status)
    metric = explanation.request.get("metric") or {}
    if metric.get("type") == topic_series.TYPE and metric.get("run_id"):
        # A saved report is a fixed sample. A fresh read would not add evidence.
        return str(explanation.truth_status)
    if groups.is_groups(explanation.request):
        # A gap between two groups has no onset to recover from.
        return str(explanation.truth_status)
    if judge_again(explanation, now):
        # No longer called a change: there is nothing to recover from.
        return UNKNOWN
    _, _, bucket = _window(explanation)
    onset = _onset(_change_back(explanation.result.get("change") or {}))
    points: list[dict] = []
    cut = False
    if onset is not None:
        if not _metric_readable(explanation):
            return str(explanation.truth_status)
        onset_at = lanes.utc(onset["t"])
        since = max(onset_at, now - TRUTH_WINDOW)
        cut = since > onset_at
        if since < now:
            metric = explanation.request["metric"]
            read = _series(explanation, metric, since, now, bucket, now)
            points = read["points"]
        readings = _readings(_closed(points, onset_at, now, bucket))
        if len(readings) < RECOVERED_RUN:
            return str(explanation.truth_status)
        enough = change_points.settled(readings, _back_fewest(explanation))
        few = _rows_of(readings) < change_points.SHARE_MIN_SIDE
        if len(enough) < min(RECOVERED_RUN, len(readings)) and few:
            return str(explanation.truth_status)
    known = explanation.recovered_at if explanation.truth_status == RECOVERED else None
    status, recovered_at = judge(
        explanation.result,
        bucket,
        points,
        now,
        known,
        cut=cut,
        min_rows=_back_rows(explanation),
        fewest=_back_fewest(explanation),
    )
    nothing_new = (
        onset is not None
        and status == explanation.truth_status == STILL_TRUE
        and not _seen_since(explanation, readings, bucket)
    )
    evidence = None
    if status == RECOVERED and recovered_at and onset is not None:
        # A return already in the original report has its own frozen evidence.
        initial = (explanation.result.get("change_journey") or {}).get(
            "transitions", []
        )
        already = len(initial) > 1 and _at(initial[-1]["at"]) == recovered_at
        if not already:
            if known == recovered_at and explanation.recovery_evidence:
                evidence = explanation.recovery_evidence
            else:
                evidence = plain(
                    change_journey.build(
                        explanation,
                        _closed(points, onset_at, now, bucket),
                        recovered_at,
                        follow_up=True,
                    )
                )
    # A slower worker must not overwrite a newer status or its evidence.
    updated = not nothing_new and WhyExplanation.no_workspace_objects.filter(
        Q(truth_checked_at__isnull=True) | Q(truth_checked_at__lte=now),
        id=explanation.id,
        status=COMPLETED,
    ).update(
        recovery_evidence=evidence,
        truth_status=status,
        truth_checked_at=now,
        recovered_at=recovered_at,
        updated_at=now,
    )
    if not updated:
        explanation.refresh_from_db(
            fields=[
                "truth_status",
                "truth_checked_at",
                "recovered_at",
                "recovery_evidence",
            ]
        )
        return str(explanation.truth_status)
    explanation.recovery_evidence = evidence
    explanation.truth_status = status
    explanation.truth_checked_at = now
    explanation.recovered_at = recovered_at
    return status


def _turn_order() -> list[OrderBy]:
    """Never tried first, then tried longest ago, then the oldest check."""
    return [
        F("truth_tried_at").asc(nulls_first=True),
        F("truth_checked_at").asc(),
        F("id").asc(),
    ]


def due_rechecks(now: datetime | None = None) -> list[WhyExplanation]:
    """The saved explanations due a truth check, in the order a sweep takes
    them, at most MAX_TAKEN: those whose change is on record, whose truth
    was last checked RECHECK_EVERY ago or more and which no sweep took in
    that time, up to RECHECK_FOR after their snapshot.

    Organizations take turns: every organization's first row in turn order
    comes before any organization's second, so one with many rows due does
    not push another's back. Nothing is marked here: the sweep marks each
    row with ``mark_tried`` as it reaches it, so a row it skips gives up its
    turn and one it never reaches keeps it."""
    now = now or timezone.now()
    since = now - RECHECK_EVERY
    due = (
        WhyExplanation.no_workspace_objects.filter(
            Q(truth_tried_at__isnull=True) | Q(truth_tried_at__lte=since),
            status=COMPLETED,
            project__deleted=False,
            truth_status__in=(STILL_TRUE, RECOVERED),
            snapshot_at__gte=now - RECHECK_FOR,
            truth_checked_at__lte=since,
        )
        .exclude(
            request__metric__has_key="run_id", request__metric__type=topic_series.TYPE
        )
        .annotate(
            turn=Window(
                RowNumber(),
                partition_by=[F("organization_id")],
                order_by=_turn_order(),
            )
        )
        .select_related("project")
        .order_by("turn", *_turn_order())
    )
    return list(due[:MAX_TAKEN])


def mark_tried(explanation: WhyExplanation, now: datetime) -> None:
    """Records that a sweep reached the row, whether or not it then
    rechecks it, so a row the sweep cannot recheck (a refused licence, a
    read that keeps failing) waits RECHECK_EVERY before its next turn."""
    rows = WhyExplanation.no_workspace_objects.filter(id=explanation.id)
    rows.update(truth_tried_at=now)
    explanation.truth_tried_at = now


def _workflow_gone(explanation: WhyExplanation) -> bool:
    from tfc.temporal.eval_tasks.client import WF_ABSENT, WF_CLOSED
    from tfc.temporal.why import client

    workflow_id = explanation.workflow_id or client.workflow_id_for(explanation.id)
    try:
        state = client.describe_why_explanation_sync(workflow_id)
    except Exception:
        # An unreachable Temporal is not an answer: the run is left open.
        logger.exception("why_describe_failed", explanation_id=str(explanation.id))
        return False
    return state in (WF_ABSENT, WF_CLOSED)


def settle_lost_runs(now: datetime | None = None) -> int:
    """Fails, once, the open runs whose workflow is gone or closed, so the
    page stops waiting and the same question can be asked again. Runs that
    changed lately are not looked up, and the update takes only a run still
    open and still quiet; the stage it stopped at is kept. Returns how many
    it failed."""
    now = now or timezone.now()
    quiet_since = now - LOST_AFTER
    quiet = _open().filter(updated_at__lte=quiet_since).order_by("updated_at")
    settled = 0
    for explanation in quiet.iterator(chunk_size=100):
        if not _workflow_gone(explanation):
            continue
        rows = _open().filter(id=explanation.id, updated_at__lte=quiet_since)
        if rows.update(status=FAILED, error=LOST_ERROR, updated_at=now):
            settled += 1
            logger.info(
                "why_explanation_lost",
                explanation_id=str(explanation.id),
                stage=explanation.stage,
            )
    return settled


# ── Lanes read again ─────────────────────────────────────────────────────────
# Where a change someone recorded was read: a release marker, or a change
# marked by hand.
RECORDED_ORIGINS = frozenset({agent_lane.FROM_MARKERS, events.MARKED})
# When a saved explanation's lanes were last read again.
LANES_READ_AT = "lanes_read_at"
# The saved explanations a recorded change re-checks, the newest first.
MAX_RELANED = 20
# What a lane read again may change on a saved explanation; with a new
# verdict kind or cause, its words, checks and waterfall too.
LANE_PARTS = ("confidence", "confidence_capped_by")
VERDICT_PARTS = ("family", "verdict", "cause_event_id", "odds", "checks", "waterfall")


def _by_time(found: list[dict]) -> list[dict]:
    return sorted(found, key=lambda event: lanes.utc(event["at"]))


def _gained_lanes(rows, saved, live) -> tuple[list[dict], list[dict], list[dict]]:
    """``(rows, events, added)``: each lane the snapshot read as not connected
    or unavailable that the live read connects takes the read's row and its
    changes; every other lane keeps the snapshot's."""
    fresh = {row["source"]: row for row in _lane_rows(live)}
    gained, kept = set(), []
    for row in rows:
        now = fresh.get(row.get("source"))
        if row.get("state") != lanes.CONNECTED and now:
            if now["state"] == lanes.CONNECTED:
                gained.add(row["source"])
                row = now
        kept.append(row)
    seen = {event["id"] for event in saved}
    added = [
        event
        for event in live["events"]
        if event["kind"] in gained and event["id"] not in seen
    ]
    return kept, _by_time([*saved, *added]), added


def _recorded_lanes(rows, saved, live) -> tuple[list[dict], list[dict], list[dict]]:
    """``(rows, events, [])``: the snapshot's recorded changes (release
    markers, changes marked by hand) brought up to the live read's: each one
    still recorded kept as the snapshot holds it (a release keeps the
    rollout the spans showed), each one added since joining, each one
    removed since leaving; and each lane only they connected following them.
    Recorded changes have no rollout to compare."""
    recorded = [e for e in live["events"] if e.get("origin") in RECORDED_ORIGINS]
    live_ids = {event["id"] for event in recorded}
    held = {event["id"] for event in saved}
    kept_events = [
        event
        for event in saved
        if event.get("origin") not in RECORDED_ORIGINS or event["id"] in live_ids
    ]
    fresh_events = [event for event in recorded if event["id"] not in held]
    fresh = {row["source"]: row for row in live["sources"]}
    kept = []
    for row in rows:
        now = fresh.get(row.get("source")) or {}
        is_recorded = row.get("origin") in RECORDED_ORIGINS
        by_records = row.get("state") == lanes.CONNECTED and is_recorded
        if by_records or row.get("state") == lanes.NOT_CONNECTED:
            joined = now.get("origin") in RECORDED_ORIGINS
            if now.get("state") == lanes.CONNECTED and joined:
                row = {**row, "state": lanes.CONNECTED, "origin": now["origin"]}
            elif by_records:
                row = {**row, "state": lanes.NOT_CONNECTED, "origin": ""}
        kept.append(row)
    return kept, _by_time([*kept_events, *fresh_events]), []


def _compare_added(explanation, change: dict, added: list[dict]) -> dict:
    """The same-days comparison of each change a lane read again added that
    fits by timing and can be split, as the compare stage reads one."""
    onset = _onset(change)
    metric = explanation.request.get("metric") or {}
    if onset is None or not added:
        return {}
    added = landed_at_release(explanation.request or {}, added)
    start, end, bucket = _window(explanation)
    at = lanes.utc(onset["t"])
    if metric.get("type") == topic_series.TYPE:
        from tracer.services.why import topic_compare

        topic = _topic_metric(explanation, metric)
        if metric.get("run_id") or not topic_compare.supported(topic):
            return {}
        picked, _, shares = _topic_picks(explanation, topic, added, at, bucket)
        window = (start, end)
        found, _ = _topic_reads(explanation, topic, picked, at, window, shares, added)
        return cast(dict, found)
    if scope_filters(explanation.request) or metric.get("type") == series.ASK_ANSWER:
        return {}
    module = _compare()
    if not _per_item(metric, module.why_compare.SYSTEM_METRICS):
        return {}
    picked = candidates(added, at, bucket)
    window = (start, end)
    found, _ = _project_reads(explanation, metric, module, picked, at, window, added)
    return cast(dict, found)


def relane(explanation_id: str, *, spans: bool = True, now=None) -> bool:
    """Reads a saved explanation's lanes again and decides again what they
    change, keeping what it said otherwise. Returns whether it changed.

    With ``spans`` (for a snapshot built before its spans were written),
    every lane is read again over the explanation's events window, with
    Postgres's recorded changes before it (``events.recorded``): a lane the
    snapshot read as not connected or unavailable that answers now takes the
    read's state and changes, and each of those changes that fits by timing
    and can be split is compared on the same days. Without ``spans`` (after
    someone records or removes a change), only the recorded changes are read
    again, over the whole window, and replace the snapshot's own; a lane
    only they connected follows them.

    The verdict is decided again from the same change and comparisons, with
    these lanes. When it names the same kind and cause, its words, checks
    and waterfall stay as saved and only the lane rows, the confidence and
    what caps it change; otherwise they are replaced. A verdict the question
    itself set (around a release, or an Ask answer's share) keeps its words
    and confidence, and only its lane rows change. With more recorded
    changes than one read carries, nothing changes. ``lanes_read_at``
    records when. Only a completed explanation is read again, written
    through the base manager as the seed's own reads do (a completed
    snapshot is otherwise final); an open run reads its lanes itself."""
    found = (
        WhyExplanation._base_manager.filter(pk=explanation_id, status=COMPLETED)
        .select_related("project")
        .first()
    )
    if found is None or found.project.deleted:
        return False
    if groups.is_groups(found.request):
        # A group comparison times no change, so a lane read again cannot
        # change what it says.
        return False
    result = dict(found.result or {})
    metric = found.request.get("metric") or {}
    points = (result.get("series") or {}).get("points") or []
    # A window with nothing measured ("No data in this window") still reads
    # the changes recorded in it again, so its lane rows show them; there is
    # no verdict to decide again, and no spans to read changes off.
    empty = not points and metric.get("id") not in series.ZERO_WHEN_EMPTY
    if empty and spans:
        return False
    change = _change_back(result.get("change") or {})
    start, end, _ = _window(found)
    kept = result.get("events_window") or {}
    anchor = _anchor(change) or end
    since = _at(kept["start"]) if kept.get("start") else None
    since = since or max(start, anchor - explain.FIT_BEFORE)
    until = _at(kept["end"]) if kept.get("end") else None
    until = until or min(end, since + EVENTS_SPAN)
    saved = _events_back(result.get("events") or [])
    rows = list(result.get("lanes") or [])
    if spans:
        live = _changes(found.project, since, until)
        if since > start:
            live = _with_recorded(live, events.recorded(found.project, start, since))
        rows, merged, added = _gained_lanes(rows, saved, live)
    else:
        live = events.recorded(found.project, start, end)
        # More recorded changes than one answer carries: nothing to go on.
        if any(row["state"] == lanes.UNAVAILABLE for row in live["sources"]):
            return False
        rows, merged, added = _recorded_lanes(rows, saved, live)
        merged = events.fold_releases(merged, events._marker_metadata(found.project))
    comparisons = {**(result.get("comparisons") or {})}
    comparisons.update(_compare_added(found, change, added))
    fresh = {
        **result,
        "lanes": plain(rows),
        "events": plain(merged),
        "comparisons": plain(comparisons),
    }
    answer = _explained(found, fresh)
    told = result.get("verdict") or {}
    said = (told.get("kind"), result.get("cause_event_id"))
    same = (answer["verdict"]["kind"], answer["cause_event_id"]) == said
    # A verdict the question itself set (around a release, or an Ask
    # answer's share) keeps its words and confidence: only its lanes change.
    asked = found.request.get("compare") or metric.get("type") == series.ASK_ANSWER
    parts: tuple[str, ...] = ()
    if not asked and not empty:
        parts = LANE_PARTS if same else LANE_PARTS + VERDICT_PARTS
    for part in parts:
        fresh[part] = answer[part]
    # The rows the saved strip added past the eight lanes (a baseline) stay.
    extra = [
        row
        for row in result.get("sources") or []
        if row.get("source") not in lanes.LANES
    ]
    fresh["sources"] = [*answer["sources"], *extra]
    fresh = plain(fresh)
    changed = {**fresh, LANES_READ_AT: None} != {**result, LANES_READ_AT: None}
    fresh[LANES_READ_AT] = plain(now or timezone.now())
    WhyExplanation._base_manager.filter(pk=found.pk, status=COMPLETED).update(
        result=fresh
    )
    if changed:
        from tracer.services.why import lookup

        transaction.on_commit(lambda: lookup.saved_changed(found.project_id))
    return changed


def recheck_recorded(project, at) -> int:
    """After a change is recorded or removed at ``at``, reads the recorded
    lanes of the project's saved explanations whose window holds ``at``
    again (``relane`` without spans), the newest MAX_RELANED of the last
    30 days. Returns how many changed."""
    since = timezone.now() - RECHECK_FOR
    saved = (
        WhyExplanation.no_workspace_objects.filter(
            project_id=project.pk, status=COMPLETED, created_at__gte=since
        )
        .order_by("-created_at")
        .values_list("id", "request")[: 5 * MAX_RELANED]
    )
    changed = 0
    taken = 0
    for explanation_id, asked in saved:
        window = (asked or {}).get("window") or {}
        # A saved window always has both ends; a missing one raises, as before.
        start = _at(cast(str, window.get("start")))
        end = _at(cast(str, window.get("end")))
        if start is None or end is None or not start <= lanes.utc(at) < end:
            continue
        taken += 1
        if relane(str(explanation_id), spans=False):
            changed += 1
        if taken >= MAX_RELANED:
            break
    return changed
