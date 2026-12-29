"""Why entry points: whether a number that moved has an explanation to open
(``lookup``, E46), the week's changes and how many moved a number
(``changes_summary``, E47), and the newest definition change of each eval
(``eval_changes``, for the Explore evals card).

Nothing here calls a model. The reads are bounded: the project's saved
explanations of the last 30 days, at most MAX_SERIES analytics series per
lookup, Topics' own Postgres facts, and the change events of the window.

A lookup never fails on a read that ran out of budget, or on a deployment
with no analytics cluster: the ref is then not clickable. Callers import this
module lazily and make one batched call per request, never one per row.

A ref (``WhyRef``) is ``{explanation_id, cause, confidence, direction,
clickable, create, fits, unchecked, unread}``:

- a saved explanation that covers the number: its id, its cause in a few
  words and how sure it is;
- else a change that fits the number's move by timing: no id and no cause,
  ``confidence`` ``timing_only``, ``fits`` changes, and ``create``, the body
  that starts an explanation of it (E51);
- else nothing to open: ``clickable`` false.

``unchecked`` and ``unread`` name what those changes were read without: a
part of a lane, and whole lanes.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from itertools import chain
from typing import Any, NamedTuple

import structlog
from django.core.cache import cache

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.why import COMPLETED, RESCORE_CONFIG_KEY, WhyExplanation
from tracer.services.clickhouse.query_builders.eval_metrics import (
    CHOICES,
    normalize_eval_output_type,
)
from tracer.services.clickhouse.read_budget import (
    ReadDeadlineExceeded,
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.why import change_points, events, explain, groups, lanes, series
from tracer.utils.helper import eval_output_type_for_config

logger = structlog.get_logger(__name__)

MAX_QUERIES = 50
# Distinct analytics series one lookup reads; queries past them are not
# clickable.
MAX_SERIES = 6
LOOKUP_CACHE_S = 600
SUMMARY_CACHE_S = 300
# An answer whose events read left a lane, or a part of one, unchecked may
# hold too few changes, so it is kept only this long before the part is tried
# again (``_kept_s``).
UNCHECKED_CACHE_S = 60
# When that try leaves the same part unchecked, as every one does for a
# project whose voice spans are past the read's size cap, its answers are
# kept as long as whole ones until this long after the first miss.
UNCHECKED_SEEN_S = 3600
# Changes whenever the project's saved explanations change what a lookup
# would answer; a kept answer written under another value is not served.
SAVED_GEN = "why-lookup:gen:{}"


def saved_changed(project_id) -> None:
    """A saved explanation of the project completed or was read again."""
    try:
        cache.set(SAVED_GEN.format(project_id), uuid.uuid4().hex, None)
    except Exception:
        logger.warning(
            "why_lookup_saved_changed_failed",
            project_id=str(project_id),
            exc_info=True,
        )


# Saved explanations a lookup reads: the newest of the last 30 days.
SAVED_SINCE = timedelta(days=30)
SAVED_LIMIT = 200
# The longest window the explainer reads, and the longest a topic's two
# stretches of days set against each other may reach (the explain view's
# MAX_STRETCHES_WINDOW).
MAX_WINDOW = timedelta(days=42)
STRETCHES = timedelta(days=60)
# A move is looked for in at least the two weeks before the window's end.
FIT_SPAN = timedelta(days=14)
# Onsets this close together share one events read.
EVENTS_GROUP = timedelta(days=31)
# Fewer points than this hold no change worth naming.
MIN_POINTS = 6
# A rate measure moves at least two points before it counts.
MIN_RATE_EFFECT = 0.02
# A saved change may sit this far outside the window and still be its move.
ONSET_SLACK = timedelta(days=1)
MAX_EVENTS_LISTED = 50
# What changed lists, under "Moved your numbers", the numbers that
# moved in the days its line names (the last two weeks, as All changes
# reads them); ``moved`` counts those cards. Without a window the count reads
# this far back.
MOVED_SINCE = timedelta(days=14)
# How far past the moment it starts a run's days may end (the explain
# view's LATEST_END_AHEAD).
END_AHEAD = timedelta(days=1)
# Runs of one number whose onsets are this many days apart, or fewer, read
# the same move: one found the drop at Dec 13, another at Dec 14.
SAME_MOVE_DAYS = 1
CAUSE_WORDS = 6
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)

TOPIC_MEASURE = "topic_measure"
SYSTEM_METRIC = series.SYSTEM_METRIC
EVAL_METRIC = series.EVAL_METRIC
METRIC_TYPES = (TOPIC_MEASURE, SYSTEM_METRIC, EVAL_METRIC)
# The measure the change summary reads Topics' overall move with.
SUMMARY_MEASURE = "resolution_rate"

CONFIDENCES = (
    explain.VERY_LIKELY,
    explain.LIKELY,
    explain.TIMING_ONLY,
    explain.CANT_SEPARATE,
)
DIRECTIONS = ("up", "down")
NAMING_STATES = (explain.CAUSE, explain.PARTLY)

# A verdict's cause in a few words, as the entry points say it.
NOISE_WORD = "Normal ups and downs"
OVERLAP_WORD = "Two changes at once"
NEW_REQUEST = "New kind of request"
USERS_WORD = "Different requests came in"


# ─── Small readers ───────────────────────────────────────────────────────────
def _utc(value) -> datetime | None:
    """Aware UTC from a datetime, a date or an ISO string; else None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        aware: datetime = lanes.utc(value)
        return aware
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed: datetime = lanes.utc(datetime.fromisoformat(text))
        except ValueError:
            return None
        return parsed
    return None


def _iso(value: datetime) -> str:
    text: str = lanes.utc(value).isoformat()
    return text


def _hour_floor(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0)


def _hour_ceil(at: datetime) -> datetime:
    floor = _hour_floor(at)
    return floor if floor == at else floor + HOUR


def _bucket_floor(at: datetime, bucket: str) -> datetime:
    floor = _hour_floor(at)
    return floor.replace(hour=0) if bucket == "day" else floor


def _uuid(value) -> str | None:
    if value in (None, ""):
        return None
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _rows(result: dict, name: str) -> list[dict]:
    found = (result or {}).get(name)
    return (
        [row for row in found if isinstance(row, dict)]
        if isinstance(found, list)
        else []
    )


def _ref(
    *,
    explanation_id: str | None = None,
    cause: str | None = None,
    confidence: str | None = None,
    direction: str | None = None,
    clickable: bool = False,
    create: dict | None = None,
    fits: int = 0,
    unchecked: Iterable[str] = (),
    unread: Iterable[str] = (),
) -> dict:
    return {
        "explanation_id": explanation_id,
        "cause": cause,
        "confidence": confidence,
        "direction": direction if direction in DIRECTIONS else None,
        "clickable": clickable,
        "create": create,
        "fits": fits,
        "unchecked": list(unchecked),
        "unread": list(unread),
    }


def _clip(text: str, words: int = CAUSE_WORDS) -> str:
    kept = str(text or "").split()
    return " ".join(kept[:words])


# ─── What a saved explanation says ───────────────────────────────────────────
def _event_label(result: dict, event_id) -> str:
    if not event_id:
        return ""
    for event in _rows(result, "events"):
        if str(event.get("id")) == str(event_id):
            return str(event.get("label") or "").strip()
    return ""


def cause_word(result: dict) -> str | None:
    """A saved verdict's cause in at most six words: "Prompt v2.4", "New kind
    of request", "Eval changed: Tone v4"; None when it names none (timing
    only, not sure yet)."""
    result = result or {}
    verdict = result.get("verdict") or {}
    kind = verdict.get("kind")
    family = result.get("family")
    headline = str(verdict.get("headline") or "").strip()
    if headline == explain.TOO_FEW_TO_TELL:
        # Not told from chance, which is not the same as found to be it.
        return headline
    if kind == explain.NOISE or family == explain.NOISE:
        return NOISE_WORD
    if kind == explain.OVERLAP:
        return OVERLAP_WORD
    if kind == explain.EVAL_CHANGED:
        return _clip(headline) or None
    if kind == explain.MIX:
        # A new kind of request carried most of a number over every topic.
        return NEW_REQUEST
    if family == explain.USERS:
        return NEW_REQUEST if NEW_REQUEST.lower() in headline.lower() else USERS_WORD
    if kind in (explain.CAUSE, explain.PARTIAL):
        cause = str(result.get("cause_event_id") or "")
        word = _event_label(result, cause)
        if not word:
            word = headline.split(" · ")[0].strip()
        elif explain.ran_less((result.get("comparisons") or {}).get(cause)):
            word = f"{word}{explain.LESS}"
        return _clip(word) or None
    return None


def shown_confidence(result: dict) -> str | None:
    """How sure, as the page shows it: "Very likely" is held at "Likely"
    while a lane was not checked (whyApi.shownConfidence)."""
    result = result or {}
    confidence = result.get("confidence")
    if confidence not in CONFIDENCES:
        return None
    capped = bool(result.get("confidence_capped_by")) or any(
        row.get("state") == lanes.NOT_CONNECTED
        for row in _rows(result, "sources") + _rows(result, "lanes")
    )
    if confidence == explain.VERY_LIKELY and capped:
        return explain.LIKELY
    return str(confidence)


def _onset_at(result: dict) -> datetime | None:
    onset = ((result or {}).get("change") or {}).get("onset") or {}
    return _utc(onset.get("t"))


def _direction_of(result: dict) -> str | None:
    onset = ((result or {}).get("change") or {}).get("onset") or {}
    direction = onset.get("direction")
    return str(direction) if direction in DIRECTIONS else None


def _saved(project, now: datetime) -> list:
    """The project's completed explanations of the last 30 days, newest
    first (one read per call)."""
    rows = (
        WhyExplanation.no_workspace_objects.filter(
            project=project, status=COMPLETED, created_at__gte=now - SAVED_SINCE
        )
        .defer("progress", "recovery_evidence", "error")
        .order_by("-created_at")[:SAVED_LIMIT]
    )
    return list(rows)


def _window_of(explanation) -> tuple[datetime | None, datetime | None]:
    window = (explanation.request or {}).get("window") or {}
    return _utc(window.get("start")), _utc(window.get("end"))


def _matches(explanation, query: dict, topic_ids: set[str]) -> bool:
    """Whether a saved explanation answers the query: the same metric and
    topic, a window that overlaps, and its change (if any) inside the
    window give or take a day. Filtered explanations answer no query."""
    asked = explanation.request or {}
    metric = asked.get("metric") or {}
    if metric.get("type") != query["metric"]["type"]:
        return False
    if str(metric.get("id") or "") != query["metric"]["id"]:
        return False
    scope = asked.get("scope") or {}
    if scope.get("filters") or scope.get("topic_filters") or scope.get("run_id"):
        return False
    scoped = _uuid(scope.get("topic_id")) or str(scope.get("topic_id") or "")
    if topic_ids:
        if scoped not in topic_ids:
            return False
    elif scoped:
        return False
    # The caller's number moved, up or down: a run that found it held, that
    # explains a move the other way, or that set two groups of sessions
    # against each other says nothing of that move.
    moved = query.get("moved")
    direction = _direction_of(explanation.result or {})
    if moved and (groups.is_groups(asked) or direction != moved):
        return False
    # The caller's number held: a run that found it moving, over other days,
    # would answer a grey change with "Why did it drop?".
    if query.get("saved_only") and direction and not groups.is_groups(asked):
        return False
    start, end = _window_of(explanation)
    if start is None or end is None:
        return False
    if end <= query["start"] or start >= query["end"]:
        return False
    onset = _onset_at(explanation.result)
    if onset is not None and not (
        query["start"] - ONSET_SLACK <= onset < query["end"] + ONSET_SLACK
    ):
        return False
    return True


def _saved_ref(explanation, cause: str | None = None) -> dict:
    result = explanation.result or {}
    return _ref(
        explanation_id=str(explanation.pk),
        cause=cause if cause is not None else cause_word(result),
        confidence=shown_confidence(result),
        direction=_direction_of(result),
        clickable=True,
    )


# How sure, strongest first: a named cause, then changes that landed
# together, then a change that fits only by timing.
STRENGTH = (
    explain.VERY_LIKELY,
    explain.LIKELY,
    explain.CANT_SEPARATE,
    explain.TIMING_ONLY,
)


def _strength(explanation) -> int:
    """A saved explanation's place in STRENGTH; one that found nothing to be
    sure of comes last."""
    confidence = shown_confidence(explanation.result or {})
    if confidence not in STRENGTH:
        return len(STRENGTH)
    return STRENGTH.index(confidence)


def _from_saved(query: dict, saved: list, topic_ids: set[str]) -> dict | None:
    # The strongest answer to the query, the newest of those: a run started
    # later that found only timing does not hide a saved cause.
    found = [one for one in saved if _matches(one, query, topic_ids)]
    if found:
        return _saved_ref(min(found, key=_strength))
    if query["new_topic"]:
        # A new topic with no explanation of its own: the overall one of new
        # kinds of requests coming in names it, whichever way it moved.
        overall = {**query, "moved": None}
        for explanation in saved:
            family = (explanation.result or {}).get("family")
            if family == explain.USERS and _matches(explanation, overall, set()):
                return _saved_ref(explanation, cause=NEW_REQUEST)
    return None


# ─── Topics ──────────────────────────────────────────────────────────────────
def _topics(project, ids: list[str]) -> dict[str, Any]:
    """{asked topic id: the live topic it is now}, for the project's own
    topics only (a merged topic follows into its target). A report's
    category id, or another project's topic, is left out."""
    wanted = {topic_id for topic_id in (_uuid(i) for i in ids) if topic_id}
    if not wanted:
        return {}
    try:
        from tracer.models.topics import Topic
        from tracer.services.topics import store
    except ImportError:
        return {}
    rows = Topic.no_workspace_objects.filter(project=project, id__in=wanted)
    return {str(row.pk): store.resolve_topic(row) for row in rows}


def _topics_live(project) -> bool:
    try:
        from tracer.models.topics import TopicConfig, TopicConfigStatus
    except ImportError:
        return False
    return TopicConfig.no_workspace_objects.filter(
        project=project, status=TopicConfigStatus.LIVE
    ).exists()


def _measure_unit(measure_id: str) -> str:
    try:
        from tracer.services.topics import measures
    except ImportError:
        return ""
    try:
        return str(measures.unit_of(measure_id))
    except (KeyError, ValueError):
        return ""


# ─── Series ──────────────────────────────────────────────────────────────────
def _plan(query: dict) -> dict:
    """The span a query's move is looked for in: at least the two weeks
    before the window's end hour, at most six weeks, by the day for a topic
    measure or a long span, else by the hour."""
    end = _hour_ceil(query["end"])
    start = min(query["start"], end - FIT_SPAN)
    start = _hour_floor(max(start, end - MAX_WINDOW))
    long_span = end - start > FIT_SPAN
    bucket = "day" if query["metric"]["type"] == TOPIC_MEASURE or long_span else "hour"
    return {"start": start, "end": end, "bucket": bucket}


def _first_day(plan: dict) -> datetime:
    """The midnight a plan's per-day series start on."""
    start: datetime = plan["start"]
    return start.replace(hour=0, minute=0, second=0, microsecond=0)


def _point(at, value, n) -> dict | None:
    at = _utc(at)
    if at is None or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return {"t": at, "value": number, "n": int(n or 0)}


def _daily(project, lens: str, topic_ids: list[str], plan: dict, measure_id: str):
    """{topic id: points} from Topics' daily rows, each with the sessions its
    value was read from; {} where Topics can't say."""
    try:
        from tracer.services.topics import analytics
    except ImportError:
        return {}
    try:
        found = analytics.daily(
            project,
            lens,
            topic_ids,
            window=(plan["start"], plan["end"]),
            measure_id=measure_id,
            unit_ids=None,
            # Every day from the one the plan starts on, as _overall reads.
            days=math.ceil((plan["end"] - _first_day(plan)) / DAY),
        )
    except ValueError:
        return {}
    out: dict[str, list[dict]] = {}
    for topic_id, rows in (found or {}).items():
        points = [
            point
            for row in rows or []
            if (
                point := _point(
                    row.get("date"), row.get("measure"), row.get("readings")
                )
            )
        ]
        out[str(topic_id)] = sorted(points, key=lambda point: point["t"])
    return out


def _overall(project, measure_id: str, plan: dict) -> list[dict] | None:
    """The measure over all of the project's read units, per UTC day."""
    try:
        from tracer.services.topics import measures, store
    except ImportError:
        return None
    from django.db.models import Count
    from django.db.models.functions import TruncDay

    start = _first_day(plan)
    try:
        aggregates = measures.aggregates(measure_id)
    except ValueError:
        return None
    facts = store.facts(project, window=(start, plan["end"]))
    rows = (
        facts.order_by()
        .values(day=TruncDay("started_at", tzinfo=UTC))
        .annotate(rows=Count("id"), **aggregates)
        .order_by("day")
    )
    points = []
    for row in rows:
        value = measures.from_aggregates(measure_id, row)
        point = _point(row["day"], value, row.get("m_n", row["rows"]))
        if point is not None:
            points.append(point)
    return points


def _eval_metric(project, config_id: str) -> dict | None:
    """The eval as a series metric, with its output type; None for an eval
    that isn't the project's, or one that returns choices."""
    config = (
        CustomEvalConfig.no_workspace_objects.filter(id=config_id, project=project)
        .exclude(config__has_key=RESCORE_CONFIG_KEY)
        .select_related("eval_template")
        .first()
    )
    if config is None:
        return None
    output = normalize_eval_output_type(eval_output_type_for_config(config))
    if output == CHOICES:
        return None
    return {"type": EVAL_METRIC, "id": str(config.pk), "output": output}


def _metric_points(project, kind: str, metric_id: str, plan: dict) -> list[dict] | None:
    """A system or eval metric's points from the analytics cluster; None
    when it can't be read (no cluster, out of budget, not the project's)."""
    metric: dict | None = {"type": kind, "id": metric_id}
    if kind == EVAL_METRIC:
        metric = _eval_metric(project, metric_id)
    if metric is None:
        return None
    try:
        found = series.build(
            project, metric, plan["start"], plan["end"], plan["bucket"]
        )
    except (events.NotConnected, ValueError, KeyError):
        return None
    except Exception as exc:
        if not is_clickhouse_api_read_unavailable_error(exc):
            raise
        logger.info("why_lookup_series_unavailable", project_id=str(project.pk))
        return None
    points = [
        point
        for row in found.get("points") or []
        if (point := _point(row.get("t"), row.get("value"), row.get("n")))
    ]
    return sorted(points, key=lambda point: point["t"])


def _series(project, queries: list[dict], plans: list[dict], topics: dict) -> list:
    """Each query's points, or None where there are none to read. Topic
    measures read Topics (one read per lens, measure and span); other
    metrics read at most MAX_SERIES distinct series."""
    out: list = [None] * len(queries)
    live: bool | None = None
    batches: dict[tuple, list[int]] = {}
    overall: dict[tuple, list[int]] = {}
    reads: dict[tuple, list[int]] = {}
    for index, (query, plan) in enumerate(zip(queries, plans, strict=True)):
        kind, metric_id = query["metric"]["type"], query["metric"]["id"]
        if kind != TOPIC_MEASURE:
            key = (kind, metric_id, plan["start"], plan["end"], plan["bucket"])
            reads.setdefault(key, []).append(index)
            continue
        if live is None:
            live = _topics_live(project)
        if not live:
            continue
        if query["topic_id"] is None:
            overall.setdefault((metric_id, plan["start"], plan["end"]), []).append(
                index
            )
            continue
        topic = topics.get(query["topic_id"])
        if topic is None:
            continue
        lens = query["lens"] or getattr(topic, "lens", "") or ""
        batch_key = (lens, metric_id, plan["start"], plan["end"])
        batches.setdefault(batch_key, []).append(index)
    remaining = MAX_SERIES
    for (metric_id, _, _), indexes in overall.items():
        if not remaining:
            break
        remaining -= 1
        series_points = _overall(project, metric_id, plans[indexes[0]])
        for i in indexes:
            out[i] = series_points
    for (lens, metric_id, _start, _end), indexes in batches.items():
        if not remaining:
            break
        remaining -= 1
        ids = sorted({str(topics[queries[i]["topic_id"]].pk) for i in indexes})
        found = _daily(project, lens, ids, plans[indexes[0]], metric_id)
        for i in indexes:
            out[i] = found.get(str(topics[queries[i]["topic_id"]].pk))
    for count, ((kind, metric_id, *_), indexes) in enumerate(reads.items()):
        if count >= remaining:
            break
        points = _metric_points(project, kind, metric_id, plans[indexes[0]])
        for i in indexes:
            out[i] = points
    return out


# ─── Timing ──────────────────────────────────────────────────────────────────
def _onset(points, query: dict, plan: dict) -> dict | None:
    """The move inside the query's window: ``{t, direction, bucket}``, or
    None when nothing moved there. A rate moves by the same rule as in its
    explanation: days (or hours) of a few readings count only together."""
    if not points or len(points) < MIN_POINTS:
        return None
    min_effect, fewest, by_order = 0.0, 0, False
    metric = query["metric"]
    if metric["type"] == TOPIC_MEASURE:
        if _measure_unit(metric["id"]) == "pct":
            # A topic's rates are shares of 1, a series' are in percent.
            points = [{**point, "value": 100 * point["value"]} for point in points]
            min_effect, fewest = 100 * MIN_RATE_EFFECT, change_points.FEW_ROWS
    elif series.unit_of(metric) == "%":
        fewest, by_order = change_points.FEW_ROWS, True
    # The shift the explanation this row starts will start from.
    found = change_points.detect(
        points, min_effect=min_effect, largest=True, fewest=fewest, by_order=by_order
    )
    onset = found.get("onset") or {}
    if found.get("is_noise") or not onset.get("delta"):
        return None
    at = _utc(onset.get("t"))
    if at is None:
        return None
    bucket = plan["bucket"]
    earliest = _bucket_floor(query["start"], bucket) - explain.STEP[bucket]
    if not earliest <= at < plan["end"]:
        return None
    return {"t": at, "direction": onset.get("direction"), "bucket": bucket}


class _Read(NamedTuple):
    """What an events read left out: the parts of a lane it left unchecked
    (``events.collect``) and the lanes it could not read; and how long a
    window it read, None when the answer rests on no read."""

    unchecked: tuple[str, ...] = ()
    unread: tuple[str, ...] = ()
    span: timedelta | None = None


class _Changes(NamedTuple):
    """Change events, and the read they are from."""

    events: list[dict]
    read: _Read = _Read()


def _unread_lanes(found: dict) -> tuple[str, ...]:
    """The lanes an events read could not read."""
    return tuple(
        str(row.get("source"))
        for row in _rows(found, "sources")
        if row.get("state") == lanes.UNAVAILABLE
    )


def _collect(project, start: datetime, end: datetime) -> _Changes:
    """The change events in a window; none, and every lane unread, when they
    can't be read."""
    try:
        found = events.collect(project, start, end)
    except events.NotConnected:
        return _Changes([])
    except Exception as exc:
        if not is_clickhouse_api_read_unavailable_error(exc):
            raise
        logger.info("why_lookup_events_unavailable", project_id=str(project.pk))
        return _Changes([], _Read((), tuple(events.COLLECTORS), end - start))
    unchecked = tuple(found.get("unchecked") or ())
    read = _Read(unchecked, _unread_lanes(found), end - start)
    return _Changes(list(found.get("events") or []), read)


def _kept_s(project, read: _Read, whole_s: int, now: datetime) -> int:
    """How long an answer that rests on an events read is kept: ``whole_s``,
    or UNCHECKED_CACHE_S when the read left something out.

    A lane that could not be read may be readable in a minute, however often
    that happens. A part left unchecked twice, with no read of as long a
    window checking it in between, is over its read's size cap, and reading
    everything again every minute is not what will change it: until
    UNCHECKED_SEEN_S after the first miss, answers without it are kept
    ``whole_s`` as well."""
    if read.unread:
        return UNCHECKED_CACHE_S
    if read.span is None:
        return whole_s
    key = f"why-unchecked:v1:{project.pk}"
    at, span = now.timestamp(), read.span.total_seconds()
    noted = cache.get(key)
    noted = noted if isinstance(noted, dict) else {}
    # {part: (when it was first missed, how long a window that read)}. A
    # shorter window can fit the cap where a longer one never does, so only
    # a read of as long a window says the miss was a passing one.
    missed = {
        part: miss
        for part, miss in noted.items()
        if part in read.unchecked or miss[1] > span
    }
    for part in read.unchecked:
        missed.setdefault(part, (at, span))
    if missed != noted:
        cache.set(key, missed, UNCHECKED_SEEN_S)
    again = all(at - missed[part][0] >= UNCHECKED_CACHE_S for part in read.unchecked)
    return whole_s if again else UNCHECKED_CACHE_S


def _fit_window(onset: dict) -> tuple[datetime, datetime]:
    """A change fits when it lands at most FIT_BEFORE before the move, or in
    the move's own bucket (as the explanation itself reads it)."""
    return onset["t"] - explain.FIT_BEFORE, explain.bucket_end(
        onset["t"], onset["bucket"]
    )


def _fits(project, onsets: list) -> list[_Changes]:
    """For each onset, the changes that fit it, with one events read per
    group of onsets within EVENTS_GROUP."""
    out = [_Changes([]) for _ in onsets]
    order = sorted((onset["t"], i) for i, onset in enumerate(onsets) if onset)
    groups: list[list[int]] = []
    first: datetime | None = None
    for at, index in order:
        if groups and first is not None and at - first <= EVENTS_GROUP:
            groups[-1].append(index)
        else:
            groups.append([index])
            first = at
    for group in groups:
        start = min(_fit_window(onsets[i])[0] for i in group)
        end = max(_fit_window(onsets[i])[1] for i in group)
        found = _collect(project, start, end)
        for i in group:
            early, late = _fit_window(onsets[i])
            fit = [
                event
                for event in found.events
                if event.get("id") and early <= lanes.utc(event["at"]) < late
            ]
            out[i] = found._replace(events=fit)
    return out


def _create(project, query: dict, plan: dict, topics: dict) -> dict:
    """The E51 body that starts an explanation of this move. Optional
    members the explanation does not need are left out. A topic's move from
    the days before its window (``against``) is asked about across the two,
    as its page asks, so the answer is about the change shown."""
    body: dict = {
        "project_id": str(project.pk),
        "metric": dict(query["metric"]),
        "start": _iso(plan["start"]),
        "end": _iso(plan["end"]),
        "bucket": plan["bucket"],
        "compare": "auto",
    }
    against = query["against"]
    if against is not None:
        del body["compare"]
        length, whole = query["end"] - query["start"], query["end"] - against
        # A day or two is read by the hour, as its page asks it.
        by_hour = length < 3 * DAY and whole <= FIT_SPAN
        body.update(
            start=_iso(against),
            split_at=_iso(query["start"]),
            end=_iso(query["end"]),
            bucket="hour" if by_hour else "day",
        )
        if query["against_end"] is not None:
            body["before_end"] = _iso(query["against_end"])
    topic = topics.get(query["topic_id"]) if query["topic_id"] else None
    if topic is not None:
        body["metric"].update(
            topic_id=str(topic.pk),
            lens=query["lens"] or getattr(topic, "lens", "") or "",
        )
    return body


class _Found(NamedTuple):
    """A query's answer: its ref, the ids of the changes that fit its move,
    and what the read of the changes it rests on left out."""

    ref: dict
    fit_ids: Sequence[str] = ()
    read: _Read = _Read()


def _by_timing(project, queries: list[dict], topics: dict) -> list[_Found]:
    """An answer per query, from the move in its series and the changes
    around it. A move whose changes were not all read says which were not
    (the ref's ``unchecked`` and ``unread``), whether or not a change fits
    it."""
    plans = [_plan(query) for query in queries]
    points = _series(project, queries, plans, topics)
    onsets = [
        _onset(found, query, plan)
        for found, query, plan in zip(points, queries, plans, strict=True)
    ]
    fits = _fits(project, onsets)
    out: list[_Found] = []
    for query, plan, onset, fit in zip(queries, plans, onsets, fits, strict=True):
        if onset is None:
            out.append(_Found(_ref()))
            continue
        ref = _ref(
            direction=onset["direction"],
            unchecked=fit.read.unchecked,
            unread=fit.read.unread,
        )
        if fit.events:
            ref.update(
                confidence=explain.TIMING_ONLY,
                clickable=True,
                create=_create(project, query, plan, topics),
                fits=len(fit.events),
            )
        ids = [str(event["id"]) for event in fit.events]
        out.append(_Found(ref, ids, fit.read))
    return out


# ─── lookup (E46) ────────────────────────────────────────────────────────────
def _query(raw: object) -> dict | None:
    """A query with aware times and a canonical topic id, its window clamped
    to six weeks; None when it can't be read."""
    if not isinstance(raw, dict):
        return None
    metric = raw.get("metric") or {}
    kind = metric.get("type") if isinstance(metric, dict) else None
    metric_id = str(metric.get("id") or "") if isinstance(metric, dict) else ""
    start, end = _utc(raw.get("start")), _utc(raw.get("end"))
    if kind not in METRIC_TYPES or not metric_id or start is None or end is None:
        return None
    if end <= start:
        return None
    # The days a topic's number moved from, where one question can hold them
    # and the window.
    against = _utc(raw.get("against")) if kind == TOPIC_MEASURE else None
    if against is not None and not end - STRETCHES <= against < start:
        against = None
    # Where those days end, when that is before the window starts.
    against_end = _utc(raw.get("against_end"))
    if against is None or (against_end and not against < against_end < start):
        against_end = None
    start = max(start, end - MAX_WINDOW)
    topic_id = raw.get("topic_id")
    moved = raw.get("moved")
    return {
        "key": str(raw.get("key")),
        "metric": {"type": kind, "id": metric_id},
        "topic_id": (_uuid(topic_id) or str(topic_id)) if topic_id else None,
        "lens": str(raw.get("lens") or "") or None,
        "start": start,
        "end": end,
        "new_topic": bool(raw.get("new_topic")),
        # Which way the caller says the number moved, when it does.
        "moved": moved if moved in DIRECTIONS else None,
        "against": against,
        "against_end": against_end,
        # Answered from the saved explanations alone: a number that held
        # can still have one (normal ups and downs), but no move to time.
        "saved_only": raw.get("saved_only") is True,
    }


def _cache_key(project, query: dict) -> str:
    asked = {
        "metric": query["metric"],
        "topic_id": query["topic_id"],
        "lens": query["lens"],
        "start": _iso(_hour_floor(query["start"])),
        "end": _iso(_hour_floor(query["end"])),
        "new_topic": query["new_topic"],
        "moved": query["moved"],
        "against": _iso(_hour_floor(query["against"])) if query["against"] else None,
    }
    if query["against_end"]:
        asked["against_end"] = _iso(_hour_floor(query["against_end"]))
    # A saved-only miss is not the timed answer of the same number.
    if query.get("saved_only"):
        asked["saved_only"] = True
    digest = hashlib.sha256(
        json.dumps(asked, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return f"why-lookup:v3:{project.pk}:{digest}"


def _answer(project, queries: list[dict], now: datetime) -> list[_Found]:
    """Uncached answers, in order: a saved explanation first, else a fit by
    timing (never for a saved-only query, which reads no series). A topic
    id that is not one of the project's topics is never clickable."""
    saved = _saved(project, now)
    topics = _topics(
        project, [query["topic_id"] for query in queries if query["topic_id"]]
    )
    answers: list[_Found | None] = [None] * len(queries)
    timed: list[int] = []
    for index, query in enumerate(queries):
        topic_ids: set[str] = set()
        if query["topic_id"]:
            topic = topics.get(query["topic_id"])
            if topic is None or (query["lens"] and query["lens"] != topic.lens):
                answers[index] = _Found(_ref())
                continue
            topic_ids = {query["topic_id"], str(topic.pk)}
        found = _from_saved(query, saved, topic_ids)
        if found is not None:
            answers[index] = _Found(found)
        elif query.get("saved_only"):
            answers[index] = _Found(_ref())
        else:
            timed.append(index)
    if timed:
        by_timing = _by_timing(project, [queries[i] for i in timed], topics)
        for index, answer in zip(timed, by_timing, strict=True):
            answers[index] = answer
    return [answer or _Found(_ref()) for answer in answers]


def lookup(
    project, queries: list[dict], *, now: datetime | None = None
) -> dict[str, dict]:
    """{key: WhyRef} for every query with a key (see the module's doc).

    queries: ``[{"key", "metric": {"type": "topic_measure" | "system_metric" |
    "eval_metric", "id"}, "topic_id", "lens", "start", "end", "new_topic",
    "saved_only"}]``, times as datetimes or ISO strings; ``saved_only`` True
    answers from saved explanations alone. More than MAX_QUERIES raise
    ValueError. Never calls a model; a read out of budget, or no analytics
    cluster, leaves a ref not clickable. A ref whose changes were read
    without a part of a lane, or without a whole one, names it
    (``unchecked``, ``unread``; every lane when none could be read), so
    "nothing fits" or "2 changes fit" is not read as every change checked,
    and is kept for less time (``_kept_s``).
    """
    queries = list(queries or [])
    if len(queries) > MAX_QUERIES:
        raise ValueError(f"At most {MAX_QUERIES} queries.")
    now = lanes.utc(now) if now is not None else datetime.now(UTC)
    out: dict[str, dict] = {}
    asked: list[tuple[dict, str]] = []
    for raw in queries:
        key = str((raw or {}).get("key") or "") if isinstance(raw, dict) else ""
        if not key:
            continue
        query = _query(raw)
        if query is None:
            out[key] = _ref()
            continue
        asked.append((query, _cache_key(project, query)))
    # One cache read for every number asked and one write for the answers
    # (one more for those not read whole): the Topics list asks for up to
    # MAX_QUERIES rows at once.
    gen_key = SAVED_GEN.format(project.pk)
    kept = (
        cache.get_many([*(cache_key for _, cache_key in asked), gen_key])
        if asked
        else {}
    )
    gen = kept.get(gen_key)
    pending: list[tuple[dict, str]] = []
    for query, cache_key in asked:
        cached = kept.get(cache_key)
        if (
            isinstance(cached, dict)
            and cached.get("gen") == gen
            and isinstance(cached.get("ref"), dict)
        ):
            out[query["key"]] = dict(cached["ref"])
        else:
            pending.append((query, cache_key))
    if not pending:
        return out
    answers = _answer(project, [query for query, _ in pending], now)
    kept_s = {
        read: _kept_s(project, read, LOOKUP_CACHE_S, now)
        for read in dict.fromkeys(answer.read for answer in answers)
    }
    fresh: dict[int, dict[str, dict]] = {}
    for (query, cache_key), answer in zip(pending, answers, strict=True):
        kept_ref = {"gen": gen, "ref": answer.ref}
        fresh.setdefault(kept_s[answer.read], {})[cache_key] = kept_ref
        out[query["key"]] = dict(answer.ref)
    for seconds, refs in fresh.items():
        cache.set_many(refs, seconds)
    return out


# ─── changes_summary (E47) ───────────────────────────────────────────────────
def _listed(found: list[dict], start: datetime, end: datetime) -> list[dict]:
    listed = []
    for event in found:
        if not event.get("id"):
            continue
        at = _utc(event.get("at"))
        if at is None or not start <= at < end:
            continue
        diff = event.get("diff")
        listed.append(
            {
                "id": str(event["id"]),
                "kind": str(event.get("kind") or ""),
                "label": str(event.get("label") or ""),
                "at": _iso(at),
                "origin": str(event.get("origin") or ""),
                # The model a new one took the place of, for the charts that
                # mark the day (``collectors.model``).
                "replaces": str(diff.get("replaces") or "")
                if isinstance(diff, dict)
                else "",
            }
        )
    return listed


def _moved(
    project, start: datetime, end: datetime, ids: set[str], now: datetime
) -> dict:
    """{event id: explanation id or None} for the changes that moved a
    number: named as a cause or a part by a saved explanation of the window
    (that explanation's id), or, with Topics live, fitting the move of the
    project's overall resolution (no id)."""
    moved: dict[str, str | None] = {}
    if not ids:
        return moved
    for explanation in _saved(project, now):
        result = explanation.result or {}
        if result.get("family") == explain.NOISE:
            continue
        w_start, w_end = _window_of(explanation)
        if w_start is None or w_end is None or w_end <= start or w_start >= end:
            continue
        named = set()
        if result.get("cause_event_id"):
            named.add(str(result["cause_event_id"]))
        for row in _rows(result, "sources") + _rows(result, "lanes"):
            if row.get("state") in NAMING_STATES and row.get("event_id"):
                named.add(str(row["event_id"]))
        for event_id in sorted(named & ids):
            # Newest explanation first: it keeps the event.
            moved.setdefault(event_id, str(explanation.pk))
    if _topics_live(project):
        query = _query(
            {
                "key": "overall",
                "metric": {"type": TOPIC_MEASURE, "id": SUMMARY_MEASURE},
                "start": start,
                "end": end,
            }
        )
        if query is not None:
            for found in _by_timing(project, [query], {}):
                for event_id in found.fit_ids:
                    if event_id in ids:
                        moved.setdefault(event_id, None)
    return moved


def _listed_moved(
    project, start: datetime, end: datetime, listed: list[dict], now: datetime, key: str
) -> dict:
    """``_moved`` for the changes listed, cached for SUMMARY_CACHE_S under the
    summary's ``key`` and those changes, so a new list never reads an older
    list's moves."""
    ids = {event["id"] for event in listed}
    digest = hashlib.sha256(json.dumps(sorted(ids)).encode()).hexdigest()
    key = f"{key}:moved:{digest}"
    moved = cache.get(key)
    if not isinstance(moved, dict):
        moved = _moved(project, start, end, ids, now)
        cache.set(key, moved, SUMMARY_CACHE_S)
    return moved


def _number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return math.isfinite(value)


def _reads_move(change) -> bool:
    """Whether a snapshot's change read a number moving: a size and the level
    before it, not normal ups and downs."""
    if not isinstance(change, dict) or change.get("is_noise"):
        return False
    onset = change.get("onset")
    segments = change.get("segments")
    if not isinstance(onset, dict) or not isinstance(segments, list) or not segments:
        return False
    first = segments[0] if isinstance(segments[0], dict) else {}
    return _number(onset.get("delta")) and _number(first.get("mean"))


def _names_cause(row: dict) -> bool:
    """Whether a snapshot named a change as the cause, or a part of one: it
    found a number that moved."""
    if row.get("result__cause_event_id"):
        return True
    sources = row.get("result__sources")
    rows = sources if isinstance(sources, list) else []
    return any(
        isinstance(source, dict) and source.get("state") in NAMING_STATES
        for source in rows
    )


# A measure's fields that say which number it is: its kind, id, topic and
# lens, and a saved report's run.
NUMBER_FIELDS = ("type", "id", "topic_id", "lens", "run_id")


def _number_key(row: dict) -> str:
    """Which number a run explained, as What changed shows one
    card a number: its measure and its scope, as the page reads it (a
    topic's filters by their count: the explanation's detail never serves
    their values). Runs of one number are one move when their onsets are
    close (``_move_day``, SAME_MOVE_DAYS)."""
    metric = row.get("request__metric")
    metric = metric if isinstance(metric, dict) else {}
    scope = row.get("request__scope")
    if isinstance(scope, dict) and scope.get("topic_filters"):
        scope = {
            **{key: value for key, value in scope.items() if key != "topic_filters"},
            "filter_count": len(scope["topic_filters"]),
        }
    return json.dumps(
        [[metric.get(key) for key in NUMBER_FIELDS], scope],
        sort_keys=True,
        default=str,
    )


def _move_day(at: datetime) -> date:
    """The UTC midnight nearest where a number started to move, so a run
    around a release shipped at 23:59 and one that found the break at the
    next midnight read the same day."""
    return (at.astimezone(UTC) + timedelta(hours=12)).date()


def count_moves(found: list[tuple[str, datetime | None, str | None]]) -> int:
    """How many moves ``(number key, onset, cause)`` runs hold (``_moves``)."""
    return len(_moves(found))


def _moves(found: list[tuple[str, datetime | None, str | None]]) -> list[list[int]]:
    """The moves ``(number key, onset, cause)`` runs hold, each as the places
    of its runs in ``found``, in order. As What changed shows one card a move:
    one number's runs whose
    onsets are SAME_MOVE_DAYS or fewer days apart (by nearest midnight), or
    that name the same change as the cause, are one move, so one drop found
    at Dec 13 by one run and at Dec 14 by another counts once. A run that
    joins two moves (one by its day, one by its cause) makes them one. A run
    with no time joins only by its cause."""
    moves: dict[str, list[tuple[set[date], set[str], list[int]]]] = {}
    for place, (key, at, cause) in enumerate(found):
        day = _move_day(at) if at is not None else None
        held = moves.get(key, [])
        joined = [
            move
            for move in held
            if (cause and cause in move[1])
            or (
                day is not None
                and any(abs((day - other).days) <= SAME_MOVE_DAYS for other in move[0])
            )
        ]
        days = {day} if day is not None else set()
        causes = {cause} if cause else set()
        places = [place]
        for move_days, move_causes, move_places in joined:
            days |= move_days
            causes |= move_causes
            places += move_places
        rest = [move for move in held if move not in joined]
        moves[key] = [*rest, (days, causes, sorted(places))]
    return [places for held in moves.values() for _, _, places in held]


def _finished_runs(project, since: datetime) -> list[dict]:
    """The few fields the counts read of the project's completed
    explanations, newest first, in one read. A run's days may end up to
    END_AHEAD past when it was made, so runs made that much before ``since``
    are read too."""
    fields = (
        "id",
        "result__family",
        "result__change",
        "result__cause_event_id",
        "result__sources",
        "result__waterfall",
        "request__window__start",
        "request__window__end",
        "request__metric",
        "request__scope",
        "saved_at",
        "snapshot_at",
    )
    return list(
        WhyExplanation.no_workspace_objects.filter(
            project=project, status=COMPLETED, created_at__gte=since - END_AHEAD
        )
        .order_by("-created_at")
        .values(*fields)[:SAVED_LIMIT]
    )


def moved_numbers(project, now: datetime, since: datetime | None = None) -> int:
    """How many numbers moved in the window, as What changed's
    "Moved your numbers" counts its cards (``groupExplanations`` in the
    list): the project's completed explanations of a change that started at
    or after ``since`` (the window's start; MOVED_SINCE before ``now``
    without one), by the onset the snapshot found, else the end of the days
    it read, that is not normal ups and downs and that read a number moving
    (a change with a size and a level before it) or named a cause, each
    number's move once however many runs explained it (``count_moves``). A
    run with no time is a move of its own."""
    since = since if since is not None else now - MOVED_SINCE
    return _numbers_moved(_finished_runs(project, since), since)


def _numbers_moved(rows: list[dict], since: datetime) -> int:
    """``moved_numbers`` over runs already read (``_finished_runs``)."""
    return len(_cards(rows, since)[0])


def _cards(
    rows: list[dict], since: datetime
) -> tuple[list[list[dict]], list[list[dict]]]:
    """``(moved, earlier)``: the runs of each move What changed has a card
    for, newest first, the moves from ``since`` on and the ones before it,
    which the page keeps apart as saved history. A run of normal ups and
    downs, or that read no number moving, has none."""
    moved: list[dict] = []
    earlier: list[dict] = []
    found: dict[str, tuple[str, datetime | None, str | None]] = {}
    for row in rows:
        change = row.get("result__change")
        if row.get("result__family") == explain.NOISE:
            continue
        if not _reads_move(change) and not _names_cause(row):
            continue
        # The onset whenever the snapshot found one, as the list places a
        # card, else the end of the days it read.
        onset = change.get("onset") if isinstance(change, dict) else None
        onset = onset if isinstance(onset, dict) else {}
        at = _utc(onset.get("t")) or _utc(row.get("request__window__end"))
        (earlier if at is not None and at < since else moved).append(row)
        cause = str(row.get("result__cause_event_id") or "")
        # A run with no time is a card, and a move, of its own.
        key = _number_key(row) if at is not None else f"run:{row['id']}"
        # The change itself, as the page joins two runs by the cause's name:
        # its id also says at what minute each of them saw it.
        found[str(row["id"])] = (key, at, _occurrence(cause) or cause or None)

    def cards(runs: list[dict]) -> list[list[dict]]:
        places = _moves([found[str(row["id"])] for row in runs])
        return [[runs[place] for place in move] for move in places]

    return cards(moved), cards(earlier)


def _behind(rows: list[dict], since: datetime) -> set[str]:
    """The ids of the runs whose move What changed shows by another run's
    card (``hiddenRuns`` on the page): of one move's runs the card is the one
    saved to the project's changes if any, else the newest that named a cause
    or a part of one, else the newest. What a run behind it named stands no
    longer: the newer answer for that move says what moved the number."""

    def rank(row: dict) -> int:
        named = row.get("result__cause_event_id") or row.get("result__family")
        return (2 if row.get("saved_at") else 0) + (1 if named else 0)

    behind: set[str] = set()
    for card in chain(*_cards(rows, since)):
        # Of equals the first, and a card's runs are newest first.
        shown = max(card, key=rank)
        behind |= {str(row["id"]) for row in card if row is not shown}
    return behind


# An event id ends in the minute the change was seen; the rest names the
# change itself, so the same one read over other days keeps that name.
SEEN_AT = re.compile(r"(.+:.+):\d{8}T\d{4}")


def _occurrence(event_id: str) -> str:
    """The change an event id names, whatever minute it was seen at; "" when
    the id does not say (What changed's ``occurrenceOf``)."""
    found = SEEN_AT.fullmatch(event_id)
    return found.group(1) if found else ""


def _moving(row: dict) -> set[str]:
    """The ids of the changes a run named as the cause of its number's move,
    or as a part of it: its cause, the lanes' rows and the measured parts."""
    named = {row.get("result__cause_event_id")}
    sources = row.get("result__sources")
    for source in sources if isinstance(sources, list) else []:
        if isinstance(source, dict) and source.get("state") in NAMING_STATES:
            named.add(source.get("event_id"))
    parts = row.get("result__waterfall")
    for part in parts if isinstance(parts, list) else []:
        if not isinstance(part, dict) or not _number(part.get("d")):
            continue
        if part.get("kind") == "step":
            named.add(part.get("event_id"))
        elif part.get("kind") == "joint":
            named.update(part.get("event_ids") or [])
    return {str(event_id) for event_id in named if event_id}


def _changes_that_moved(rows: list[dict], listed: list[dict]) -> list[dict]:
    """The changes ``listed`` that moved a number: named as the cause or a
    part cause by a run in ``rows``, by the change's own id, or by the change
    the id names when the run read the day it landed (What changed's
    ``movedCount``). A change that only came near a move, was ruled out, or
    that nobody asked about, moved none."""
    ids: set[str] = set()
    seen: dict[str, list[tuple[datetime, datetime]]] = {}
    for row in rows:
        if row.get("result__family") == explain.NOISE:
            continue
        named = _moving(row)
        ids |= named
        first = _utc(row.get("request__window__start"))
        last = _utc(row.get("request__window__end"))
        if first is None or last is None:
            continue
        for occurrence in {_occurrence(event_id) for event_id in named} - {""}:
            seen.setdefault(occurrence, []).append((first, last))

    def moved(event: dict) -> bool:
        if event["id"] in ids:
            return True
        at = _utc(event["at"])
        days = seen.get(_occurrence(event["id"]), [])
        return at is not None and any(first <= at < last for first, last in days)

    return [event for event in listed if moved(event)]


def changes_summary(
    project,
    start,
    end,
    *,
    seen_at=None,
    include_events: bool = False,
    now: datetime | None = None,
) -> dict:
    """``{changes, moved, new_since_last_visit, text, tooltip, unchecked,
    events}`` for the change events in ``[start, end)``.

    ``changes`` counts only those that moved a number: a saved explanation
    names each as the cause or a part cause (``_changes_that_moved``), and of
    several of one move only the one What changed shows (``_behind``).
    ``new_since_last_visit`` counts, of those, the ones a visit at ``seen_at``
    could not show: landed since, or first named by a run that finished
    since; all of them without it. So a badge never announces a change that
    moved nothing. ``events`` are all the changes detected (newest first, at most
    MAX_EVENTS_LISTED), for the charts that mark a model's switch, each with
    ``moved`` and ``explanation_id`` too with ``include_events``.
    ``unchecked`` names the parts of a lane they leave out, and the tooltip
    says so.

    ``moved`` is how many numbers moved in those days (``moved_numbers``),
    the cards What changed's "Moved your numbers" group holds. Each listed
    event's ``moved`` says whether an explanation named it, or it fits the
    overall move by timing.

    The events read is cached by the window's hours for SUMMARY_CACHE_S, or
    for less when it left a part of a lane unchecked (``_kept_s``);
    ``seen_at`` and ``include_events`` apply after. Which listed events moved
    a number is read only with ``include_events`` (``_listed_moved``): the
    counts do not use it. A read out of budget, or no analytics cluster at
    all, raises as ``events.collect`` does."""
    start, end = _utc(start), _utc(end)
    if start is None or end is None:
        raise ValueError("A window needs a start and an end.")
    now = lanes.utc(now) if now is not None else datetime.now(UTC)
    key = f"why-changes:v4:{project.pk}:{_iso(_hour_floor(start))}:{_iso(_hour_floor(end))}"
    week = cache.get(key)
    if not isinstance(week, dict):
        read = events.collect(project, start, end)
        if _unread_lanes(read):
            # A lane that could not be read would make the count too low: it
            # answers as a read out of budget, and nothing is cached.
            raise ReadDeadlineExceeded("A change lane could not be read.")
        week = {
            "events": _listed(read.get("events") or [], start, end),
            "unchecked": list(read.get("unchecked") or []),
        }
        left_out = _Read(tuple(week["unchecked"]), (), end - start)
        cache.set(key, week, _kept_s(project, left_out, SUMMARY_CACHE_S, now))
    listed, unchecked = week["events"], week["unchecked"]
    # Read apart from the cached events, so a run that just finished counts.
    runs = _finished_runs(project, start)
    behind = _behind(runs, start)
    standing = [row for row in runs if str(row["id"]) not in behind]
    counted = _changes_that_moved(standing, listed)
    changes = len(counted)
    # The numbers that moved in the same days.
    moved_count = _numbers_moved(runs, start)
    seen = _utc(seen_at)
    fresh = counted
    if seen is not None:
        # What the visit could show: the changes landed by then that a run
        # finished by then named. A run that does not say when is one of them.
        finished = [(_utc(row["snapshot_at"]), row) for row in runs]
        told = [row for at, row in finished if at is None or at <= seen]
        known = {event["id"] for event in _changes_that_moved(told, listed)}
        landed = [(_utc(event["at"]), event) for event in counted]
        fresh = [
            event
            for at, event in landed
            if event["id"] not in known or (at is not None and at > seen)
        ]
    text = f"{changes} change" if changes == 1 else f"{changes} changes"
    tooltip = f"{text} moved a number · {len(listed)} detected"
    if unchecked:
        tooltip += f" · {' and '.join(unchecked)} changes not checked"
    summary: dict = {
        "changes": changes,
        "moved": moved_count,
        "new_since_last_visit": len(fresh),
        "text": text,
        "tooltip": tooltip,
        "unchecked": unchecked,
    }
    # Every change detected, from the same kept read, the ones counted among
    # them.
    newest = sorted(listed, key=lambda event: event["at"], reverse=True)
    summary["events"] = newest[:MAX_EVENTS_LISTED]
    if include_events:
        moved = _listed_moved(project, start, end, listed, now, key)
        summary["events"] = [
            {
                **event,
                "moved": event["id"] in moved,
                "explanation_id": moved.get(event["id"]),
            }
            for event in summary["events"]
        ]
    return summary


# ─── eval_changes (Explore evals) ────────────────────────────────────────────
def eval_changes(project, config_ids: list[str], window) -> dict[str, dict]:
    """{config id: {"label": "Tone v4", "at", "event_id"}}: the newest
    definition change of each eval in the window, from the eval lane. {}
    when the lane can't be read. Never calls a model."""
    wanted = {str(config_id) for config_id in config_ids or [] if config_id}
    if not wanted:
        return {}
    start, end = _utc(window[0]), _utc(window[1])
    if start is None or end is None or end <= start:
        return {}
    try:
        found = events.collect(project, start, end, kinds={"eval"}).get("events") or []
    except events.NotConnected:
        return {}
    except Exception as exc:
        if not is_clickhouse_api_read_unavailable_error(exc):
            raise
        logger.info("why_eval_changes_unavailable", project_id=str(project.pk))
        return {}
    newest: dict[str, dict] = {}
    for event in found:
        diff = event.get("diff") if isinstance(event.get("diff"), dict) else {}
        config_id = str(diff.get("config_id") or "")
        at = _utc(event.get("at"))
        if config_id not in wanted or at is None or not event.get("id"):
            continue
        held = newest.get(config_id)
        if held is None or at > held["at"]:
            newest[config_id] = {
                "label": str(event.get("label") or ""),
                "at": at,
                "event_id": str(event["id"]),
            }
    return newest
