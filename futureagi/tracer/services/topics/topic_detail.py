"""A live topic's page (E10) and its two reads beyond the contract: one
"Which groups" card for an attribute the person picked (E10b) and the
topic's unit ids for the hand-offs (E10u).

Every read of facts and assignments goes through
``tracer.services.topics.store`` (C1); this module only chains filters and
aggregates on the querysets the store returns, never Python id sets. The
parts other chunks own (analytics, measures, stats, split, release
attribution) are imported lazily through ``_optional``. A missing part, or
one that fails, empties only its own section, so the page still opens.

Delta semantics (E10 ``metrics[]``): a ``pct`` metric's delta is the change
in fraction points (0.61 against 0.92 is -0.31); a count, usd, ms or score
metric's delta is the relative change (value / previous - 1).

Beside the contract's keys the page carries ``compare`` (the window its
changes are measured against, named as the Topics list names it),
``goal`` and ``measure_average`` (the goal the change cards suggest for a
rate, none on the falls-short lens whose cards count, and the measure over
every unit in scope), ``outcome_labels`` (the outcome buckets in the
project's words) and ``series_days`` (the series always spans the 14 days
to the window's end, whatever the window).
"""

from __future__ import annotations

import bisect
import importlib
import math
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any

import structlog
from django.db.models import Avg, Count, FloatField, Q, Sum
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast
from django.utils.dateparse import parse_datetime

from tracer.models.monitor import UserAlertMonitor
from tracer.models.topics import Topic, TopicConfig, TopicStatus
from tracer.serializers.topics import BUILTIN_LENSES
from tracer.services.topics.alerts import status_of as alert_status
from tracer.utils.skill_files_read import (
    RESERVED_KEY_MESSAGE,
    reserved_value_key,
    stored_attribute_value,
)

logger = structlog.get_logger(__name__)

# ─── Rules ───────────────────────────────────────────────────────────────────
SHORT = "short"
WANT = "want"
DID = "did"
ENDED_BADLY = "ended_badly"
RESOLUTION_RATE = "resolution_rate"
OPEN_TOPICS = (TopicStatus.ACTIVE, TopicStatus.CANDIDATE)
ALERT_TYPES = ("topic_measure", "topic_volume", "topic_new")
STORIES = ("silent", "concentrated", "falls_short", "default")

SERIES_DAYS = 14
COMPARE_DAYS = {"prev7": 7, "prev30": 30}
# With no compare, the goal reads the period before as the change cards do:
# the 7 days before a window of up to 8 days, else the 30 days before.
GOAL_WEEK_DAYS = 8
# A rate moves when it changes by 3 points and the change is significant;
# money and time move at 8% on 30 or more units in both windows (topic.js
# 1033-1038). On a falls-short topic, a 15% volume move takes a tone.
RATE_POINTS = 0.03
RELATIVE_MOVE = 0.08
VOLUME_MOVE = 0.15
MIN_N = 30
# A sub-topic is worse at 10 points (rates) or 12% (other measures).
SUB_WORSE_POINTS = 0.10
SUB_WORSE_RELATIVE = 0.12
# Cross lens: a topic of the other lens is "high" at twice its usual share
# and at least 10% of this one.
CROSS_TOP = 4
CROSS_MIN_SHARE = 0.10
# Implicit signals (SPEC.md:92): 5 points above the project is a lift.
SIGNAL_KEYS = ("reasked", "corrected", "left_mid", "asked_human")
SIGNAL_LIFT = 0.05
# Which groups.
MAX_CARDS = 3
TOP_VALUES = 10
HIGH_CARDINALITY = 50
NUMBER_SAMPLE = 50_000
INCIDENCE_RATIO = 2.0
AUTO_SKIP = frozenset({"model", "provider"})
FALLBACK_KEYS = ("prompt_version", "service_version", "environment", "tool_name")
FALLBACK_LABELS = {
    "prompt_version": "Prompt version",
    "service_version": "Service version",
    "environment": "Environment",
    "tool_name": "Tool",
}
OTHER = "__other__"
UNSET = "__unset__"
OTHER_LABEL = "Other"
UNSET_LABEL = "Not set"
UNITS_LIMIT = 5000

OUTCOME_BUCKET = {
    "resolved": "resolved",
    "partially_resolved": "partial",
    "escalated": "escalated",
    "unresolved": "unresolved",
    "abandoned": "unresolved",
    "unclear": "unclear",
}
BUCKETS = ("resolved", "partial", "escalated", "unresolved", "unclear")

# The measures this module can read on its own when measures.py (overview-1)
# is not installed: (label, unit, higher_is_better).
LOCAL_MEASURES = {
    "resolution_rate": ("Resolution rate", "pct", True),
    "ended_badly": ("Ended badly", "pct", False),
    "escalation_rate": ("Escalation rate", "pct", False),
    "unresolved_rate": ("Unresolved rate", "pct", False),
    "error_share": ("Error share", "pct", False),
    "cost_per_session": ("Cost per session", "usd", False),
    "latency_p50": ("Latency p50", "ms", False),
    "latency_p95": ("Latency p95", "ms", False),
    "sentiment_avg": ("Sentiment", "score", True),
    "thumbs_down_rate": ("Thumbs-down rate", "pct", False),
    "signal_reasked": ("Asked again", "pct", False),
    "signal_corrected": ("Corrected the AI", "pct", False),
    "signal_left_mid": ("Left mid-way", "pct", False),
    "signal_asked_human": ("Asked for a person", "pct", False),
    "frustrated_share": ("Frustrated", "pct", False),
    "satisfied_share": ("Satisfied", "pct", True),
    "confused_share": ("Confused", "pct", False),
}
_OUTCOME_RATES = {
    "resolution_rate": ("resolved",),
    "ended_badly": ("escalated", "unresolved", "abandoned"),
    "escalation_rate": ("escalated",),
    "unresolved_rate": ("unresolved", "abandoned"),
}
_FEELING_SHARES = {
    "frustrated_share": "frustrated",
    "satisfied_share": "satisfied",
    "confused_share": "confused",
}


# ─── Other chunks' modules, read lazily ──────────────────────────────────────
def _optional(name: str):
    """``tracer.services.topics.<name>``, or None when it is not installed."""
    try:
        return importlib.import_module(f"tracer.services.topics.{name}")
    except ImportError:
        return None


def _store():
    from tracer.services.topics import store

    return store


def _safe(section: str, empty, fn, *args, **kwargs):
    """``fn(...)``, or ``empty`` when it raises: one failing part must not
    blank the page."""
    try:
        return fn(*args, **kwargs)
    except Exception:  # noqa: BLE001 - any failure empties only this section
        logger.warning("topic_detail_section_failed", section=section, exc_info=True)
        return empty


# ─── Small helpers ───────────────────────────────────────────────────────────
def _iso(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _as_dt(value):
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return parse_datetime(value)
    return None


def _r4(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return round(number, 4)


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) or math.isinf(number) else number


def capitalised(word: str) -> str:
    return word[:1].upper() + word[1:] if word else ""


def default_measure(lens: str) -> str:
    return ENDED_BADLY if lens == SHORT else RESOLUTION_RATE


def unit_label(project, unit: str) -> dict:
    """The words for the project's unit (C2): call/calls on a voice
    project, session/sessions for sessions, else run/runs."""
    if getattr(project, "source", "") == "simulator":
        return {"one": "call", "many": "calls"}
    if unit == "sessions":
        return {"one": "session", "many": "sessions"}
    return {"one": "run", "many": "runs"}


def lens_of(config, lens_id: str) -> dict:
    """``{id, name}``: a built-in lens's own name, else the project's."""
    name = BUILTIN_LENSES.get(lens_id)
    if lens_id == DID:
        name = "What the AI did"
    if name is None:
        for entry in (config.lenses if config else None) or []:
            if isinstance(entry, dict) and str(entry.get("id")) == lens_id:
                name = entry.get("name") or None
                break
    return {"id": lens_id, "name": name or lens_id}


def _lens_on(config, lens_id: str) -> bool:
    lenses = (config.lenses if config else None) or list(BUILTIN_LENSES)
    for entry in lenses:
        if isinstance(entry, str) and entry == lens_id:
            return True
        if isinstance(entry, dict) and str(entry.get("id")) == lens_id:
            return entry.get("enabled", True) is not False
    return False


def _config_unit(config) -> str:
    unit = getattr(config, "unit", "") if config is not None else ""
    return unit if unit in ("sessions", "traces") else "sessions"


# ─── Measures ────────────────────────────────────────────────────────────────
def _catalog_items(catalog) -> list[dict]:
    return [
        item
        for group in (catalog or {}).get("groups") or []
        for item in group.get("items") or []
        if isinstance(item, dict)
    ]


def known_measure(project, lens: str, measure_id: str) -> bool:
    """Whether ``measure_id`` names a measure of the lens: one of the
    catalog's (when measures.py is installed), a built-in one, or an
    ``eval:`` / ``attr:`` measure. An ``attr:`` measure of a key whose values
    are never read back (``reserved_value_key``) names none."""
    if not measure_id:
        return False
    if measure_id.startswith("attr:") and reserved_value_key(measure_id[5:]):
        return False
    for prefix in ("eval:", "attr:"):
        if measure_id.startswith(prefix) and len(measure_id) > len(prefix):
            return True
    if measure_id in LOCAL_MEASURES:
        return True
    measures = _optional("measures")
    if measures is None:
        return False
    try:
        catalog = measures.catalog(project, lens)
    except Exception:  # noqa: BLE001 - an unreadable catalog only narrows to the built-ins
        logger.warning("topic_detail_catalog_failed", lens=lens, exc_info=True)
        return False
    return any(item.get("id") == measure_id for item in _catalog_items(catalog))


def measure_meta(project, lens: str, measure_id: str) -> dict:
    """``{id, label, unit, higher_is_better}`` of a measure."""
    label, unit, higher = LOCAL_MEASURES.get(measure_id, (None, "pct", True))
    measures = _optional("measures")
    if measures is not None:
        try:
            unit = measures.unit_of(measure_id) or unit
            higher = bool(measures.higher_is_better(measure_id))
        except Exception:  # noqa: BLE001 - keeps the built-in meta
            logger.warning("topic_detail_measure_meta_failed", exc_info=True)
        try:
            item = next(
                (
                    entry
                    for entry in _catalog_items(measures.catalog(project, lens))
                    if entry.get("id") == measure_id
                ),
                None,
            )
        except Exception:  # noqa: BLE001 - keeps the built-in label
            logger.warning("topic_detail_catalog_failed", lens=lens, exc_info=True)
            item = None
        if item:
            label = item.get("label") or label
            unit = item.get("unit") or unit
            if isinstance(item.get("higher_is_better"), bool):
                higher = item["higher_is_better"]
    if not label:
        if measure_id.startswith("eval:"):
            label = "Eval"
        elif measure_id.startswith("attr:"):
            label = measure_id[len("attr:") :]
        else:
            label = measure_id
    return {"id": measure_id, "label": label, "unit": unit, "higher_is_better": higher}


def _share(qs, condition: Q):
    n = qs.count()
    if not n:
        return None
    return qs.filter(condition).count() / n


def _metric_values(qs, key: str) -> list[float]:
    raw = (
        qs.annotate(mv=KeyTextTransform(key, "metrics"))
        .exclude(mv=None)
        .order_by()
        .values_list("mv", flat=True)[:NUMBER_SAMPLE]
    )
    return [
        number for number in (_number(value) for value in raw) if number is not None
    ]


def _metric_avg(qs, key: str):
    return (
        qs.annotate(mv=Cast(KeyTextTransform(key, "metrics"), FloatField()))
        .order_by()
        .aggregate(v=Avg("mv"))["v"]
    )


def _metric_sum(qs, key: str):
    return (
        qs.annotate(mv=Cast(KeyTextTransform(key, "metrics"), FloatField()))
        .order_by()
        .aggregate(v=Sum("mv"))["v"]
    )


def _percentile(values: list[float], q: float):
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return ordered[index]


def _local_value(measure_id: str, qs):
    if measure_id in _OUTCOME_RATES:
        return _share(qs, Q(outcome__in=_OUTCOME_RATES[measure_id]))
    if measure_id == "error_share":
        return _share(qs, Q(failure_present=True) | Q(metrics__error_count__gt=0))
    if measure_id.startswith("signal_"):
        return _share(qs, Q(**{f"signals__{measure_id[len('signal_') :]}": 1}))
    if measure_id in _FEELING_SHARES:
        return _share(qs, Q(feeling=_FEELING_SHARES[measure_id]))
    if measure_id == "cost_per_session":
        return _metric_avg(qs, "cost_usd")
    if measure_id == "latency_p50":
        return _percentile(_metric_values(qs, "latency_ms"), 0.5)
    if measure_id == "latency_p95":
        return _percentile(_metric_values(qs, "latency_ms"), 0.95)
    if measure_id == "sentiment_avg":
        return qs.order_by().aggregate(v=Avg("sentiment"))["v"]
    return None


def measure_value(measure_id: str, qs):
    """One number over a fact queryset: measures.value when installed,
    else the built-in reading."""
    measures = _optional("measures")
    if measures is not None:
        try:
            return _number(measures.value(measure_id, qs))
        except Exception:  # noqa: BLE001 - falls back to the built-in reading
            logger.warning("topic_detail_measure_value_failed", exc_info=True)
    return _number(_local_value(measure_id, qs))


def delta_of(value, previous, unit: str):
    """Points for a pct measure, the relative change for any other."""
    if value is None or previous is None:
        return None
    if unit == "pct":
        return value - previous
    if not previous:
        return None
    return value / previous - 1


def _rate_change(v1: float, n1: int, v0: float, n0: int) -> bool:
    k1, k0 = round(v1 * n1), round(v0 * n0)
    stats = _optional("stats")
    if stats is not None:
        try:
            return bool(
                stats.significant_rate_change(
                    k1, n1, k0, n0, min_points=RATE_POINTS, min_n=MIN_N
                )
            )
        except Exception:  # noqa: BLE001 - falls back to the size rule
            logger.warning("topic_detail_stats_failed", exc_info=True)
    return n1 >= MIN_N and n0 >= MIN_N and abs(v1 - v0) >= RATE_POINTS


def significant(unit: str, value, previous, n1: int, n0: int) -> bool:
    """A rate moved ≥3 points and significantly; money, time and scores
    moved ≥8% on 30 or more units in both windows."""
    delta = delta_of(value, previous, unit)
    if delta is None:
        return False
    if unit == "pct":
        return abs(delta) >= RATE_POINTS and _rate_change(value, n1, previous, n0)
    return abs(delta) >= RELATIVE_MOVE and n1 >= MIN_N and n0 >= MIN_N


# ─── The compare window ──────────────────────────────────────────────────────
def _local_compare(window, compare: str) -> dict:
    days = COMPARE_DAYS.get(compare)
    if days is None:
        return {"mode": "none", "label": "", "start": None, "end": None, "marker": None}
    shift = timedelta(days=days)
    return {
        "mode": compare,
        "label": f"Previous {days} days",
        "start": window[0] - shift,
        "end": window[1] - shift,
        "marker": None,
    }


def compare_window(project, window, compare: str) -> dict:
    """``{mode, label, start, end, marker}``: analytics' when installed,
    else the window shifted back 7 or 30 days (none for a release)."""
    analytics = _optional("analytics")
    if analytics is not None:
        try:
            found = dict(analytics.compare_window(project, window, compare) or {})
            found["start"] = _as_dt(found.get("start"))
            found["end"] = _as_dt(found.get("end"))
            found.setdefault("mode", compare)
            return found
        except Exception:  # noqa: BLE001 - falls back to the shifted window
            logger.warning("topic_detail_compare_failed", exc_info=True)
    return _local_compare(window, compare or "none")


def goal_compare(window) -> str:
    """The compare the goal reads with no compare picked, as the change cards
    pick it: ``prev7`` for a window of a week or so, else ``prev30``."""
    days = (window[1] - window[0]).total_seconds() / 86400
    return "prev7" if days <= GOAL_WEEK_DAYS else "prev30"


def read_window(window, cw: dict):
    """The span the filters are resolved over: the window, its compare
    window and the 14 days the series draws. With no compare it reaches
    back over the period the goal reads instead (``goal_compare``): as long
    as the window, and at least 7 or 30 days back, so filters narrow the
    goal's before as they narrow the change cards'."""
    start, end = window
    earliest = min(start, end - timedelta(days=SERIES_DAYS))
    if cw and cw.get("mode") != "none":
        if isinstance(cw.get("start"), datetime):
            earliest = min(earliest, cw["start"])
    else:
        shift = timedelta(days=COMPARE_DAYS[goal_compare(window)])
        earliest = min(earliest, start - max(shift, end - start))
    return earliest, end


# ─── One topic's reads ───────────────────────────────────────────────────────
class _Context:
    """The topic, its window and lazily built querysets (subqueries only)."""

    def __init__(
        self,
        project,
        topic,
        *,
        window,
        compare: str,
        measure_id: str,
        unit_ids,
        filters=None,
        config=None,
    ):
        self.project = project
        self.topic = topic
        self.tid = str(topic.id)
        self.lens = topic.lens
        self.config = (
            config
            if config is not None
            else TopicConfig.objects.filter(project=project).first()
        )
        self.unit = _config_unit(self.config)
        self.unit_label = unit_label(project, self.unit)
        self.window = window
        self.compare = compare or "none"
        self.measure_id = measure_id or default_measure(self.lens)
        self.unit_ids = unit_ids
        self.filters = list(filters or [])

    @cached_property
    def store(self):
        return _store()

    @cached_property
    def measure(self) -> dict:
        return measure_meta(self.project, self.lens, self.measure_id)

    @cached_property
    def cw(self) -> dict:
        if self.compare == "none":
            return _local_compare(self.window, "none")
        return compare_window(self.project, self.window, self.compare)

    @cached_property
    def prev_window(self):
        cw = self.cw
        if cw.get("mode") == "none":
            return None
        start, end = _as_dt(cw.get("start")), _as_dt(cw.get("end"))
        if start is None or end is None or start >= end:
            return None
        return start, end

    def _assignments(self, window):
        return self.store.assignments(
            self.project,
            self.lens,
            window=window,
            topic_ids=[self.tid],
            unit_ids=self.unit_ids,
            include_other=False,
        )

    def _facts(self, window, assignments):
        return self.store.facts(self.project, unit=self.unit, window=window).filter(
            id__in=assignments.values("fact_id")
        )

    def _scope(self, window):
        return self.store.facts(
            self.project, unit=self.unit, window=window, unit_ids=self.unit_ids
        )

    @cached_property
    def asg_now(self):
        return self._assignments(self.window)

    @cached_property
    def facts_now(self):
        return self._facts(self.window, self.asg_now)

    @cached_property
    def scope_now(self):
        return self._scope(self.window)

    @cached_property
    def asg_prev(self):
        return None if self.prev_window is None else self._assignments(self.prev_window)

    @cached_property
    def facts_prev(self):
        if self.prev_window is None:
            return None
        return self._facts(self.prev_window, self.asg_prev)

    @cached_property
    def n_now(self) -> int:
        n: int = self.facts_now.count()
        return n

    @cached_property
    def n_prev(self):
        return None if self.facts_prev is None else self.facts_prev.count()

    @cached_property
    def measure_now(self):
        return measure_value(self.measure_id, self.facts_now) if self.n_now else None

    @cached_property
    def measure_prev(self):
        if not self.n_prev:
            return None
        return measure_value(self.measure_id, self.facts_prev)


def _outcomes(qs) -> dict:
    out = dict.fromkeys(BUCKETS, 0)
    for row in qs.order_by().values("outcome").annotate(n=Count("id")):
        out[OUTCOME_BUCKET.get(row["outcome"], "unclear")] += row["n"]
    return out


def _users(qs) -> int:
    n: int = qs.exclude(user_id="").order_by().values("user_id").distinct().count()
    return n


def _sorting(topic):
    progress = getattr(topic, "sort_progress", None) or {}
    total = progress.get("total")
    if not total or progress.get("finished_at"):
        return None
    done = int(progress.get("done") or 0)
    return {"done": done, "total": int(total), "pct": round(done / total, 4)}


def _resolve(ctx, topic):
    """The live topic a merged one points at, following its merges."""
    try:
        return ctx.store.resolve_topic(topic)
    except Exception:  # noqa: BLE001 - follows the merges locally instead
        logger.warning("topic_detail_resolve_failed", exc_info=True)
    seen = {topic.id}
    current = topic
    while current.merged_into_id and current.merged_into_id not in seen:
        seen.add(current.merged_into_id)
        current = Topic.objects.filter(id=current.merged_into_id).first() or current
        if current.status != TopicStatus.MERGED:
            break
    return current


def _fallback_row(ctx) -> dict:
    """The TopicRow built here when analytics.topic_rows is missing or
    leaves the topic out (a hidden topic may be)."""
    n = ctx.n_now
    total = ctx.scope_now.count()
    value = ctx.measure_now
    previous = ctx.measure_prev
    cost_total = _metric_sum(ctx.facts_now, "cost_usd") if n else None
    return {
        "id": ctx.tid,
        "name": ctx.topic.name,
        "lens": ctx.lens,
        "parent_id": str(ctx.topic.parent_id) if ctx.topic.parent_id else None,
        "status": ctx.topic.status,
        "origin": ctx.topic.origin,
        "sessions": n,
        "share": _r4(n / total) if total else None,
        "users": _users(ctx.facts_now),
        "outcomes": _outcomes(ctx.facts_now),
        "feelings": None,
        "measure": {
            "value": _r4(value),
            "previous": _r4(previous),
            "delta": _r4(delta_of(value, previous, ctx.measure["unit"])),
            "q": None,
            "significant": significant(
                ctx.measure["unit"], value, previous, n, ctx.n_prev or 0
            ),
        },
        "cost": (
            {
                "total_usd": _r4(cost_total),
                "per_session_usd": _r4(cost_total / n) if n else None,
            }
            if cost_total is not None
            else None
        ),
        "sparkline": [],
        "chips": [],
        "has_children": Topic.objects.filter(
            project=ctx.project, parent=ctx.topic, status__in=OPEN_TOPICS
        ).exists(),
        "position": getattr(ctx.topic, "position", None),
        "sorting": _sorting(ctx.topic),
        "why": None,
    }


def _analytics_row(ctx):
    analytics = _optional("analytics")
    if analytics is None:
        return None
    rows = analytics.topic_rows(
        ctx.project,
        ctx.lens,
        window=ctx.window,
        compare=ctx.compare,
        measure_id=ctx.measure_id,
        unit_ids=ctx.unit_ids,
        topic_ids=[ctx.tid],
        with_why=True,
    )
    for row in rows or []:
        if str(row.get("id")) == ctx.tid:
            return dict(row)
    return None


def _topic_row(ctx) -> dict:
    row = _safe("topic_row", None, _analytics_row, ctx) or _fallback_row(ctx)
    root_cause = getattr(ctx.topic, "root_cause", None) or None
    row.update(
        description=ctx.topic.description or "",
        first_seen_at=_iso(ctx.topic.first_seen_at),
        origin_ref=ctx.topic.origin_ref or {},
        merged_into=None,
        hidden=ctx.topic.status == TopicStatus.HIDDEN,
        human_locked=bool(ctx.topic.human_locked),
        expected_handoff=bool(getattr(ctx.topic, "expected_handoff", False)),
        root_cause=root_cause if isinstance(root_cause, dict) and root_cause else None,
    )
    row.setdefault("chips", [])
    row.setdefault("why", None)
    return row


def _bare_row(topic, *, merged_into=None) -> dict:
    return {
        "id": str(topic.id),
        "name": topic.name,
        "lens": topic.lens,
        "parent_id": str(topic.parent_id) if topic.parent_id else None,
        "status": topic.status,
        "origin": topic.origin,
        "sessions": 0,
        "share": None,
        "users": None,
        "outcomes": dict.fromkeys(BUCKETS, 0),
        "feelings": None,
        "measure": None,
        "cost": None,
        "sparkline": [],
        "chips": [],
        "has_children": False,
        "position": getattr(topic, "position", None),
        "sorting": None,
        "why": None,
        "description": topic.description or "",
        "first_seen_at": _iso(topic.first_seen_at),
        "origin_ref": topic.origin_ref or {},
        "merged_into": merged_into,
        "hidden": False,
        "human_locked": bool(topic.human_locked),
        "expected_handoff": bool(getattr(topic, "expected_handoff", False)),
        "root_cause": None,
        "silent_failure": False,
    }


def _envelope(ctx, topic_row: dict) -> dict:
    return {
        "topic": topic_row,
        "lens": lens_of(ctx.config, ctx.lens),
        "unit": ctx.unit,
        "unit_label": ctx.unit_label,
        "outcome_labels": _safe("outcome_labels", None, _outcome_labels, ctx),
        "source": "live",
        "compare": _safe("compare", None, _compare_of, ctx),
        "metrics": [],
        "series": [],
        "series_days": SERIES_DAYS,
        "markers": [],
        "alert": None,
        "goal": None,
        "measure_average": None,
        "subtopics": [],
        "cross_lens": [],
        "signals": {},
        "concentration": [],
        "story": "default",
    }


def _minimal_merged(ctx) -> dict:
    """A merged topic: its sessions count under the target now, so the page
    names the target and shows nothing else."""
    target = _resolve(ctx, ctx.topic)
    merged_into = (
        {"id": str(target.id), "name": target.name}
        if target is not None and target.id != ctx.topic.id
        else None
    )
    return _envelope(ctx, _bare_row(ctx.topic, merged_into=merged_into))


# ─── Metrics ─────────────────────────────────────────────────────────────────
# A cell's delta read from its value and previous, unless one is given.
_AUTO = object()


def _cell(
    cell_id: str,
    label: str,
    value,
    previous,
    unit: str,
    *,
    higher_is_better: bool,
    compare_on: bool,
    is_significant: bool = False,
    delta=_AUTO,
    delta_unit=None,
    hint=None,
    why=None,
    why_metric=None,
) -> dict:
    if not compare_on:
        previous, delta, is_significant = None, None, False
    elif delta is _AUTO:
        delta = delta_of(value, previous, unit)
    return {
        "id": cell_id,
        "label": label,
        "value": _r4(value),
        "previous": _r4(previous),
        "delta": _r4(delta),
        "significant": bool(is_significant),
        "unit": unit,
        "why": why,
        "higher_is_better": bool(higher_is_better),
        "delta_unit": delta_unit,
        "hint": hint,
        "why_metric": why_metric,
    }


def _measure_cell(ctx, cell_id, label, measure_id, unit, higher, **extra) -> dict:
    compare_on = ctx.facts_prev is not None
    value = measure_value(measure_id, ctx.facts_now) if ctx.n_now else None
    previous = (
        measure_value(measure_id, ctx.facts_prev) if compare_on and ctx.n_prev else None
    )
    return _cell(
        cell_id,
        label,
        value,
        previous,
        unit,
        higher_is_better=higher,
        compare_on=compare_on,
        is_significant=significant(unit, value, previous, ctx.n_now, ctx.n_prev or 0),
        **extra,
    )


def _metrics(ctx, row: dict) -> list[dict]:
    short = ctx.lens == SHORT
    compare_on = ctx.facts_prev is not None
    n_now, n_prev = ctx.n_now, ctx.n_prev or 0
    words = ctx.unit_label
    cells = []

    # 1. Units: only a falls-short topic's volume takes a tone.
    rel = (n_now / n_prev - 1) if compare_on and n_prev else None
    cells.append(
        _cell(
            "sessions",
            capitalised(words["many"]),
            n_now,
            n_prev or None,
            "count",
            higher_is_better=not short,
            compare_on=compare_on,
            is_significant=short and rel is not None and abs(rel) >= VOLUME_MOVE,
            delta=rel,
        )
    )
    # 2. Ended badly, on falls-short topics.
    if short:
        cells.append(
            _measure_cell(
                ctx,
                "ended_badly",
                "Ended badly",
                ENDED_BADLY,
                "pct",
                False,
                hint="Escalated or unresolved",
                why_metric=ENDED_BADLY,
            )
        )
    # 3. The measure, unless Ended badly already says it.
    if not (short and ctx.measure_id == ENDED_BADLY):
        measure = ctx.measure
        cells.append(
            _measure_cell(
                ctx,
                "measure",
                measure["label"],
                ctx.measure_id,
                measure["unit"],
                measure["higher_is_better"],
                why=row.get("why"),
                why_metric=ctx.measure_id,
            )
        )
    # 4. Users (callers on a voice project); never coloured.
    users_now = _users(ctx.facts_now)
    users_prev = _users(ctx.facts_prev) if compare_on else None
    cells.append(
        _cell(
            "users",
            "Callers" if getattr(ctx.project, "source", "") == "simulator" else "Users",
            users_now,
            users_prev or None,
            "count",
            higher_is_better=True,
            compare_on=compare_on,
        )
    )
    # 5. Escalated: the count, moved by its rate in points.
    escalated_now = ctx.facts_now.filter(outcome="escalated").count()
    escalated_prev = (
        ctx.facts_prev.filter(outcome="escalated").count() if compare_on else None
    )
    rate_now = escalated_now / n_now if n_now else None
    rate_prev = (
        escalated_prev / n_prev if escalated_prev is not None and n_prev else None
    )
    cells.append(
        _cell(
            "escalated",
            "Escalated",
            escalated_now,
            escalated_prev,
            "count",
            higher_is_better=False,
            compare_on=compare_on,
            is_significant=significant("pct", rate_now, rate_prev, n_now, n_prev),
            delta=delta_of(rate_now, rate_prev, "pct"),
            delta_unit="pct",
            hint=f"{round((rate_now or 0) * 100)}% of this topic",
            why_metric="escalation_rate",
        )
    )
    # 6. Cost per unit, unless it is the measure.
    if ctx.measure_id != "cost_per_session":
        cells.append(
            _measure_cell(
                ctx,
                "cost_per_session",
                f"Cost per {words['one']}",
                "cost_per_session",
                "usd",
                False,
                why_metric="cost_per_session",
            )
        )
    return cells


# ─── Series, markers, alert ──────────────────────────────────────────────────
def _series(ctx) -> list[dict]:
    analytics = _optional("analytics")
    if analytics is None:
        return []
    end = ctx.window[1]
    daily = analytics.daily(
        ctx.project,
        ctx.lens,
        [ctx.tid],
        window=(end - timedelta(days=SERIES_DAYS), end),
        measure_id=ctx.measure_id,
        unit_ids=ctx.unit_ids,
    )
    points = (daily or {}).get(ctx.tid) or []
    return [
        {
            "date": _iso(point.get("date")),
            "sessions": int(point.get("sessions") or 0),
            "measure": _r4(point.get("measure")),
        }
        for point in points
    ]


def _markers(ctx) -> list[dict]:
    attribution = _optional("release_attribution")
    if attribution is None:
        return []
    end = ctx.window[1]
    found = attribution.attribute(
        ctx.project,
        ctx.lens,
        ctx.tid,
        window=(end - timedelta(days=SERIES_DAYS), end),
        measure_id=ctx.measure_id,
    )
    return [
        {
            "id": str(item.get("id")),
            "name": str(item.get("name") or ""),
            "at": _iso(item.get("at")),
            "kind": item.get("kind") or "release",
            "attributed": bool(item.get("attributed")),
            "rule": item.get("rule"),
        }
        for item in found or []
    ]


def _alert(ctx):
    monitors = list(
        UserAlertMonitor.no_workspace_objects.filter(
            project=ctx.project,
            metric=ctx.tid,
            metric_type__in=ALERT_TYPES,
        ).order_by("-created_at")
    )
    if not monitors:
        return None
    chosen = next(
        (m for m in monitors if (m.filters or {}).get("measure") == ctx.measure_id),
        monitors[0],
    )
    filters = chosen.filters or {}
    return {
        "id": str(chosen.id),
        "threshold": chosen.critical_threshold_value,
        "measure": filters.get("measure"),
        "kind": filters.get("kind"),
        # on, muted, or disabled while the topic is hidden, merged or gone:
        # a muted alert is never read again, so the page must not call it on.
        "status": alert_status(chosen, ctx.topic)[0],
    }


# ─── The compare window, the goal and the project's words ────────────────────
def _compare_of(ctx) -> dict:
    """``{mode, label, start, end, marker}``: the window the page's changes
    are measured against, named as the Topics list names it ("Previous 7
    days", "Same day last week" on a one-day window)."""
    cw = ctx.cw
    marker = cw.get("marker")
    return {
        "mode": str(cw.get("mode") or "none"),
        "label": str(cw.get("label") or ""),
        "start": _iso(cw.get("start")),
        "end": _iso(cw.get("end")),
        "marker": (
            {
                "id": str(marker.get("id")),
                "name": str(marker.get("name") or ""),
                "at": _iso(marker.get("at")),
            }
            if isinstance(marker, dict)
            else None
        ),
    }


def _goal_previous(ctx):
    """The measure in the window before, as the change cards read it: the
    compare window's, or with no compare the period before (the 7 days
    before a window of a week or so, else the 30 days before). The view
    resolves the filters over that period too (``read_window``)."""
    if ctx.compare != "none":
        return ctx.measure_prev
    cw = compare_window(ctx.project, ctx.window, goal_compare(ctx.window))
    start, end = _as_dt(cw.get("start")), _as_dt(cw.get("end"))
    if start is None or end is None or start >= end:
        return None
    facts = ctx._facts((start, end), ctx._assignments((start, end)))
    return measure_value(ctx.measure_id, facts) if facts.exists() else None


def _goal(ctx) -> dict:
    """``{"goal", "measure_average"}`` for this window and these filters.

    The average is the selected measure over every unit in scope (the
    project, narrowed as the page is). The goal is the one the change cards
    suggest for a rate (``changes.rate_goal``): back to the level before a
    drop of 5 points or more, else up to that average, else 5 points better
    than now. No goal for any other measure, on the falls-short lens (its
    cards set their goal on the units a day, ``changes.count_goal``, not on
    the measure), or without the changes module.
    """
    out: dict[str, Any] = {"goal": None, "measure_average": None}
    if not ctx.n_now:
        return out
    average = measure_value(ctx.measure_id, ctx.scope_now)
    out["measure_average"] = _r4(average)
    changes = _optional("changes")
    if changes is None or ctx.measure["unit"] != "pct" or ctx.lens == SHORT:
        return out
    out["goal"] = _r4(
        changes.rate_goal(
            ctx.measure_now,
            _goal_previous(ctx),
            average,
            bool(ctx.measure["higher_is_better"]),
        )
    )
    return out


def _outcome_labels(ctx) -> dict | None:
    """The outcome buckets in the project's words (Completed, Returned and
    Failed on runs; Transferred on calls), as the Topics list names them.
    None without the measures module: the page keeps its own words."""
    measures = _optional("measures")
    if measures is None:
        return None
    words: dict = dict(measures.outcome_words(ctx.project, ctx.unit))
    return words


# ─── Sub-topics and the other lens ───────────────────────────────────────────
def _sub_worse(
    n: int, value: float | None, topic_value: float | None, unit: str, higher: bool
) -> bool:
    if n < MIN_N or value is None or topic_value is None:
        return False
    gap = (topic_value - value) if higher else (value - topic_value)
    if unit == "pct":
        return gap >= SUB_WORSE_POINTS - 1e-9
    if not topic_value:
        return False
    return gap / abs(topic_value) >= SUB_WORSE_RELATIVE - 1e-9


def _subtopics(ctx) -> list[dict]:
    subs = Topic.objects.filter(
        project=ctx.project, lens=ctx.lens, parent=ctx.topic, status__in=OPEN_TOPICS
    )
    unit = ctx.measure["unit"]
    higher = ctx.measure["higher_is_better"]
    out = []
    for sub in subs:
        facts = ctx.facts_now.filter(
            id__in=ctx.asg_now.filter(sub_topic_id=sub.id).values("fact_id")
        )
        n = facts.count()
        value = measure_value(ctx.measure_id, facts) if n else None
        previous = None
        if ctx.facts_prev is not None:
            before = ctx.facts_prev.filter(
                id__in=ctx.asg_prev.filter(sub_topic_id=sub.id).values("fact_id")
            )
            if before.exists():
                previous = measure_value(ctx.measure_id, before)
        out.append(
            {
                "id": str(sub.id),
                "name": sub.name,
                "sessions": n,
                "outcomes": _outcomes(facts),
                "measure": {
                    "value": _r4(value),
                    "delta": _r4(delta_of(value, previous, unit)),
                },
                "worse": _sub_worse(n, value, ctx.measure_now, unit, higher),
            }
        )
    out.sort(key=lambda item: (-item["sessions"], item["name"]))
    return out


def _cross_lens(ctx) -> list[dict]:
    other = SHORT if ctx.lens == WANT else WANT
    if other == ctx.lens or not _lens_on(ctx.config, other):
        return []
    n_topic = ctx.n_now
    if not n_topic:
        return []
    others = ctx.store.assignments(
        ctx.project, other, window=ctx.window, unit_ids=None, include_other=False
    )
    in_topic = {
        str(row["topic_id"]): row["n"]
        for row in others.filter(fact_id__in=ctx.facts_now.values("id"))
        .order_by()
        .values("topic_id")
        .annotate(n=Count("id"))
        if row["topic_id"] is not None
    }
    if not in_topic:
        return []
    base = {
        str(row["topic_id"]): row["n"]
        for row in others.filter(fact_id__in=ctx.scope_now.values("id"))
        .order_by()
        .values("topic_id")
        .annotate(n=Count("id"))
        if row["topic_id"] is not None
    }
    total = ctx.scope_now.count()
    top = sorted(in_topic.items(), key=lambda kv: (-kv[1], kv[0]))[:CROSS_TOP]
    names = {
        str(t.id): t.name
        for t in Topic.objects.filter(
            project=ctx.project, id__in=[tid for tid, _ in top]
        )
    }
    out = []
    for topic_id, n in top:
        share = n / n_topic
        usual = base.get(topic_id, 0) / total if total else 0.0
        out.append(
            {
                "lens": other,
                "topic_id": topic_id,
                "name": names.get(topic_id, ""),
                "sessions": n,
                "share": _r4(share),
                "usual_share": _r4(usual),
                "high": share >= INCIDENCE_RATIO * usual and share >= CROSS_MIN_SHARE,
            }
        )
    return out


def _signals(ctx) -> dict:
    n = ctx.n_now
    if not n or not ctx.facts_now.exclude(reading_mode="basic").exists():
        return {}
    total = ctx.scope_now.count()
    out = {}
    for key in SIGNAL_KEYS:
        hit = {f"signals__{key}": 1}
        rate = ctx.facts_now.filter(**hit).count() / n
        project_rate = ctx.scope_now.filter(**hit).count() / total if total else 0.0
        out[key] = {"rate": _r4(rate), "project_rate": _r4(project_rate)}
    return out


def _silent_failure(ctx, signals: dict) -> bool:
    """30 or more units, none erroring, yet users show it: a signal at least
    5 points above the project (SPEC.md:92)."""
    if ctx.n_now < MIN_N or not signals:
        return False
    erroring = ctx.facts_now.filter(
        Q(failure_present=True) | Q(metrics__error_count__gt=0)
    ).exists()
    if erroring:
        return False
    return any(
        (item["rate"] or 0) >= (item["project_rate"] or 0) + SIGNAL_LIFT - 1e-9
        for item in signals.values()
    )


# ─── Which groups ────────────────────────────────────────────────────────────
def _fmt(value, unit: str) -> str:
    if value is None:
        return "–"
    if unit == "pct":
        return f"{round(value * 100)}%"
    if unit == "usd":
        return f"${value:.3f}" if abs(value) < 1 else f"${value:.2f}"
    if unit == "ms":
        return f"{value / 1000:.1f} s" if value >= 1000 else f"{round(value)} ms"
    if unit == "score":
        return f"{value:.1f}"
    return f"{round(value):,}"


def _r_pct(fraction: float) -> str:
    """A share as the bars show it: one decimal below 10%, whole above."""
    value = fraction * 100
    if abs(value) < 10:
        text = f"{round(value, 1):.1f}"
        return text[:-2] if text.endswith(".0") else text
    return str(round(value))


def _prop_out(prop: dict) -> dict:
    key = str(prop.get("key") or "")
    return {
        "key": key,
        "label": str(prop.get("label") or "").strip() or FALLBACK_LABELS.get(key, key),
        "type": str(prop.get("type") or "attribute"),
        "value_type": str(prop.get("value_type") or "string"),
    }


def _card(kind: str, prop: dict, **fields) -> dict:
    card: dict[str, Any] = {
        "kind": kind,
        "property": _prop_out(prop),
        "answer": "No values",
        "values": [],
        "worst": None,
        "folded": False,
        "note": None,
    }
    card.update(fields)
    return card


def _measure_card(ctx, prop: dict, filters=()) -> dict | None:
    split = _optional("split")
    if split is None:
        return None
    res = split.split(
        ctx.project,
        lens=ctx.lens,
        prop=prop,
        measure_id=ctx.measure_id,
        window=ctx.window,
        unit_ids=ctx.unit_ids,
        topic_ids=[ctx.tid],
        source="live",
        run_id=None,
        filters=list(filters or []),
    )
    found = res.get("property") or {}
    prop_out = _prop_out(prop)
    for name in ("label", "value_type"):
        if found.get(name):
            prop_out[name] = str(found[name])
    blocked = res.get("blocked")
    if blocked:
        return _card("measure", prop_out, note=blocked.get("message") or None)
    row = next(
        (r for r in res.get("rows") or [] if str(r.get("topic_id")) == ctx.tid), None
    )
    cells = {c.get("v"): c for c in (row or {}).get("cells") or []}
    unit = ctx.measure["unit"]
    higher = ctx.measure["higher_is_better"]
    values = []
    for value in res.get("values") or []:
        cell = cells.get(value.get("v"))
        if not cell or not cell.get("sessions"):
            continue
        special = bool(value.get("is_other") or value.get("is_unset"))
        values.append(
            {
                "v": str(value.get("v")),
                "label": str(value.get("label") or value.get("v")),
                "sessions": int(cell.get("sessions") or 0),
                "value": _r4(cell.get("value")),
                "worse": bool(cell.get("worse")) and not special,
                "rest": None,
                "all": None,
                "is_other": bool(value.get("is_other")),
                "is_unset": bool(value.get("is_unset")),
                "cut": value.get("cut"),
            }
        )
    for item in values:
        others = [o for o in values if o is not item and o["value"] is not None]
        weight = sum(o["sessions"] for o in others)
        item["rest"] = (
            _r4(sum(o["value"] * o["sessions"] for o in others) / weight)
            if weight
            else None
        )
    worst = None
    best_gap = None
    for item in values:
        if not item["worse"] or item["value"] is None or item["rest"] is None:
            continue
        gap = (
            (item["rest"] - item["value"]) if higher else (item["value"] - item["rest"])
        )
        if best_gap is None or gap > best_gap:
            best_gap = gap
            worst = item
    if worst is not None:
        answer = f"{worst['label']} {_fmt(worst['value'], unit)} vs {_fmt(worst['rest'], unit)}"
    else:
        answer = "No clear gap" if values else "No values"
    return _card(
        "measure",
        prop_out,
        answer=answer,
        values=values,
        worst=(
            {
                "label": worst["label"],
                "value": worst["value"],
                "rest": worst["rest"],
                "sessions": worst["sessions"],
            }
            if worst
            else None
        ),
        folded=(res.get("property") or {}).get("kind") == "topN",
        note=res.get("note"),
    )


def _attrs_key(prop: dict) -> str | None:
    """The facts.attrs key a property's values are stored under; None for an
    eval, whose values are read from the evals."""
    key = str(prop.get("key") or "")
    kind = prop.get("type") or "attribute"
    if kind == "eval":
        return None
    if kind == "annotation":
        name = key.split(":", 1)[1] if key.startswith("annotation:") else key
        return name if name.startswith("annotation.") else f"annotation.{name}"
    return key


def _value_expr(prop: dict):
    attrs_key = _attrs_key(prop)
    if attrs_key is None:
        key = str(prop.get("key") or "")
        config_id = key.split(":", 1)[1] if key.startswith("eval:") else key
        return KeyTextTransform("passed", KeyTransform(config_id, "evals"))
    return KeyTextTransform(attrs_key, "attrs")


def _counts(qs, expr, attrs_key: str | None = None) -> dict:
    """Units per value. A value stored under ``attrs_key`` is read without
    skill file-read evidence (``stored_attribute_value``); values that read
    the same add up, and one that reads empty is not set."""
    rows = qs.annotate(cv=expr).order_by().values("cv").annotate(n=Count("id"))
    out: dict[str | None, int] = {}
    for row in rows:
        value = row["cv"]
        if attrs_key is not None and value is not None:
            value = stored_attribute_value(str(value), key=attrs_key)
        value = None if value in (None, "") else str(value)
        out[value] = out.get(value, 0) + row["n"]
    return out


def _fmt_cut(value: float) -> str:
    return f"{float(f'{value:.3g}'):g}"


def _number_groups(ctx, expr):
    """Quartile buckets: ``(groups, scope_total, topic_total)`` with each
    group ``(v, label, n, all, is_other, is_unset, cut)``."""

    def numbers(qs):
        raw = (
            qs.annotate(cv=expr)
            .exclude(cv=None)
            .order_by()
            .values_list("cv", flat=True)[:NUMBER_SAMPLE]
        )
        return [x for x in (_number(value) for value in raw) if x is not None]

    scope_numbers = numbers(ctx.scope_now)
    topic_numbers = numbers(ctx.facts_now)
    scope_unset = ctx.scope_now.annotate(cv=expr).filter(cv=None).count()
    topic_unset = ctx.facts_now.annotate(cv=expr).filter(cv=None).count()
    cuts = []
    if scope_numbers:
        ordered = sorted(scope_numbers)
        for q in (0.25, 0.5, 0.75):
            cut = _percentile(ordered, q)
            if cut is not None and cut not in cuts and cut > ordered[0]:
                cuts.append(cut)
        cuts.sort()
    bucket_count = len(cuts) + 1
    scope_hist = [0] * bucket_count
    topic_hist = [0] * bucket_count
    for x in scope_numbers:
        scope_hist[bisect.bisect_right(cuts, x)] += 1
    for x in topic_numbers:
        topic_hist[bisect.bisect_right(cuts, x)] += 1
    groups: list[tuple[str, str, int, int, bool, bool, dict[str, Any] | None]] = []
    for index in range(bucket_count):
        lo = cuts[index - 1] if index > 0 else None
        hi = cuts[index] if index < len(cuts) else None
        if lo is None and hi is None:
            label = "All values"
        elif lo is None:
            assert hi is not None
            label = f"< {_fmt_cut(hi)}"
        elif hi is None:
            label = f"≥ {_fmt_cut(lo)}"
        else:
            label = f"{_fmt_cut(lo)}–{_fmt_cut(hi)}"
        if scope_hist[index]:
            groups.append(
                (
                    f"b{index}",
                    label,
                    topic_hist[index],
                    scope_hist[index],
                    False,
                    False,
                    {"lo": lo, "hi": hi},
                )
            )
    if scope_unset:
        groups.append((UNSET, UNSET_LABEL, topic_unset, scope_unset, False, True, None))
    scope_total = sum(scope_hist) + scope_unset
    topic_total = sum(topic_hist) + topic_unset
    return groups, scope_total, topic_total


def _value_label(prop: dict, value: str) -> str:
    if prop.get("type") == "eval":
        return {"true": "Passed", "false": "Failed"}.get(value.lower(), value)
    return value


def _incidence_card(ctx, prop: dict) -> dict:
    """How often this topic happens per value: the share of each value's
    units (all units in scope, not the topic's) that are in the topic. A
    property stored under a key whose values are never read back
    (``reserved_value_key``) has no values."""
    attrs_key = _attrs_key(prop)
    if attrs_key is not None and reserved_value_key(attrs_key):
        return _card("incidence", prop, note=RESERVED_KEY_MESSAGE)
    expr = _value_expr(prop)
    unit = ctx.unit_label["many"]
    if prop.get("value_type") == "number":
        groups, n_scope, n_topic = _number_groups(ctx, expr)
    else:
        scope_counts = _counts(ctx.scope_now, expr, attrs_key)
        topic_counts = _counts(ctx.facts_now, expr, attrs_key)
        named = {k: v for k, v in scope_counts.items() if k is not None}
        if len(named) > HIGH_CARDINALITY:
            return _card("incidence", prop, answer="Differs per topic", folded=True)
        present = [k for k in named if topic_counts.get(k, 0) > 0]
        present.sort(key=lambda k: (-topic_counts.get(k, 0), -named[k], k))
        kept = present[:TOP_VALUES]
        folded_keys = [k for k in named if k not in kept]
        groups = [
            (
                k,
                _value_label(prop, k),
                topic_counts.get(k, 0),
                named[k],
                False,
                False,
                None,
            )
            for k in kept
        ]
        other_all = sum(named[k] for k in folded_keys)
        if other_all:
            other_n = sum(topic_counts.get(k, 0) for k in folded_keys)
            groups.append((OTHER, OTHER_LABEL, other_n, other_all, True, False, None))
        unset_all = scope_counts.get(None, 0)
        if unset_all:
            groups.append(
                (
                    UNSET,
                    UNSET_LABEL,
                    topic_counts.get(None, 0),
                    unset_all,
                    False,
                    True,
                    None,
                )
            )
        n_scope = sum(scope_counts.values())
        n_topic = sum(topic_counts.values())
    values = []
    for v, label, n, all_v, is_other, is_unset, cut in groups:
        value = n / all_v if all_v else 0.0
        rest_all = n_scope - all_v
        rest = (n_topic - n) / rest_all if rest_all > 0 else 0.0
        worse = (
            not is_other
            and not is_unset
            and n >= MIN_N
            and rest > 0
            and value >= INCIDENCE_RATIO * rest - 1e-12
        )
        values.append(
            {
                "v": v,
                "label": label,
                "sessions": n,
                "value": _r4(value),
                "worse": worse,
                "rest": _r4(rest),
                "all": all_v,
                "is_other": is_other,
                "is_unset": is_unset,
                "cut": cut,
                "_ratio": value / rest if rest else 0.0,
            }
        )
    worst = max(
        (item for item in values if item["worse"]),
        key=lambda i: i["_ratio"],
        default=None,
    )
    ratio = worst["_ratio"] if worst else 0.0
    for item in values:
        item.pop("_ratio", None)
    if worst is not None:
        answer = (
            f"{worst['label']} {_r_pct(worst['value'])}% vs {_r_pct(worst['rest'])}%"
        )
    else:
        answer = "No clear gap" if values else "No values"
    card = _card(
        "incidence",
        prop,
        answer=answer,
        values=values,
        worst=(
            {
                "label": worst["label"],
                "value": worst["value"],
                "rest": worst["rest"],
                "sessions": worst["sessions"],
            }
            if worst
            else None
        ),
        note=None if values else f"No values on these {unit}",
    )
    card["_ratio"] = ratio
    return card


def _suggested_props(ctx) -> list[dict]:
    split = _optional("split")
    if split is None:
        return []
    items = split.suggest(
        ctx.project,
        lens=ctx.lens,
        measure_id=ctx.measure_id,
        window=ctx.window,
        unit_ids=ctx.unit_ids,
        source="live",
        run_id=None,
        topic_id=ctx.tid,
    )
    props, seen = [], set()
    for item in items or []:
        key = str(item.get("key") or "")
        # A key whose values are never read back is never auto-picked.
        if not key or key in AUTO_SKIP or key in seen or reserved_value_key(key):
            continue
        seen.add(key)
        props.append(
            {
                "key": key,
                "type": item.get("type") or "attribute",
                "value_type": item.get("value_type") or "string",
                "label": item.get("label") or key,
            }
        )
    return props


def _fallback_props(ctx) -> list[dict]:
    """The system attributes that hold at least two values in the topic."""
    props = []
    for key in FALLBACK_KEYS:
        distinct = list(
            ctx.facts_now.annotate(cv=KeyTextTransform(key, "attrs"))
            .exclude(cv=None)
            .exclude(cv="")
            .order_by()
            .values_list("cv", flat=True)
            .distinct()[:2]
        )
        if len(distinct) >= 2:
            props.append(
                {
                    "key": key,
                    "type": "system",
                    "value_type": "string",
                    "label": FALLBACK_LABELS[key],
                }
            )
    return props


def _strip(card: dict) -> dict:
    card.pop("_ratio", None)
    return card


def _auto_concentration(ctx) -> list[dict]:
    """Up to three cards: incidence on falls-short topics (all of them with
    the default measure, the first one otherwise), measure cards from the
    split's suggestions elsewhere. Model and provider are never auto-picked."""
    if not ctx.n_now:
        return []
    short = ctx.lens == SHORT
    incidence_only = short and ctx.measure_id == ENDED_BADLY
    suggested = _safe("concentration_suggest", [], _suggested_props, ctx)
    if incidence_only:
        candidates = suggested or _safe(
            "concentration_fallback", [], _fallback_props, ctx
        )
        cards = [
            card
            for card in (
                _safe("concentration_incidence", None, _incidence_card, ctx, prop)
                for prop in candidates
            )
            if card and card["values"]
        ]
        cards.sort(key=lambda card: -card.get("_ratio", 0.0))
        return [_strip(card) for card in cards[:MAX_CARDS]]

    cards = []
    if short:
        inc_candidates = suggested or _safe(
            "concentration_fallback", [], _fallback_props, ctx
        )
        incidence = [
            card
            for card in (
                _safe("concentration_incidence", None, _incidence_card, ctx, prop)
                for prop in inc_candidates
            )
            if card and card["values"]
        ]
        if incidence:
            incidence.sort(key=lambda card: -card.get("_ratio", 0.0))
            cards.append(_strip(incidence[0]))
    lead_key = cards[0]["property"]["key"] if cards else None
    measure_cards = [
        card
        for card in (
            _safe("concentration_measure", None, _measure_card, ctx, prop)
            for prop in suggested
            if prop["key"] != lead_key
        )
        if card and card["values"]
    ]
    measure_cards.sort(key=lambda card: 0 if card["worst"] else 1)
    cards.extend(measure_cards[: MAX_CARDS - len(cards)])
    return cards[:MAX_CARDS]


# ─── The page ────────────────────────────────────────────────────────────────
def story_of(detail: dict) -> str:
    """Which story the page tells first: silent, concentrated, falls_short
    or default."""
    topic = detail.get("topic") or {}
    chips = topic.get("chips") or []
    if topic.get("silent_failure") or "silent_failure" in chips:
        return "silent"
    sessions = next(
        (m for m in detail.get("metrics") or [] if m.get("id") == "sessions"), None
    )
    rel = sessions.get("delta") if sessions else None
    concentrated = any(
        any(value.get("worse") for value in card.get("values") or [])
        for card in detail.get("concentration") or []
    )
    if concentrated and "grew" not in chips and (rel is None or rel < VOLUME_MOVE):
        return "concentrated"
    if (detail.get("lens") or {}).get("id") == SHORT:
        return "falls_short"
    return "default"


def detail(
    project, topic: Topic, *, window, compare: str, measure_id: str, unit_ids
) -> dict:
    """E10's result for ``topic`` over ``window`` (narrowed to ``unit_ids``
    when the hub filters narrow), compared as ``compare``."""
    ctx = _Context(
        project,
        topic,
        window=window,
        compare=compare,
        measure_id=measure_id,
        unit_ids=unit_ids,
    )
    if topic.status == TopicStatus.MERGED:
        return _minimal_merged(ctx)
    row = _topic_row(ctx)
    result = _envelope(ctx, row)
    signals = _safe("signals", {}, _signals, ctx)
    row["silent_failure"] = _safe(
        "silent_failure", False, _silent_failure, ctx, signals
    )
    goal = _safe("goal", {}, _goal, ctx)
    result.update(
        goal=goal.get("goal"),
        measure_average=goal.get("measure_average"),
        metrics=_safe("metrics", [], _metrics, ctx, row),
        series=_safe("series", [], _series, ctx),
        markers=_safe("markers", [], _markers, ctx),
        alert=_safe("alert", None, _alert, ctx),
        subtopics=_safe("subtopics", [], _subtopics, ctx),
        cross_lens=_safe("cross_lens", [], _cross_lens, ctx),
        signals=signals,
        concentration=_safe("concentration", [], _auto_concentration, ctx),
    )
    result["story"] = story_of(result)
    return result


def concentration_card(
    project,
    topic: Topic,
    *,
    prop: dict,
    kind: str,
    window,
    measure_id: str,
    unit_ids,
    filters,
) -> dict:
    """One "Which groups" card for an attribute the person picked (E10b).
    An incidence card keeps its kind; a measure card needs the split."""
    if topic.status == TopicStatus.MERGED:
        return _card(kind, prop)
    ctx = _Context(
        project,
        topic,
        window=window,
        compare="none",
        measure_id=measure_id,
        unit_ids=unit_ids,
        filters=filters,
    )
    if kind == "incidence":
        return _strip(_incidence_card(ctx, prop))
    card = _measure_card(ctx, prop, filters=filters)
    if card is None:
        return _card("measure", prop, note="This breakdown is not available yet.")
    return card


def topic_units(
    project, topic: Topic, *, window, unit_ids, limit: int = UNITS_LIMIT
) -> dict:
    """The topic's unit ids in the window, newest first (E10u)."""
    store = _store()
    config = TopicConfig.objects.filter(project=project).first()
    rows = store.assignments(
        project,
        topic.lens,
        window=window,
        topic_ids=[str(topic.id)],
        unit_ids=unit_ids,
        include_other=False,
    ).order_by("-started_at")
    ids = [
        str(unit_id) for unit_id in rows.values_list("unit_id", flat=True)[: limit + 1]
    ]
    return {
        "unit": _config_unit(config),
        "unit_ids": ids[:limit],
        "truncated": len(ids) > limit,
    }
