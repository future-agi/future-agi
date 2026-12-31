"""Explore view ``moved`` (E19, F152-F155): what moved the number, as steps.

One step per topic, from the compare window's number to this window's. Each
step splits into the part where the agent got better or worse on that topic
(``rate``) and the part where more or fewer people asked about it
(``volume``). The steps add up exactly to end minus start, before and after
rounding (largest remainder).

Modes (``extra.mode``):
- ``compare``: from the compare window to this one.
- ``pull``: Compare is None, so each step is how far one topic pulls the
  number from the project average (the steps add up to 0). On a topic page,
  from the project average to this topic, one step per sub-topic.
- ``count``: on a falls-short topic's page, the sessions that hit the
  problem, one step per sub-topic.

Units are pinned: for ``pct`` measures, steps and parts are in points with
one decimal, while anchors and ``answer.value`` stay fractions (3 decimals).
Other measures use their own unit throughout. ``extra.step_unit`` says which.

A topic weighs as many sessions as have a reading of the measure (a vote, an
eval's result, a cost), not all it has: the numbers at both ends are then the
ones the Topics list and the topic's page show for the same sessions.
``extra.measured`` counts them, beside ``extra.sessions``.

Every fact and assignment read goes through ``tracer.services.topics.store``
(C1). The DB reads sit in small functions (``load_config``, ``load_topic``,
``gather_rows``, ``project_value``) so the maths can be tested without them.
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import re
from collections.abc import Callable
from typing import Any, cast

import structlog
from django.core.cache import cache
from django.db.models import Count

from tracer.models.topics import Topic, TopicConfig
from tracer.serializers.topics import BUILTIN_LENSES
from tracer.services.topics import (
    analytics,
    first_seen,
    freshness,
    growth,
    hour_counts,
    measures,
    pg_memory,
    scope,
    store,
)
from tracer.services.topics.explore import data_stamp
from tracer.services.topics.measures import one_votes_measure

logger = structlog.get_logger(__name__)

# A step under half a point (pct measures) folds into Others.
FOLD_POINTS = 0.005
# Named steps at most; topic items at most (named plus folded children).
CAP = 6
CAP_ALL = 40
# Sub-topics named when counting how often a falls-short topic happens.
COUNT_CAP = 4
# Percentiles don't add up over topics, so they can't be split into steps.
NON_ADDITIVE = {"latency_p50", "latency_p95"}
CACHE_S = 120

TITLE = "What moved this week"
PULL_TITLE = "What pulls the number"
OFF_STATES = ("off", "previewing")
BRIDGE = "insights_report"
SHORT = "short"
WANT = "want"

BRIDGE_NOTE = "A report has no last week to compare with"
OFF_NOTE = "Turn on Topics to see this"
NO_BEFORE_NOTE = "Nothing last week to compare with"
# What the note names when the compare is not last week.
NO_BEFORE_WORDS = {"prev30": "in the previous 30 days"}
FILTER_NOTE = "With this filter there is no before to compare"
NO_SUBTOPICS_NOTE = "This topic has no sub-topics yet"
GONE_NOTE = "This topic is no longer here"
PROJECT_AVERAGE = "Project average"
THIS_TOPIC = "This topic"
# The sessions in none of Where AI falls short's topics: most had no problem,
# the others fell short in a way none of the topics is.
NO_PROBLEM = "No problem, or in no topic"
# Those of How users feel, whose rows show with What users want off: most
# showed no feeling.
NO_FEELING = "Showed no feeling, or in no topic"
OTHER = "Other"
# The row key of the shortfalls that fit no topic yet.
UNSORTED = "__other__"
# A day's start step when the compare window has no label of its own: the
# same day a week before, as analytics.compare_window names it. Previous 30
# days is the 30 days before the window, whatever its length.
DAY_BEFORE = {"prev7": "Same day last week"}


def no_before_note(compare: str, cw: dict | None) -> str:
    """The note when there is nothing to compare with, naming the compare:
    last week, in the previous 30 days, or before the release."""
    marker = (cw or {}).get("marker") or {}
    if str(compare).startswith("release:") and marker.get("name"):
        return f"Nothing before {marker['name']} to compare with"
    words = NO_BEFORE_WORDS.get(compare)
    return f"Nothing {words} to compare with" if words else NO_BEFORE_NOTE


# The unit a step is printed in, per measure unit, and its decimals.
STEP_UNIT = {"pct": "points", "usd": "usd", "ms": "ms", "score": "score"}
DECIMALS = {"points": 1, "usd": 4, "ms": 0, "score": 2, "count": 0}

MEASURE_LABELS = {
    "resolution_rate": "Resolution rate",
    "ended_badly": "Ended badly",
    "escalation_rate": "Escalation rate",
    "unresolved_rate": "Unresolved rate",
    "error_share": "Error share",
    "cost_per_session": "Cost per session",
    "latency_p50": "Latency p50",
    "latency_p95": "Latency p95",
    "sentiment_avg": "Sentiment",
    "thumbs_down_rate": "Thumbs-down rate",
    "signal_reasked": "Re-asked",
    "signal_corrected": "Corrected the agent",
    "signal_left_mid": "Left mid-way",
    "signal_asked_human": "Asked for a person",
    "frustrated_share": "Frustrated",
    "satisfied_share": "Satisfied",
    "confused_share": "Confused",
}

# Marks a prior window that can't be scoped by the hub filters.
_NO_PRIOR = object()


# --------------------------------------------------------------------------
# Small shared helpers (fixfirst and hurt import these)
# --------------------------------------------------------------------------


def default_measure(row_lens: str) -> str:
    return "ended_badly" if row_lens == SHORT else "resolution_rate"


def rows_lens(lens: str | None) -> str:
    """Falls-short keeps its own rows; every other grouping shows what users
    want (explore.js:343)."""
    return SHORT if lens == SHORT else WANT


def lens_name(config, lens_id: str) -> str:
    if lens_id in BUILTIN_LENSES:
        return BUILTIN_LENSES[lens_id]
    for entry in getattr(config, "lenses", None) or []:
        if isinstance(entry, dict) and entry.get("id") == lens_id:
            return str(entry.get("name") or lens_id)
    return lens_id


def lens_enabled(config, lens_id: str) -> bool:
    """A lens is on unless its config entry says ``enabled: false``; a bare
    string entry is on (F264)."""
    for entry in getattr(config, "lenses", None) or []:
        if isinstance(entry, dict) and entry.get("id") == lens_id:
            return entry.get("enabled", True) is not False
    return True


def unit_words(project, config) -> tuple[str, str]:
    """Calls for voice projects, runs for other trace projects, else
    sessions (C2)."""
    if getattr(project, "source", None) == "simulator":
        return "call", "calls"
    if (getattr(config, "unit", None) or "sessions") == "traces":
        return "run", "runs"
    return "session", "sessions"


def humanise(text: str) -> str:
    words = str(text or "").replace("_", " ").strip()
    return words[:1].upper() + words[1:] if words else ""


def round_to(value: float | None, decimals: int) -> float | int | None:
    """Rounds half up, as the UI's Math.round does (Python's round() rounds
    halves to even). Whole numbers come back as ints."""
    if value is None:
        return None
    if decimals == 0:
        return math.floor(value + 0.5)
    scale: float = 10**decimals
    return math.floor(value * scale + 0.5) / scale


def measure_meta(project, row_lens: str, measure_id: str) -> dict | None:
    """{id, label, unit, higher_is_better} from the measure catalog (E08),
    else from the measure table; None for an unknown measure."""
    try:
        catalog = measures.catalog(project, row_lens) or {}
    except (ValueError, LookupError):
        catalog = {}
    for group in catalog.get("groups") or []:
        for item in group.get("items") or []:
            if item.get("id") == measure_id:
                return {
                    "id": measure_id,
                    "label": str(item.get("label") or measure_id),
                    "unit": item.get("unit") or "pct",
                    "higher_is_better": item.get("higher_is_better", True) is not False,
                }
    try:
        unit = measures.unit_of(measure_id)
        hib = measures.higher_is_better(measure_id)
    except (ValueError, LookupError):
        return None
    return {
        "id": measure_id,
        "label": MEASURE_LABELS.get(measure_id) or humanise(measure_id),
        "unit": unit or "pct",
        "higher_is_better": bool(hib),
    }


def compare_errors() -> tuple:
    err = getattr(analytics, "CompareError", None)
    extra = (err,) if isinstance(err, type) and issubclass(err, Exception) else ()
    return (ValueError, LookupError, *extra)


def cache_key(prefix: str, project, **parts) -> str:
    unit_ids = parts.pop("unit_ids", None)
    digest = (
        None
        if unit_ids is None
        else hashlib.sha1(
            "\n".join(sorted(str(u) for u in unit_ids)).encode()
        ).hexdigest()
    )
    payload = json.dumps(
        {"project": str(project.id), "unit_ids": digest, **parts},
        sort_keys=True,
        default=str,
    )
    return f"{prefix}:{hashlib.sha1(payload.encode()).hexdigest()}"


def envelope(**fields) -> dict:
    out: dict[str, Any] = {
        "answer": {"text": "", "value": None, "tone": "neutral"},
        "title": TITLE,
        "scope_tag": "",
        "state": "ok",
        "note": None,
        "items": [],
        "extra": {},
    }
    out.update(fields)
    return out


# --------------------------------------------------------------------------
# DB reads
# --------------------------------------------------------------------------


def load_config(project):
    return TopicConfig.objects.filter(project=project).first()


def load_topic(project, topic_id: str):
    topic = Topic.objects.filter(project=project, id=topic_id).first()
    if topic is not None and topic.status == "merged":
        topic = store.resolve_topic(topic)
    return topic


def load_seen(project, row_lens: str, topic_ids) -> first_seen.Seen:
    return first_seen.read(project, row_lens, topic_ids)


def all_units(project, unit: str, window, unit_ids) -> int:
    """How many units the window holds, in a topic or not."""
    return int(analytics.unit_counts(project, unit, window, unit_ids)["_units"] or 0)


def project_value(project, config, window, unit_ids, measure_id) -> float | None:
    unit = getattr(config, "unit", None) or "sessions"
    facts = store.facts(project, unit=unit, window=window, unit_ids=unit_ids)
    measure = measures.resolve_thumbs(measures.parse_id(measure_id), facts)
    if measure is None:
        return None
    value = measures.value(measure, analytics.holding(facts, project, measure, window))
    return None if value is None else float(value)


def _row(key, n, value, measured, info, *, row_lens: str, sub: bool) -> dict:
    if key in (None, UNSORTED):
        unsorted = (
            {SHORT: NO_PROBLEM, "feel": NO_FEELING}.get(row_lens)
            if key is None
            else None
        )
        nothing = None if sub else unsorted
        return {
            "key": key,
            "topic_id": None,
            "name": nothing or OTHER,
            "n": n,
            "v": value,
            "measured": measured,
            "hidden": False,
            "sorting": False,
            "expected_handoff": False,
            "np": nothing is not None,
            "is_other": nothing is None,
        }
    info = info or {}
    status = info.get("status") or "active"
    progress = info.get("sort_progress") or {}
    return {
        "key": key,
        "topic_id": key,
        "name": info.get("name") or "Topic",
        "n": n,
        "v": value,
        "measured": measured,
        "hidden": status == "hidden",
        "sorting": status == "candidate"
        and bool(progress.get("started_at"))
        and not progress.get("finished_at"),
        "expected_handoff": bool(info.get("expected_handoff")),
        "np": False,
        "is_other": False,
    }


def _value_reader(
    project, unit, window, asg, field, measure_id, groups
) -> Callable[[list], tuple[float | None, int]]:
    """``value(raws)``: the measure over the facts of the units ``asg`` sorts
    into some raw topics (or sub-topics, by ``field``; None is none), of one
    unit kind, and how many of them have a reading of it. A rate the units
    add up to is summed off their counts (``groups``); any other measure is
    read for every topic at once."""
    facts = store.facts(project, unit=unit, window=window)
    measure = measures.resolve_thumbs(measures.parse_id(measure_id), facts)
    if measure is None:
        return lambda raws: (None, 0)
    mine: dict[str | None, dict] = {}
    for row in groups or []:
        if row["unit"] == unit:
            raw = None if row[field] is None else str(row[field])
            added = {k: v for k, v in row.items() if k not in hour_counts.GROUP_KEYS}
            mine[raw] = hour_counts.added(mine.get(raw, {}), added)

    @functools.cache
    def units():
        scoped = store.with_fact_scope(asg, project, window).filter(fact__unit=unit)
        return analytics.holding(scoped, project, measure, window)

    @functools.cache
    def read() -> dict[str | None, dict]:
        grouped = units().order_by().values(field)
        with pg_memory.roomy(grouped.db):
            return {
                None if row[field] is None else str(row[field]): row
                for row in grouped.annotate(**measures.aggregates(measure, "fact__"))
            }

    def value(raws: list) -> tuple[float | None, int]:
        if groups is not None:
            row: dict = {}
            for raw in raws:
                row = hour_counts.added(row, mine.get(raw, {}))
            held, found, over = analytics.group_value(measure, row)
            if held:
                return found, over
        if len(raws) == 1:
            row = read().get(raws[0], {})
        elif measures.kind_of(measure) == measures.RATE:
            rows = [read().get(raw, {}) for raw in raws]
            row = {part: sum(r.get(part) or 0 for r in rows) for part in ("m_k", "m_n")}
        else:
            # A mean of several topics is no mean of theirs: read over them all.
            both = units().filter(**{f"{field}__in": raws})
            row = both.order_by().aggregate(**measures.aggregates(measure, "fact__"))
        return measures.from_aggregates(measure, row), measures.readings(measure, row)

    return value


def _measure_subset(
    project, unit, window, members, measure_id
) -> tuple[float | None, int]:
    """Measure value and measured count over an explicit assignment subset."""
    facts = store.facts(project, unit=unit, window=window)
    measure = measures.resolve_thumbs(measures.parse_id(measure_id), facts)
    if measure is None:
        return None, 0
    scoped = store.with_fact_scope(members, project, window).filter(fact__unit=unit)
    held = analytics.holding(scoped, project, measure, window)
    row = held.order_by().aggregate(**measures.aggregates(measure, "fact__"))
    return measures.from_aggregates(measure, row), measures.readings(measure, row)


def gather_rows(
    project, config, row_lens, window, unit_ids, measure_id, topic_id=None
) -> list[dict]:
    """One row per topic of the lens (or per sub-topic of ``topic_id``) with
    its units ``n``, its measure ``v`` in the window and how many of the units
    have a reading of it (``measured``). Merged topics count under the topic they
    went into. The units and a rate they add up to are
    summed from the hour counts (``analytics.topic_groups``), where those
    hold the window and no hub filter narrows it; else from the units, and
    any other measure, in one grouped read each (``_value_reader``)."""
    unit = getattr(config, "unit", None) or "sessions"
    field = "sub_topic_id" if topic_id else "topic_id"
    kept = {
        "window": window,
        "topic_ids": [topic_id] if topic_id else None,
        "include_other": not topic_id,
    }
    asg = store.assignments(project, row_lens, unit_ids=unit_ids, **kept)
    groups = None
    if unit_ids is None:
        groups = analytics.topic_groups(project, row_lens, **kept)
    counted = groups
    if counted is None:
        counted = asg.order_by().values(field).annotate(n=Count("id"))
    counts: dict[str | None, int] = {}
    for row in counted:
        raw = None if row[field] is None else str(row[field])
        counts[raw] = counts.get(raw, 0) + row["n"]
    if not counts:
        return []
    ids = [key for key in counts if key is not None]
    fields = ("id", "name", "status", "expected_handoff", "sort_progress")
    info = {
        str(t["id"]): t
        for t in Topic.objects.filter(project=project, id__in=ids).values(*fields)
    }
    alias = {}
    merged = [key for key, t in info.items() if t.get("status") == "merged"]
    if merged:
        for topic in Topic.objects.filter(project=project, id__in=merged):
            target = store.resolve_topic(topic)
            alias[str(topic.id)] = str(target.id)
        missing = [t for t in set(alias.values()) if t not in info]
        for t in Topic.objects.filter(project=project, id__in=missing).values(*fields):
            info[str(t["id"])] = t
    topics: dict = {}
    # In one order whichever read counted them, as steps of one size keep it.
    for raw, n in sorted(counts.items(), key=lambda item: str(item[0])):
        key = None if raw is None else alias.get(raw, raw)
        group = topics.setdefault(key, {"raw": [], "n": 0})
        group["raw"].append(raw)
        group["n"] += n
    value_of = _value_reader(project, unit, window, asg, field, measure_id, groups)
    rows = []
    for key, group in topics.items():
        if key is None and row_lens == SHORT and not topic_id:
            # A shortfall that fits no topic yet is a problem all the same:
            # it is never counted as "No problem found".
            members = asg.filter(**{f"{field}__isnull": True})
            broken = members.filter(
                fact__lens_readings__short__answer__isnull=False
            ).exclude(measures.no_problem_q("fact__"))
            unsorted = broken.count()
            if unsorted:
                n = group["n"] - unsorted
                b_val, b_measured = _measure_subset(
                    project, unit, window, broken, measure_id
                )
                rows.append(
                    _row(
                        UNSORTED,
                        unsorted,
                        None if b_val is None else float(b_val),
                        b_measured,
                        None,
                        row_lens=row_lens,
                        sub=False,
                    )
                )
                if n > 0:
                    clean = members.exclude(id__in=broken.values("id"))
                    c_val, c_measured = _measure_subset(
                        project, unit, window, clean, measure_id
                    )
                    rows.append(
                        _row(
                            None,
                            n,
                            None if c_val is None else float(c_val),
                            c_measured,
                            None,
                            row_lens=row_lens,
                            sub=False,
                        )
                    )
                continue
        value, measured = value_of(group["raw"])
        rows.append(
            _row(
                key,
                group["n"],
                None if value is None else float(value),
                measured,
                info.get(key) if key is not None else None,
                row_lens=row_lens,
                sub=bool(topic_id),
            )
        )
    return rows


# --------------------------------------------------------------------------
# The maths (pure)
# --------------------------------------------------------------------------


def _live(rows: list[dict]) -> tuple[list[dict], int]:
    """Rows with a measure, and the units with a reading of it: a row weighs
    as many as it has."""
    live = [r for r in rows if r.get("v") is not None and r.get("measured")]
    return live, sum(r["measured"] for r in live)


def _step(row, d, *, rate, volume, is_new, w, w2, now, before) -> dict:
    return {
        **row,
        "d": d,
        "rate": rate,
        "volume": volume,
        "is_new": is_new,
        "w": w,
        "w2": w2,
        "now": now,
        "before": before,
    }


def decompose(now: list[dict], prev: list[dict]) -> dict | None:
    """Steps from last week's number V' to this week's V (explore.js:480-525).

    Continuing topic: worse = w(v - v'), mix = (w - w')(v' - V').
    New topic: worse = w(v - V'), mix = 0.
    A topic gone this week keeps its mix step, (0 - w')(v' - V').
    The steps sum to V - V'. None when last week has no continuing rows.
    """
    live, total = _live(now)
    cont, prior_total = _live(prev)
    if not total or not prior_total:
        return None
    end = sum(r["measured"] / total * r["v"] for r in live)
    start = sum(p["measured"] / prior_total * p["v"] for p in cont)
    before = {p["key"]: p for p in cont}
    steps = []
    for r in live:
        w = r["measured"] / total
        p = before.get(r["key"])
        if p is not None:
            w2 = p["measured"] / prior_total
            worse = w * (r["v"] - p["v"])
            mix = (w - w2) * (p["v"] - start)
            steps.append(
                _step(
                    r,
                    worse + mix,
                    rate=worse,
                    volume=mix,
                    is_new=False,
                    w=w,
                    w2=w2,
                    now=r["v"],
                    before=p["v"],
                )
            )
        else:
            worse = w * (r["v"] - start)
            steps.append(
                _step(
                    r,
                    worse,
                    rate=worse,
                    volume=0.0,
                    is_new=True,
                    w=w,
                    w2=0.0,
                    now=r["v"],
                    before=None,
                )
            )
    live_keys = {r["key"] for r in live}
    for p in cont:
        if p["key"] in live_keys:
            continue
        w2 = p["measured"] / prior_total
        mix = -w2 * (p["v"] - start)
        gone = {**p, "n": 0}
        steps.append(
            _step(
                gone,
                mix,
                rate=0.0,
                volume=mix,
                is_new=False,
                w=0.0,
                w2=w2,
                now=None,
                before=p["v"],
            )
        )
    return {"start": start, "end": end, "steps": steps}


def pull(now: list[dict]) -> dict | None:
    """How far each topic pulls the number from the average V: w(v - V).
    The steps sum to 0, so start and end are both V (explore.js:493-495)."""
    live, total = _live(now)
    if not total:
        return None
    average = sum(r["measured"] / total * r["v"] for r in live)
    steps = []
    for r in live:
        w = r["measured"] / total
        d = w * (r["v"] - average)
        steps.append(
            _step(
                r,
                d,
                rate=d,
                volume=0.0,
                is_new=False,
                w=w,
                w2=None,
                now=r["v"],
                before=None,
            )
        )
    return {"start": average, "end": average, "steps": steps}


def topic_pull(rows: list[dict], base: float | None) -> dict | None:
    """From the project average to a topic, one step per sub-topic:
    w_s(v_s - base). The steps sum to the topic's value minus the average."""
    live, total = _live(rows)
    if not total or base is None:
        return None
    end = sum(r["measured"] / total * r["v"] for r in live)
    steps = []
    for r in live:
        w = r["measured"] / total
        d = w * (r["v"] - base)
        steps.append(
            _step(
                r,
                d,
                rate=d,
                volume=0.0,
                is_new=False,
                w=w,
                w2=None,
                now=r["v"],
                before=None,
            )
        )
    return {"start": base, "end": end, "steps": steps}


def count_steps(now: list[dict], prev: list[dict]) -> dict:
    """Sessions that hit the problem, last week to this week, one step per
    sub-topic: n - n'. Integers, so the steps sum exactly (F090)."""
    now_by = {r["key"]: r for r in now}
    prev_by = {p["key"]: p for p in prev}
    start = sum(p.get("n") or 0 for p in prev)
    end = sum(r.get("n") or 0 for r in now)
    keys = list(now_by) + [k for k in prev_by if k not in now_by]
    steps = []
    for key in keys:
        n = (now_by.get(key) or {}).get("n") or 0
        pn = (prev_by.get(key) or {}).get("n") or 0
        row = {**(now_by.get(key) or prev_by[key]), "n": n}
        d = n - pn
        steps.append(
            _step(
                row,
                d,
                rate=d,
                volume=0,
                is_new=pn == 0,
                w=n / end if end else 0.0,
                w2=pn / start if start else 0.0,
                now=n,
                before=pn,
            )
        )
    return {"start": start, "end": end, "steps": steps}


def _nameable(step: dict) -> bool:
    return not (step.get("hidden") or step.get("is_other") or step.get("sorting"))


def fold(
    steps: list[dict], delta: float, *, pct: bool, cap: int = CAP, every: bool = False
):
    """Splits steps into (named, listed, unlisted) (explore.js:526-536).

    Named: the biggest steps by |d|, at least the threshold (half a point for
    pct, else 3% of the change), at most ``cap``; hidden topics, the Other
    pool and topics still sorting are never named. ``every`` names the
    biggest ``cap`` whatever their size, as the how-often view does
    (explore.js t3Freq). Listed: the other topic steps, sent as items so
    the card can unfold them (all items stay within CAP_ALL). Unlisted:
    what the Others step holds without an item.
    """
    threshold = FOLD_POINTS if pct else abs(delta) * 0.03
    named: list[dict] = []
    rest: list[dict] = []
    for step in sorted(steps, key=lambda s: -abs(s["d"])):
        if (
            _nameable(step)
            and len(named) < cap
            and (every or (abs(step["d"]) >= threshold and step["d"] != 0))
        ):
            named.append(step)
        else:
            rest.append(step)
    room = max(0, CAP_ALL - len(named))
    listed = [s for s in rest if _nameable(s) and s.get("topic_id")][:room]
    listed_ids = {id(s) for s in listed}
    unlisted = [s for s in rest if id(s) not in listed_ids]
    return named, listed, unlisted


def round_steps(values: list[float], start: float, end: float, decimals: int):
    """Rounds the steps so the printed steps add up to the printed end minus
    the printed start (largest remainder, explore.js:539-552). When the
    residual is larger than the number of steps it wraps round again."""
    scale = 10**decimals
    units = [math.floor(v * scale + 0.5) for v in values]
    target = math.floor(end * scale + 0.5) - math.floor(start * scale + 0.5)
    resid = target - sum(units)
    if values and resid:
        order = sorted(
            range(len(values)),
            key=lambda i: values[i] * scale - units[i],
            reverse=resid > 0,
        )
        nudge = 1 if resid > 0 else -1
        for k in range(abs(resid)):
            units[order[k % len(order)]] += nudge
    return [u / scale if decimals else u for u in units]


def _delta_text(d: float, unit: str) -> str:
    arrow = "↓" if d < 0 else "↑"
    a = abs(d)
    if unit == "pct":
        text = f"{a * 100:.1f}"
    elif unit == "usd":
        text = f"${a:.3f}" if a < 0.1 else f"${a:.2f}"
    elif unit == "ms":
        text = f"{round(a)} ms" if a < 1000 else f"{a / 1000:.1f} s"
    elif unit == "count":
        text = f"{round(a):,}"
    else:
        text = f"{a:.1f}"
    if text.endswith(".0"):
        text = text[:-2]
    return f"{arrow}{text}"


def _words(text: str) -> int:
    return len(text.split())


def answer_for(
    mode: str,
    steps: list[dict],
    start,
    end,
    *,
    label: str,
    unit: str,
    hib: bool,
    unit_many: str = "sessions",
    whole: bool = True,
    volume: str = growth.STEADY,
    all_words: str = "",
) -> dict:
    """The one-line answer (explore.js:718-737). ``steps`` are the named
    step items; ``start`` and ``end`` are the anchors in their item units.
    For the units counted: ``whole``, whether more than before are growth
    (``first_seen.Seen.tells_growth``), else the two counts are named alone;
    ``volume``, whether the topic grew or is fading (``growth.kind``), which
    gives the tone; ``all_words``, what all units did meanwhile."""
    named = sorted(
        [s for s in steps if not s.get("np")], key=lambda s: -abs(s["value"])
    )
    if mode == "pull":
        # A topic where handing over is expected pulls the average down by
        # design: it is drawn, but never named as what pulls it.
        worse = [
            s
            for s in named
            if (s["value"] < 0 if hib else s["value"] > 0)
            and not s.get("expected_handoff")
        ]
        if worse:
            names = ", ".join(s["name"] for s in worse[:2])
            text = f"Pulled {'down' if hib else 'up'} most by {names}"
        else:
            text = "No topic far from average"
        return {"text": text, "value": None, "tone": "neutral"}

    d = (end or 0) - (start or 0)
    if mode == "count":
        up = d >= 0
        top = max(named, key=lambda s: s["value"] if up else -s["value"], default=None)
        text = f"{start:,} → {end:,} {unit_many}"
        if d > 0 and not whole:
            return {"text": text, "value": d, "tone": "neutral"}
        if start:
            change = round(d / start * 100)
            words = f"{'+' if change >= 0 else '−'}{abs(change)}%"
            text += f" ({words}, {all_words})" if all_words else f" ({words})"
        if top is not None and (top["value"] > 0 if up else top["value"] < 0):
            text += f" · most from {top['name']}"
        tone = "neutral"
        if d > 0 and volume == growth.GROWN:
            tone = "bad"
        elif d < 0 and volume == growth.FADING:
            tone = "good"
        return {"text": text, "value": d, "tone": tone}

    noun = re.sub(r"\s+rate$", "", label, flags=re.IGNORECASE)
    # Only a topic that moved the number the way it went is named beside it:
    # one that went the other way held it back.
    drove = [s for s in named if d * s["value"] > 0]
    t1 = drove[0]["name"] if drove else None
    t2 = drove[1]["name"] if len(drove) > 1 else None
    if t1 and t2 and _words(f"{noun} {t1} {t2}") > 8:
        t2 = None
    if d == 0:
        return {"text": f"{noun} · no change", "value": 0.0, "tone": "neutral"}
    glyph = _delta_text(d, unit)
    if unit == "pct" and abs(d) * 100 < 1.5:
        text = f"{noun} {glyph} · barely moved" + (f" · {t1}" if t1 else "")
    elif t1:
        text = f"{noun} {glyph} · {t1}" + (f" + {t2}" if t2 else "")
    else:
        text = f"{noun} {glyph}"
    tone = "bad" if (d < 0) == bool(hib) else "good"
    if unit != "pct":
        # Nothing tests a change of money, time or a score.
        tone = "neutral"
    return {"text": text, "value": round(d, 6), "tone": tone}


def labels_for(compare: str, cw: dict | None, window) -> tuple[str, str, str]:
    """(start label, end label, title) for the compare mode and window
    (analytics.compare_window): on prev7 a day is set against one day ("Same
    day last week"), never a week; prev30 is the 30 days before the window
    ("Last 30 days", explore.js:658), or the span before a longer one."""
    cw = cw or {}
    days = (window[1] - window[0]).total_seconds() / 86400
    if compare in DAY_BEFORE and days <= 1:
        start = cw.get("label") or DAY_BEFORE[compare]
    elif compare == "prev7":
        start = "Last week" if days <= 8 else (cw.get("label") or "Previous 7 days")
    elif compare == "prev30":
        start = "Last 30 days" if days <= 31 else (cw.get("label") or "Last 30 days")
    elif str(compare).startswith("release:"):
        marker = cw.get("marker") or {}
        start = (
            f"Before {marker['name']}"
            if marker.get("name")
            else (cw.get("label") or "Before")
        )
    else:
        start = cw.get("label") or "Before"
    if days <= 1:
        return start, "Today", "What moved today"
    if days <= 8:
        return start, "This week", TITLE
    return start, "This period", "What moved"


# --------------------------------------------------------------------------
# Items
# --------------------------------------------------------------------------


def _display(value, pct: bool):
    return None if value is None else (value * 100 if pct else value)


def _topic_item(step: dict, value: float | None, *, pct: bool, decimals: int) -> dict:
    item: dict[str, Any] = {
        "kind": "topic",
        "topic_id": step.get("topic_id"),
        "name": step.get("name"),
        "value": value,
        "parts": {
            "rate": round_to(_display(step["rate"], pct), decimals),
            "volume": round_to(_display(step["volume"], pct), decimals),
        },
        "is_new": bool(step.get("is_new")),
        "children": [],
        "why": None,
        "share": round_to(step.get("w"), 4),
        "prev_share": round_to(step.get("w2"), 4),
        "now": round_to(step.get("now"), 4),
        "before": round_to(step.get("before"), 4),
        "np": bool(step.get("np")),
        "expected_handoff": bool(step.get("expected_handoff")),
    }
    # A topic gone this week has no sessions; leaving the key out keeps the
    # step when the dispatcher drops filtered-out items (sessions == 0).
    if step.get("n"):
        item["sessions"] = step["n"]
    return item


def assemble(
    res: dict,
    *,
    mode: str,
    pct: bool,
    decimals: int,
    start_label: str,
    end_label: str,
    with_end: bool,
) -> tuple[list[dict], list[dict], dict]:
    """(items, named items, numbers) for a decomposition result. Counting
    how often a falls-short topic happens names its four biggest sub-topics
    and folds the rest into "Everything else (N)" (explore.js t3Freq)."""
    start, end = res["start"], res["end"]
    delta = end - start
    count = mode == "count"
    named, listed, unlisted = (
        fold(res["steps"], delta, pct=pct, cap=COUNT_CAP, every=True)
        if count
        else fold(res["steps"], delta, pct=pct)
    )
    anchor_decimals = 3 if pct else decimals
    a_start = round_to(start, anchor_decimals)
    a_end = round_to(end, anchor_decimals)
    folded = len(listed) + len(unlisted)
    others = delta - sum(s["d"] for s in named)
    raw = [_display(s["d"], pct) for s in named]
    if folded:
        raw.append(_display(others, pct))
    printed = round_steps(raw, _display(a_start, pct), _display(a_end, pct), decimals)

    items: list[dict] = [
        {"kind": "start", "topic_id": None, "name": start_label, "value": a_start}
    ]
    named_items = [
        _topic_item(s, v, pct=pct, decimals=decimals)
        for s, v in zip(named, printed[: len(named)], strict=True)
    ]
    items.extend(named_items)
    items.extend(
        _topic_item(
            s, round_to(_display(s["d"], pct), decimals), pct=pct, decimals=decimals
        )
        for s in listed
    )
    if folded:
        items.append(
            {
                "kind": "others",
                "topic_id": None,
                "name": (
                    f"Everything else ({folded})" if count else f"Others ({folded})"
                ),
                "value": printed[-1],
                "parts": None,
                "is_new": False,
                "children": [s["topic_id"] for s in listed],
                "why": None,
                "unlisted": len(unlisted),
            }
        )
    if with_end:
        items.append(
            {"kind": "end", "topic_id": None, "name": end_label, "value": a_end}
        )
    shown_delta = round_to(_display(a_end, pct) - _display(a_start, pct), decimals)
    numbers = {
        "start": a_start,
        "end": a_end,
        "delta": shown_delta,
        "thr": 0.5 if pct else round_to(abs(delta) * 0.03, decimals),
    }
    return items, named_items, numbers


def attach_why(
    project, row_lens, named_items, *, window, compare, measure_id, unit_ids
):
    """The cause word under the first named steps (compare mode only): the
    explanation behind each topic's change, when one exists (F374)."""
    targets = [
        item for item in named_items if item.get("topic_id") and not item.get("np")
    ][:CAP]
    if not targets:
        return
    try:
        rows = analytics.topic_rows(
            project,
            row_lens,
            window=window,
            compare=compare,
            measure_id=measure_id,
            unit_ids=unit_ids,
            topic_ids=[item["topic_id"] for item in targets],
            with_why=True,
            # Only the rows' changes and links are read here: without their
            # users, their days and the units their shares are of.
            _context={"lean": True, "matched": 0},
        )
    except (ImportError, ValueError, LookupError):
        logger.warning("topics_explore_moved_why_failed", project_id=str(project.id))
        return
    why = {str(row.get("id")): row.get("why") for row in rows or []}
    for item in targets:
        item["why"] = why.get(str(item["topic_id"]))


# --------------------------------------------------------------------------
# compute
# --------------------------------------------------------------------------


def compute(
    project,
    *,
    lens,
    window,
    compare,
    measure_id,
    unit_ids,
    topic_id,
    params,
    source,
) -> dict:
    params = params or {}
    key = cache_key(
        "topics-explore-moved:v2",
        project,
        lens=lens,
        window=[w.isoformat() for w in window],
        compare=compare,
        measure=measure_id,
        unit_ids=unit_ids,
        topic_id=topic_id,
        filters=params.get("filters") or [],
        source=source,
        stamp=data_stamp(project, lens),
    )
    # Explore's own copy of the card is as old as this one, and as short.
    kept = cache.get(key)
    if isinstance(kept, dict) and "value" in kept:
        freshness.note_kept(kept, CACHE_S)
        return cast(dict, kept["value"])
    with freshness.building() as made_of:
        out: dict = _compute(
            project,
            lens=lens,
            window=window,
            compare=compare,
            measure_id=measure_id,
            unit_ids=unit_ids,
            topic_id=topic_id,
            params=params,
            source=source,
        )
    cache.set(key, made_of.entry(value=out), made_of.life(CACHE_S))
    return out


@one_votes_measure
def _compute(
    project, *, lens, window, compare, measure_id, unit_ids, topic_id, params, source
) -> dict:
    if source == BRIDGE:
        return envelope(
            state="cannot_draw",
            note=BRIDGE_NOTE,
            extra={
                "mode": "compare",
                "start": None,
                "end": None,
                "row_lens": rows_lens(lens),
            },
        )
    config = load_config(project)
    if config is None or getattr(config, "status", "off") in OFF_STATES:
        return envelope(state="cannot_draw", note=OFF_NOTE)
    state = "sorting" if config.status == "backfilling" else "ok"

    topic = load_topic(project, topic_id) if topic_id else None
    if topic_id and topic is None:
        return envelope(state="cannot_draw", note=GONE_NOTE)
    if topic is not None:
        row_lens = topic.lens
    else:
        row_lens = rows_lens(lens)
        if row_lens == WANT and lens != WANT and not lens_enabled(config, WANT):
            row_lens = lens
    tid = str(topic.id) if topic is not None else None
    count_mode = tid is not None and row_lens == SHORT

    meta = (
        None
        if measure_id in NON_ADDITIVE
        else measure_meta(project, row_lens, measure_id)
    )
    forced = meta is None
    if forced:
        fallback = default_measure(row_lens)
        meta = measure_meta(project, row_lens, fallback) or {
            "id": fallback,
            "label": MEASURE_LABELS[fallback],
            "unit": "pct",
            "higher_is_better": fallback != "ended_badly",
        }
        forced = measure_id != fallback
    assert meta is not None
    m = meta["id"]
    hib = meta["higher_is_better"]
    scope_tag = f"{lens_name(config, row_lens)} · {meta['label']}"
    if forced:
        scope_tag += " (this grouping)"
    _one, many = unit_words(project, config)
    unit = getattr(config, "unit", None) or "sessions"

    now = gather_rows(project, config, row_lens, window, unit_ids, m, topic_id=tid)
    note = None
    cw = None
    prev = None
    whole, volume, meanwhile = True, growth.STEADY, ""
    if compare != "none":
        try:
            cw = analytics.compare_window(project, window, compare)
        except compare_errors():
            cw = None
            note = no_before_note(compare, None)
        if cw and cw.get("start") and cw.get("end"):
            prior_window = (cw["start"], cw["end"])
            # None, a set of unit ids, or the _NO_PRIOR marker.
            prior_ids: object
            if unit_ids is None:
                prior_ids = None
            elif params.get("filters"):
                try:
                    prior_ids = scope.matching_unit_ids(
                        str(project.id), unit, params["filters"], prior_window
                    )
                except (ValueError, TimeoutError) as exc:
                    # The filters can't be read for last week (ScopeUnavailable).
                    logger.warning(
                        "topics_explore_moved_prior_scope_failed",
                        project_id=str(project.id),
                    )
                    freshness.note_unread(exc)
                    prior_ids = _NO_PRIOR
                    note = FILTER_NOTE
            else:
                prior_ids = _NO_PRIOR
                note = FILTER_NOTE
            if prior_ids is not _NO_PRIOR:
                prev = gather_rows(
                    project, config, row_lens, prior_window, prior_ids, m, topic_id=tid
                )

    start_label, end_label, title = labels_for(compare, cw, window)
    if tid is not None and not any(
        r.get("key") is not None for r in [*now, *(prev or [])]
    ):
        return envelope(
            state="weak", note=NO_SUBTOPICS_NOTE, title=title, scope_tag=scope_tag
        )

    if count_mode:
        if prev is None:
            return envelope(
                state="weak",
                note=note or no_before_note(compare, cw),
                title=title,
                scope_tag=scope_tag,
            )
        # A compare longer than the window (the 30 days before a week) is
        # counted at the window's length, so the steps compare like for like:
        # by the days of it that hold data, as the page's own count.
        scale = (cw or {}).get("scale") or 1
        if cw and scale < 1:
            cw = analytics._held_scale(project, config, cw, window)
            scale = cw["scale"]
        # Whether the topic grew, as its page says it: against the others.
        whole = load_seen(project, row_lens, [tid]).tells_growth(cw or {})
        units = all_units(project, unit, window, unit_ids)
        units_before = all_units(project, unit, prior_window, prior_ids)
        volume = growth.kind(
            sum(r.get("n") or 0 for r in now),
            sum(p.get("n") or 0 for p in prev),
            units,
            units_before,
            whole=whole,
            scale=scale,
        )
        meanwhile = growth.all_words(
            growth.all_change(units, units_before * scale), many
        )
        if scale != 1:
            prev = [{**p, "n": round((p.get("n") or 0) * scale)} for p in prev]
        res, mode = count_steps(now, prev), "count"
        pct, step_unit, with_end = False, "count", True
    else:
        pct = meta["unit"] == "pct"
        step_unit = STEP_UNIT.get(meta["unit"], "score")
        res = None
        mode = "compare"
        with_end = True
        if tid is not None:
            prior_n = sum(p.get("n") or 0 for p in prev or [])
            if prev is not None and prior_n > 0:
                res = decompose(now, prev)
            if res is None:
                base = project_value(project, config, window, unit_ids, m)
                res = topic_pull(now, base)
                mode = "pull"
                start_label, end_label = PROJECT_AVERAGE, THIS_TOPIC
                if res is not None:
                    below = res["end"] < res["start"]
                    title = f"Why it sits {'below' if below else 'above'} average"
        else:
            if prev is not None:
                res = decompose(now, prev)
                if res is None and note is None:
                    note = no_before_note(compare, cw)
            if res is None:
                res = pull(now)
                mode = "pull"
                with_end = False
                start_label = end_label = PROJECT_AVERAGE
                title = PULL_TITLE
        if res is None:
            return envelope(
                state="weak",
                note=note or f"No {many} in this range",
                title=title,
                scope_tag=scope_tag,
            )

    assert res is not None
    # A step with none before is of a new topic only when that was first seen
    # in the window, as the Topics list says it.
    fresh = [step for step in res["steps"] if step["is_new"]]
    seen = load_seen(project, row_lens, [step["key"] for step in fresh if step["key"]])
    for step in fresh:
        step["is_new"] = seen.new(step["key"], window)
    decimals = DECIMALS[step_unit]
    items, named_items, numbers = assemble(
        res,
        mode=mode,
        pct=pct,
        decimals=decimals,
        start_label=start_label,
        end_label=end_label,
        with_end=with_end,
    )
    if mode == "compare":
        attach_why(
            project,
            row_lens,
            named_items,
            window=window,
            compare=compare,
            measure_id=m,
            unit_ids=unit_ids,
        )
    answer = answer_for(
        mode,
        named_items,
        numbers["start"],
        numbers["end"],
        label=meta["label"],
        unit="count" if count_mode else meta["unit"],
        hib=False if count_mode else hib,
        unit_many=many,
        whole=whole,
        volume=volume,
        all_words=meanwhile,
    )
    compare_range = None
    if cw and mode in ("compare", "count") and cw.get("start") and cw.get("end"):
        compare_range = {
            "start": _iso(cw["start"]),
            "end": _iso(cw["end"]),
        }
    extra = {
        "mode": mode,
        "start": {"label": start_label, "value": numbers["start"]},
        "end": {"label": end_label, "value": numbers["end"]},
        "step_unit": step_unit,
        "thr": numbers["thr"],
        "delta": numbers["delta"],
        "sessions": sum(r.get("n") or 0 for r in now),
        # Those of them with a reading of the measure, which the numbers are
        # over (every one where the steps count sessions).
        "measured": sum(r.get("n" if count_mode else "measured") or 0 for r in now),
        "compare": compare_range,
        "row_lens": row_lens,
        "higher_is_better": False if count_mode else bool(hib),
        "measure": {"id": m, "label": meta["label"], "unit": meta["unit"]},
    }
    return envelope(
        title=title,
        scope_tag=scope_tag,
        answer=answer,
        state=state,
        note=note,
        items=items,
        extra=extra,
    )


def _iso(value) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)
