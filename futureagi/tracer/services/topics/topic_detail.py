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
``goal``, ``goal_why`` and ``measure_average`` (the goal the change cards
suggest for a rate and why, none on the falls-short lens whose cards count,
and the measure over every unit in scope), ``count_goal`` (that lens's goal
on the units a day), ``errors`` (the units that logged an error),
``route`` (a cheaper model already serving a well-served request as well),
``outcome_labels`` (the outcome buckets in the project's words) and
``series_days`` (the series always spans the 14 days to the window's end,
whatever the window).
"""

from __future__ import annotations

import bisect
import contextvars
import hashlib
import importlib
import json
import math
import threading
from contextlib import nullcontext
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any

import structlog
from django.core.cache import cache
from django.db.models import (
    Avg,
    Case,
    Count,
    F,
    FloatField,
    Func,
    IntegerField,
    Q,
    Sum,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, NullIf
from django.utils.dateparse import parse_datetime

from tracer.models.monitor import UserAlertMonitor
from tracer.models.topics import Topic, TopicConfig, TopicStatus
from tracer.serializers.topics import BUILTIN_LENSES
from tracer.services.topics import freshness, growth, measures, night, pg_memory
from tracer.services.topics.alerts import ALERT_ORDER
from tracer.services.topics.alerts import status_of as alert_status
from tracer.services.topics.measures import error_q, signal_q
from tracer.services.topics.stats import apart, fisher_p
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
# store.TOOK: an added topic's note of where its sessions came from.
TOOK_NOTE = "took"

SERIES_DAYS = 14
# A page is kept per exact window and request, keyed by the newest read and
# the topics, so its life only bounds what neither catches (as the Topics
# list's copy, analytics.OVERVIEW_CACHE_S). The list links its topics with
# windows that end on the hour, so a page opened again within the hour is
# read from the copy.
DETAIL_CACHE_S = 600
DETAIL_CACHE_PREFIX = "topics-detail:v2"
# The scope's summary (every unit of the project in the window), shared by
# every topic's page of the same window.
SCOPE_CACHE_PREFIX = "topics-detail-scope:v2"
# The page's first part (``part="head"``): the topic's row, its number strip
# and its chips, read without the sections below them (the trend and its
# release marks, the sub-topics, the other grouping and Which groups), so
# the header and the strip show while those read. Its result says
# ``partial``; the whole page (``part="all"``) is read beside it.
PART_ALL = "all"
PART_HEAD = "head"
PARTS = (PART_ALL, PART_HEAD)
COMPARE_DAYS = {"prev7": 7, "prev30": 30}
# With no compare, the goal reads the period before as the change cards do:
# the 7 days before a window of up to 8 days, else the 30 days before.
GOAL_WEEK_DAYS = 8
# A rate moves when it changes by 3 points and the change is significant. A
# change of money, time or a score is not tested, so it is none, whatever its
# size (the prototype coloured one from 8%, topic.js 1033-1038). On a
# falls-short topic, a volume that grew or is fading takes a tone, by the rule
# the topic's row says it by (``growth``).
RATE_POINTS = 0.03
MIN_N = 30
# A cheaper route is offered only when it saves at least this share of the
# cost a unit (new: the prototype's routes save 52-68%).
ROUTE_MIN_SAVING = 0.2
# A sub-topic is worse at a rate 10 points behind its topic's, or more, where
# chance does not give it (``_worse_subs``).
SUB_WORSE_POINTS = 0.10
# Cross lens: a topic of the other lens is "high" at twice its usual share
# and at least 10% of this one.
CROSS_TOP = 4
# The catch-all topic's name (any case), left out of the other lens's bars.
OTHER_TOPIC_NAME = "other"
CROSS_MIN_SHARE = 0.10
# Implicit signals (SPEC.md:92).
SIGNAL_KEYS = ("reasked", "corrected", "left_mid", "asked_human")
# A silent failure, by the Topics list's rule (``analytics.silent_signal``):
# some signal at twice the project's rate and 10 points above it, with
# errors logged on at most 2% of the units.
SILENT_LIFT = 2.0
SILENT_POINTS = 0.10
SILENT_MAX_ERRORS = 0.02
# Which groups.
MAX_CARDS = 3
# The attributes a lone Which groups card may get beside it, read in the
# cards' one batch.
SPARE_ATTRIBUTES = 2
TOP_VALUES = 10
# A value with fewer units than this, project-wide, names those units (an order
# id, a ticket number) and not a group of them.
GROUP_MIN_UNITS = 3
HIGH_CARDINALITY = 50
NUMBER_SAMPLE = 50_000
INCIDENCE_RATIO = 2.0
AUTO_SKIP = frozenset({"model", "provider"})
FALLBACK_KEYS = ("prompt_version", "service_version", "environment", "tool_name")
# The stored attribute keys read when looking up a key named in another case.
KEY_SCAN = 500
# A key picked in another case is looked up in the topic's newest units, at
# most this many, and the stored key kept this long.
KEY_SAMPLE = 2000
STORED_KEY_TTL_S = 600
# Keys that name the user: one value per user, so a card never groups by
# them ("Differs per topic · use Split by").
USER_KEYS = frozenset({"user", "user_id", "user.id", "enduser.id"})
FALLBACK_LABELS = {
    "prompt_version": "Prompt version",
    "service_version": "Service version",
    "environment": "Environment",
    "tool_name": "Tool",
    "user": "User",
    "user_id": "User",
    "user.id": "User",
    "enduser.id": "User",
}
OTHER = "__other__"
UNSET = "__unset__"
OTHER_LABEL = "Other"
UNSET_LABEL = "Not set"
UNITS_LIMIT = 5000
# How many units a filter keeps for the topic page to pick its own out first
# (``_Context.own_ids``): fewer are bound one by one anyway
# (``store.ID_ARRAY_MIN``). Picking 35,000 out of 157,000 took 1.0 to 1.3 s;
# more than OWN_IDS_MAX, not tried, are read as they are.
OWN_IDS_MIN = 1000
OWN_IDS_MAX = 250_000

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
    blank the page. A query the database had no shared memory for was
    already read again with parallel workers off where it failed
    (``pg_memory.parallel_fallback``, which ``detail`` reads under), so a
    part that still fails is left out at once."""
    try:
        return fn(*args, **kwargs)
    except Exception:  # noqa: BLE001 - empties only this section
        logger.warning("topic_detail_section_failed", section=section, exc_info=True)
        failed = _FAILED_PARTS.get()
        if failed is not None:
            failed.append(section)
        return empty


# The parts of the page being read that failed (``_safe``), so ``detail``
# keeps no copy of a page missing one.
_FAILED_PARTS: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "topic_detail_failed_parts", default=None
)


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
        return _share(qs, error_q(""))
    if measure_id.startswith("signal_"):
        return _share(qs, signal_q("", measure_id[len("signal_") :]))
    if measure_id in _FEELING_SHARES:
        felt = qs.exclude(feeling="")
        return _share(felt, Q(feeling=_FEELING_SHARES[measure_id]))
    if measure_id == "cost_per_session":
        return _metric_avg(qs, "cost_usd")
    if measure_id == "latency_p50":
        return _percentile(_metric_values(qs, "latency_ms"), 0.5)
    if measure_id == "latency_p95":
        return _percentile(_metric_values(qs, "latency_ms"), 0.95)
    if measure_id == "sentiment_avg":
        return qs.order_by().aggregate(v=Avg("sentiment"))["v"]
    return None


def _local_measured(measure_id: str, qs) -> int:
    """How many of the facts ``_local_value`` is over."""
    if measure_id in _FEELING_SHARES:
        qs = qs.exclude(feeling="")
    elif measure_id == "sentiment_avg":
        qs = qs.exclude(sentiment=None)
    elif measure_id in ("cost_per_session", "latency_p50", "latency_p95"):
        key = "cost_usd" if measure_id == "cost_per_session" else "latency_ms"
        qs = qs.annotate(mv=KeyTextTransform(key, "metrics")).exclude(mv=None)
    n: int = qs.count()
    return n


def measure_reading(measure_id: str, qs) -> tuple[Any, int]:
    """One number over a fact queryset and how many of the facts have a
    reading of it: measures.reading when installed, else the built-in
    reading."""
    measures = _optional("measures")
    if measures is not None:
        try:
            value, measured = measures.reading(measure_id, qs)
            return _number(value), measured
        except Exception:  # noqa: BLE001 - falls back to the built-in reading
            logger.warning("topic_detail_measure_value_failed", exc_info=True)
    return _number(_local_value(measure_id, qs)), _local_measured(measure_id, qs)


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
    """Whether a rate moved ≥3 points and significantly. Money, time and scores
    never do: nothing tells their change from chance. ``n1`` and ``n0`` are
    the units with a reading of the measure, however many there are."""
    if unit != "pct" or value is None or previous is None:
        return False
    if abs(value - previous) < RATE_POINTS:
        return False
    return _rate_change(value, n1, previous, n0)


def _chance(unit: str, value, previous, n1: int, n0: int) -> float | None:
    """The chance of a rate's change by itself (Fisher's test), as a row's
    ``q``; None for any other measure, which is not tested."""
    if unit != "pct" or value is None or previous is None:
        return None
    return fisher_p(round(value * n1), n1, round(previous * n0), n0)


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
def _ids_digest(unit_ids) -> str | None:
    """The name of the units the filters keep (``analytics.ids_digest``, made
    once a set: 157,000 ids take 0.2 s to sort), None for every unit."""
    analytics = _optional("analytics")
    named = getattr(analytics, "ids_digest", None)
    if named is not None:
        digest: str | None = named(unit_ids)
        return digest
    if unit_ids is None:
        return None
    return hashlib.sha1(
        "\n".join(sorted(str(u) for u in unit_ids)).encode(), usedforsecurity=False
    ).hexdigest()


_NOT_READ = object()


class _read_once(cached_property):
    """``functools.cached_property`` locked per page and part. Python 3.11's
    holds one lock per part for every page at once, so two people's pages
    reading the same part waited for each other. Here only the threads of
    one page reading the same part do: the later one finds the first one's
    value (the page reads its parts at once, ``_detail_body``)."""

    def __get__(self, instance, owner=None):
        if instance is None:
            return self
        name = self.attrname
        found = instance.__dict__.get(name, _NOT_READ)
        if found is not _NOT_READ:
            return found
        locks = instance.__dict__.setdefault("_read_once_locks", {})
        with locks.setdefault(name, threading.RLock()):
            found = instance.__dict__.get(name, _NOT_READ)
            if found is _NOT_READ:
                found = self.func(instance)
                instance.__dict__[name] = found
        return found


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
        # Whether the topic's own units are picked out of the filters' first
        # (``own_ids``): the whole page does, for its many reads of them.
        self.picks_own = False
        self.filters = list(filters or [])
        # What the topic's row read left behind (its series), once read.
        self.row_context: dict | None = None
        # The units the split suggestions read, for the cards (_card_batch).
        self.split_found: list = []

    @_read_once
    def store(self):
        return _store()

    @_read_once
    def stamp(self) -> str | None:
        """The lens's ``analytics.data_stamp`` (the newest read, the taxonomy
        version and the topics), or None without the analytics."""
        analytics = _optional("analytics")
        if analytics is None or not hasattr(analytics, "data_stamp"):
            return None
        try:
            stamp: str = analytics.data_stamp(
                analytics._latest_read(self.project),
                analytics._taxonomy_version(self.project, self.lens),
                analytics.topics_stamp(self.project, self.lens),
            )
        except Exception:  # noqa: BLE001 - read without the shared copies
            logger.warning("topic_detail_stamp_unread", exc_info=True)
            return None
        return stamp

    @_read_once
    def measure(self) -> dict:
        return measure_meta(self.project, self.lens, self.measure_id)

    @_read_once
    def cw(self) -> dict:
        if self.compare == "none":
            return _local_compare(self.window, "none")
        cw = compare_window(self.project, self.window, self.compare)
        if cw.get("scale", 1.0) >= 1.0:
            return cw
        # Set against the days the 30 hold, as the topic's row is.
        try:
            held: dict = _optional("analytics")._held_scale(
                self.project, self.config, cw, self.window
            )
        except Exception:  # noqa: BLE001 - set against all 30 instead
            logger.warning("topic_detail_held_days_unread", exc_info=True)
            return cw
        return held

    def tells_growth(self, cw: dict) -> bool:
        """Whether more units than in the compare window ``cw`` are growth, as
        the topic's row says it (``first_seen.Seen.tells_growth``)."""
        seen = (self.row_context or {}).get("seen") or _seen(self.topic)
        told: bool = seen.tells_growth(cw)
        return told

    @property
    def volume(self) -> str | None:
        """Whether the topic grew or is fading, as its row says it
        (``growth.kind``); None without that read."""
        found: dict = (self.row_context or {}).get("volume") or {}
        return found.get(self.tid)

    @property
    def all_words(self) -> str:
        """What every unit together did meanwhile ("all sessions +65%"), or ""."""
        change = (self.row_context or {}).get("all_change")
        return growth.all_words(change, self.unit_label["many"])

    @_read_once
    def prev_window(self):
        cw = self.cw
        if cw.get("mode") == "none":
            return None
        start, end = _as_dt(cw.get("start")), _as_dt(cw.get("end"))
        if start is None or end is None or start >= end:
            return None
        return start, end

    @_read_once
    def member_ids(self) -> list[str]:
        """The topics whose units the page reads: the topic, and while a
        split of it sorts, its parts too. Its units sort into the parts at
        once, so the page keeps its numbers (its own and its parts'), as the
        Topics list keeps its count (``analytics._keep_split_counts``)."""
        if _splitting(self.topic):
            return [self.tid, *_split_parts(self.topic)]
        return [self.tid]

    @_read_once
    def own_ids(self):
        """The filters' units (``unit_ids``) as the topic's reads narrow to
        them: on the whole page, only those in the topic. The filters keep
        units of every topic (157,000 over two weeks of ten times the demo),
        and each of the page's twenty reads of this topic looked for all of
        them among every unit of the lens; the 35,000 in the topic are looked
        up by their own index. Read once, over every day the page reads
        (``read_window``). The filters' units as they are when they are few,
        when they are too many for picking to pay, and for the lens's own
        Other topic, which also counts units of other topics."""
        ids = self.unit_ids
        if (
            not self.picks_own
            or ids is None
            # Every unit there is (``scope.AllUnits``): nothing narrows.
            or getattr(ids, "window", None) is not None
            or not OWN_IDS_MIN < len(ids) <= OWN_IDS_MAX
        ):
            return ids
        analytics = _optional("analytics")
        catch_all = getattr(analytics, "catch_all", None)
        if catch_all is None or catch_all(self.project, self.lens) in self.member_ids:
            return ids
        kept = self.store.assignments(
            self.project,
            self.lens,
            window=read_window(self.window, self.cw),
            topic_ids=self.member_ids,
            unit_ids=ids,
        )
        # A set that keeps its name (``analytics.ids_digest``), as ``ids`` does.
        named = getattr(_optional("scope"), "UnitIds", set)
        return named(kept.order_by().values_list("unit_id", flat=True))

    def _assignments(self, window):
        return self.store.assignments(
            self.project,
            self.lens,
            window=window,
            topic_ids=self.member_ids,
            unit_ids=self.own_ids,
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

    @_read_once
    def asg_now(self):
        return self._assignments(self.window)

    @_read_once
    def facts_now(self):
        return self._facts(self.window, self.asg_now)

    @_read_once
    def units_now(self):
        """``facts_now`` as the topic's assignments joined to their facts: a
        read of every unit looks each fact up from its assignment, where
        ``facts_now`` makes the database match the window's facts to a list
        of the topic's."""
        return self.store.with_fact_scope(
            self.asg_now, self.project, self.window
        ).filter(fact__unit=self.unit)

    @_read_once
    def scope_now(self):
        return self._scope(self.window)

    @_read_once
    def asg_prev(self):
        return None if self.prev_window is None else self._assignments(self.prev_window)

    @_read_once
    def facts_prev(self):
        if self.prev_window is None:
            return None
        return self._facts(self.prev_window, self.asg_prev)

    def _measures_read(self) -> list[str]:
        """The measures the page reads on the topic's facts: its own, Ended
        badly on a falls-short topic and the cost per unit."""
        wanted = [self.measure_id]
        if self.lens == SHORT:
            wanted.append(ENDED_BADLY)
        wanted.append("cost_per_session")
        return list(dict.fromkeys(wanted))

    def _groups(self, window, lens: str, topic_ids) -> list[dict] | None:
        """The lens's units in the window counted by unit kind, topic and
        sub-topic (``analytics.topic_groups``), or None when the page's
        reads read the units: under hub filters, without the analytics, or
        where the hour counts cannot say."""
        analytics = _optional("analytics")
        read = getattr(analytics, "topic_groups", None)
        if read is None or self.unit_ids is not None or window is None:
            return None
        found: list[dict] | None = read(
            self.project, lens, window=window, topic_ids=topic_ids
        )
        return found

    @_read_once
    def groups_now(self) -> list[dict] | None:
        return self._groups(self.window, self.lens, self.member_ids)

    @_read_once
    def groups_prev(self) -> list[dict] | None:
        return self._groups(self.prev_window, self.lens, self.member_ids)

    def other_groups(self, lens: str) -> list[dict] | None:
        """Every topic of another lens over the window, counted so."""
        return self._groups(self.window, lens, None)

    def _users(self, window, assignments, groups: list[dict]) -> int:
        """The distinct users of the units ``groups`` counts: what they do
        not hold."""
        mine = [row for row in groups if row["unit"] == self.unit]
        if not mine:
            return 0
        alone = len(mine) == len(groups)
        raw = {row["topic_id"] for row in mine}
        if alone and len(raw) == 1 and len(self.member_ids) == 1:
            analytics = _optional("analytics")
            if (
                self.topic.status in OPEN_TOPICS
                and analytics.catch_all(self.project, self.lens) != self.tid
            ):
                # The topic's row counts the same users (its one raw topic
                # folded under it): one read for both.
                folded = analytics.shared_users(
                    self.project,
                    self.lens,
                    window=window,
                    unit_ids=None,
                    stamp=self.stamp,
                    topic_ids=[self.tid],
                    under=self.tid if self.topic.parent_id else None,
                )
                return int(folded.get(self.tid) or 0)
            # The Other topic's own units (its row also takes the hidden and
            # unsorted ones), and a topic with no row.
            found = analytics.topic_users(
                self.project, self.lens, self.tid, window=window, stamp=self.stamp
            )
            return int(found.get(raw.pop()) or 0)
        units = self.store.with_fact_scope(assignments, self.project, window)
        if not alone:
            units = units.filter(fact__unit=self.unit)
        users = units.exclude(fact__user_id="").order_by().values("fact__user_id")
        n: int = users.distinct().count()
        return n

    def _summary_of(self, window, assignments, facts, groups) -> dict:
        if groups is None:
            return _summary(facts, self._measures_read())
        users = self._users(window, assignments, groups)
        return _counted_summary(groups, self.unit, users, self._measures_read())

    @_read_once
    def summary_now(self) -> dict:
        return self._summary_of(
            self.window, self.asg_now, self.facts_now, self.groups_now
        )

    @_read_once
    def summary_prev(self) -> dict | None:
        if self.facts_prev is None:
            return None
        return self._summary_of(
            self.prev_window, self.asg_prev, self.facts_prev, self.groups_prev
        )

    @_read_once
    def summary_scope(self) -> dict:
        """Every unit in scope (the project, narrowed as the page is). The
        same for every topic of the project over the window, so it is kept
        under the lens's data stamp (``_scope_key``): another topic's page
        in the same window reads it from there instead of scanning the
        project again."""
        key = self._scope_key()
        if key is not None:
            try:
                kept = cache.get(key)
            except Exception:  # noqa: BLE001 - a cache outage only costs a read
                kept = None
            if isinstance(kept, dict) and "n" in kept:
                freshness.note_kept(kept, DETAIL_CACHE_S)
                return kept
        with freshness.building() as made_of:
            found = self._counted_scope() or self._filtered_scope()
            if found is None:
                found = _summary(self.scope_now, [self.measure_id], scope=True)
        if key is not None:
            try:
                cache.set(key, made_of.entry(**found), made_of.life(DETAIL_CACHE_S))
            except Exception:  # noqa: BLE001 - a cache outage only costs a read
                logger.warning("topic_detail_scope_unkept", exc_info=True)
        return found

    def _counted_scope(self) -> dict | None:
        """The scope's summary off the counts every rate is read from
        (``analytics.unit_counts``: the hour counts, where they hold the
        window), with a measure those have no part of read beside them; None
        under hub filters, or where such a measure is better read in one pass
        with the units (no hour counts of the window)."""
        analytics = _optional("analytics")
        read = getattr(analytics, "unit_counts", None)
        if read is None or self.unit_ids is not None:
            return None
        derived = analytics.derived_parts(_parsed_measure(self.measure_id))
        if not derived and not analytics.totals_counted(self.project, self.window):
            return None
        counts = read(self.project, self.unit, self.window, None)
        row = {**counts, "n": int(counts.get("_units") or 0)}
        values = _counted_values(row, [self.measure_id])
        if self.measure_id not in values and row["n"]:
            values[self.measure_id] = self.own_reading(
                self.measure_id, self.window, self.scope_now
            )
        return {
            "n": row["n"],
            **{f"signal_{key}": int(row.get(f"s_{key}") or 0) for key in SIGNAL_KEYS},
            "values": values,
        }

    def _filtered_scope(self) -> dict | None:
        """The scope's summary under hub filters, with how many units the
        compare window held (``before``), which the topic's row sets its growth
        against. The filters' ids are of both windows, so one pass over their
        units tells both apart; the compare window's own was as long again.
        None without filters or a compare window, or where the two overlap (a
        release's): the window is then read by itself."""
        now, before = self.window, self.prev_window
        if self.unit_ids is None or before is None or before[1] > now[0]:
            return None
        units = (
            self._scope((before[0], now[1]))
            .filter(Q(started_at__lt=before[1]) | Q(started_at__gte=now[0]))
            .annotate(
                in_window=Case(
                    When(started_at__gte=now[0], then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            )
        )
        annotations, measured, plans = _summary_plan(
            self.scope_now, [self.measure_id], scope=True
        )
        rows = units.order_by().values("in_window").annotate(**annotations, **measured)
        held = {row["in_window"]: row for row in rows}
        if 1 not in held:
            return None
        found = _summary_of_row(held[1], annotations, plans)
        return {**found, "before": int((held.get(0) or {}).get("n") or 0)}

    def _scope_key(self) -> str | None:
        """Where the scope's summary is kept: the project, the window, the
        units the filters keep, the measure and the lens's data stamp (which
        changes with any new read or topic change); under filters the compare
        window too (``_filtered_scope``). None without a stamp."""
        if self.stamp is None:
            return None
        units = _ids_digest(self.unit_ids)
        named = [_iso(self.window[0]), _iso(self.window[1]), units, self.measure_id]
        if units is not None and self.prev_window is not None:
            named += [_iso(moment) for moment in self.prev_window]
        raw = json.dumps(named, default=str)
        digest = hashlib.sha1(
            f"{self.stamp}:{raw}".encode(), usedforsecurity=False
        ).hexdigest()
        return f"{SCOPE_CACHE_PREFIX}:{self.project.id}:{self.unit}:{digest}"

    @_read_once
    def n_now(self) -> int:
        n: int = self.summary_now["n"]
        return n

    @_read_once
    def n_prev(self):
        return None if self.summary_prev is None else self.summary_prev["n"]

    @_read_once
    def n_scope(self) -> int:
        n: int = self.summary_scope["n"]
        return n

    @_read_once
    def n_before(self) -> int:
        """How many units in scope the compare window held; 0 where the window
        itself holds none, as nothing is set against it then."""
        if not self.n_scope or self.prev_window is None:
            return 0
        held = self.summary_scope.get("before")
        if held is None:
            counts = _optional("analytics")._prior_counts(
                self.project,
                self.lens,
                self.unit,
                self.prev_window,
                self.unit_ids,
                self.stamp,
            )
            held = counts.get("_units")
        return int(held or 0)

    def own_reading(self, measure_id: str, window, facts) -> tuple[Any, int]:
        """A measure over ``facts`` of the window, read by itself: of a
        measure stored under a key, from those that hold a reading of it
        (``analytics.holding``); with how many of them do."""
        analytics, measures = _optional("analytics"), _optional("measures")
        if analytics is not None and measures is not None:
            read = measures.resolve_thumbs(_parsed_measure(measure_id), facts)
            if read is not None:
                facts = analytics.holding(facts, self.project, read, window)
        return measure_reading(measure_id, facts)

    def reading_now(self, measure_id: str) -> tuple[Any, int]:
        """A measure over the topic's facts in the window (None without
        any), and how many of them have a reading of it: read in the page's
        one pass when it could be, else once."""
        if measure_id == self.measure_id:
            own: tuple[Any, int] = self._own_now
            return own
        return self._reading(measure_id, self.window, self.summary_now, self.facts_now)

    def reading_prev(self, measure_id: str) -> tuple[Any, int]:
        if measure_id == self.measure_id:
            own: tuple[Any, int] = self._own_prev
            return own
        return self._reading(
            measure_id, self.prev_window, self.summary_prev, self.facts_prev
        )

    def _reading(
        self, measure_id: str, window, summary: dict | None, facts
    ) -> tuple[Any, int]:
        """A measure from a summary of ``facts``, or read on its own when the
        summary could not hold it, and the units it is over; None over no
        units."""
        if not summary or not summary["n"]:
            return None, 0
        if measure_id in summary["values"]:
            found: tuple[Any, int] = summary["values"][measure_id]
            return found
        return self.own_reading(measure_id, window, facts)

    @_read_once
    def _own_now(self) -> tuple[Any, int]:
        return self._reading(
            self.measure_id, self.window, self.summary_now, self.facts_now
        )

    @_read_once
    def _own_prev(self) -> tuple[Any, int]:
        return self._reading(
            self.measure_id, self.prev_window, self.summary_prev, self.facts_prev
        )

    @property
    def measure_now(self):
        return self._own_now[0]

    @property
    def measure_prev(self):
        return self._own_prev[0]

    def sub_values(self, window, assignments, sub_ids) -> dict:
        """``{sub-topic id: the measure and the units it is over}`` over the
        window's units of the topic in each of ``sub_ids``, in one read: for a
        measure the topic's counts have no part of."""
        analytics, measures = _optional("analytics"), _optional("measures")
        units = self.store.with_fact_scope(
            assignments.filter(sub_topic_id__in=sub_ids), self.project, window
        ).filter(fact__unit=self.unit)
        read = measures.resolve_thumbs(
            _parsed_measure(self.measure_id), self._facts(window, assignments)
        )
        if read is None:
            return {}
        units = analytics.holding(units, self.project, read, window)
        rows = (
            units.order_by()
            .values("sub_topic_id")
            .annotate(**measures.aggregates(read, "fact__"))
        )
        return {str(row["sub_topic_id"]): _read_of(read, row) for row in rows}


def _outcomes(qs) -> dict:
    out = dict.fromkeys(BUCKETS, 0)
    for row in qs.order_by().values("outcome").annotate(n=Count("id")):
        out[OUTCOME_BUCKET.get(row["outcome"], "unclear")] += row["n"]
    return out


def _count_if(condition):
    return Sum(
        Case(
            When(condition, then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        )
    )


def _measure_plan(measure_ids, prefix: str, facts) -> tuple[dict, dict]:
    """``(annotations, plans)`` that read each measure inside a larger
    aggregate: the measures module's own aggregates, renamed per measure.
    Thumbs-down reads the page's attribute, or outside a page the one
    ``facts`` hold; without any it is planned with nothing to read. A measure
    the module refuses is left out and read on its own as before."""
    measures = _optional("measures")
    annotations: dict = {}
    plans: dict = {}
    if measures is None:
        return annotations, plans
    for index, measure_id in enumerate(measure_ids):
        try:
            parsed = measures.resolve_thumbs(measures.parse_id(measure_id), facts)
            if parsed is None:
                plans[measure_id] = None
                continue
            found = measures.aggregates(parsed, prefix)
        except ValueError:
            # A measure the module refuses: read on its own instead.
            continue
        except Exception:  # noqa: BLE001 - read on its own instead
            logger.warning(
                "topic_detail_measure_plan_failed", measure=index, exc_info=True
            )
            continue
        # No double underscore: Django reads one in a name as a lookup.
        tag = f"measure{index}_"
        annotations.update({tag + key: value for key, value in found.items()})
        plans[measure_id] = (parsed, tag)
    return annotations, plans


def _read_of(measure_id: str, row: dict) -> tuple[Any, int]:
    """A measure from a row of its aggregates, and how many units it is over."""
    measures = _optional("measures")
    value = _number(measures.from_aggregates(measure_id, row))
    return value, measures.readings(measure_id, row)


def _plan_values(row: dict, plans: dict) -> dict:
    """``{measure id: (value, the units it is over)}`` of planned measures."""
    values: dict = {}
    for measure_id, plan in plans.items():
        if plan is None:
            values[measure_id] = None, 0
            continue
        parsed, tag = plan
        part = {k[len(tag) :]: v for k, v in row.items() if k.startswith(tag)}
        values[measure_id] = _read_of(parsed, part)
    return values


def _summary(qs, measure_ids, *, scope: bool = False) -> dict:
    """One pass over a fact queryset for everything the page reads on it:
    how many units, each signal's count and the measures; on the topic's
    own facts also its users, the escalated, whether any was read with a
    model and whether any logged an error. The same numbers the page's
    separate counts gave."""
    annotations, measured, plans = _summary_plan(qs, measure_ids, scope=scope)
    row = qs.order_by().aggregate(**annotations, **measured)
    return _summary_of_row(row, annotations, plans)


def _summary_of_row(row: dict, annotations: dict, plans: dict) -> dict:
    """``_summary`` off a row of ``_summary_plan``'s aggregates."""
    out: dict = {key: int(row.get(key) or 0) for key in annotations}
    out["values"] = _plan_values(row, plans)
    return out


def _summary_plan(facts, measure_ids, *, scope: bool) -> tuple[dict, dict, dict]:
    """``(annotations, measured, plans)``: the aggregates of ``_summary``, those
    of the measures (``_measure_plan``) apart."""
    annotations: dict = {"n": Count("id")}
    for key in SIGNAL_KEYS:
        # A signal as every other read counts it, the hour counts among them:
        # the page's numbers do not depend on which of the two it read.
        annotations[f"signal_{key}"] = _count_if(signal_q("", key))
    if not scope:
        annotations.update(
            users=Count("user_id", distinct=True, filter=~Q(user_id="")),
            escalated=_count_if(Q(outcome="escalated")),
            model_read=_count_if(~Q(reading_mode="basic")),
            # Logged an error, as the Topics list counts it for its silent
            # failures (a shortfall the reading saw is not one).
            errored=_count_if(Q(metrics__error_count__gt=0)),
        )
    return annotations, *_measure_plan(measure_ids, "", facts)


def _counted_values(row: dict, measure_ids) -> dict:
    """``{measure id: (value, the units it is over)}`` of the measures a row
    of counts holds; the others are read on their own
    (``_Context.own_reading``)."""
    analytics = _optional("analytics")
    values = {}
    for measure_id in measure_ids:
        held, value, measured = analytics.group_value(_parsed_measure(measure_id), row)
        if held:
            values[measure_id] = _number(value), measured
    return values


def _total(rows: list[dict]) -> dict:
    """Rows of counts summed into one."""
    out: dict = {}
    for row in rows:
        for key, value in row.items():
            if key not in ("unit", "topic_id", "sub_topic_id") and value is not None:
                out[key] = out.get(key, 0) + value
    return out


def _counted_summary(groups: list[dict], unit: str, users: int, measure_ids) -> dict:
    """``_summary`` of a topic's units off their counts (``topic_groups``)
    and their distinct users."""
    row = _total([group for group in groups if group["unit"] == unit])
    counts = {
        "n": "n",
        "escalated": "o_escalated",
        "model_read": "model_read",
        "errored": "errored",
        **{f"signal_{key}": f"s_{key}" for key in SIGNAL_KEYS},
    }
    out: dict = {name: int(row.get(count) or 0) for name, count in counts.items()}
    out["users"] = users
    out["values"] = _counted_values(row, measure_ids)
    return out


def _sorting(topic):
    """The sort of a topic just added, while it runs: ``{done, total, pct}``.
    A sort that has started but not yet counted its units (a topic just
    tracked from Ask or Reports) reads 0 of 0, so the page shows it sorting
    rather than live, as the Topics list does (``analytics._sorting``)."""
    progress = getattr(topic, "sort_progress", None) or {}
    if not isinstance(progress, dict):
        return None
    if not progress.get("started_at") or progress.get("finished_at"):
        return None
    done = int(progress.get("done") or 0)
    total = int(progress.get("total") or 0)
    if total and done >= total:
        return None
    pct = round(done / total, 4) if total else 0.0
    return {"done": done, "total": total, "pct": pct}


def _split_parts(topic) -> list[str]:
    """The parts a split of the topic made, while it is being split."""
    ref = getattr(topic, "origin_ref", None)
    parts = ref.get("split_into") if isinstance(ref, dict) else None
    return [str(part) for part in parts or []]


def _splitting(topic) -> bool:
    """A topic split into parts that are still sorting: it stays on the
    list, sorting, until they finish (``resort._finish_splits``)."""
    return bool(_split_parts(topic)) and _sorting(topic) is not None


# The chip that names where a person's topic came from (``analytics``).
ORIGIN_CHIPS = {"insights": "from_reports", "review": "from_review", "ask": "from_ask"}


def _unsorted(topic) -> bool:
    """A person's topic whose sort finished without its sessions, as nothing
    could seed it here, as the Topics list reads it (``analytics._unsorted``):
    the page says so and offers Remove topic."""
    progress = getattr(topic, "sort_progress", None) or {}
    if not isinstance(progress, dict) or not progress.get("finished_at"):
        return False
    person = (getattr(topic, "origin", "") or "discovered") != "discovered"
    return person and progress.get("error") == "no_seed"


def _sorting_chips(row: dict, topic) -> list:
    """The row's chips with "sorting" and the topic's origin first while it
    sorts, or "unsorted" first once its sort found nothing to seed it, so its
    page says Couldn't sort rather than Live: the fallback row, read when the
    topic's window holds nothing yet, has none of its own."""
    chips = list(row.get("chips") or [])
    if not row.get("sorting"):
        if _unsorted(topic) and "unsorted" not in chips:
            chips.insert(0, "unsorted")
        return chips
    wanted = ["sorting"]
    origin = ORIGIN_CHIPS.get(getattr(topic, "origin", "") or "")
    if origin:
        wanted.append(origin)
    return wanted + [chip for chip in chips if chip not in wanted]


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
    total = ctx.n_scope
    value, read_now = ctx.reading_now(ctx.measure_id)
    previous, read_prev = ctx.reading_prev(ctx.measure_id)
    cost_total = _metric_sum(ctx.facts_now, "cost_usd") if n else None
    # Each of the units whose cost is known, as the list's row says it.
    cost_each = ctx.reading_now("cost_per_session")[0] if n else None
    return {
        "id": ctx.tid,
        "name": ctx.topic.name,
        "lens": ctx.lens,
        "parent_id": str(ctx.topic.parent_id) if ctx.topic.parent_id else None,
        "status": ctx.topic.status,
        "origin": ctx.topic.origin,
        "sessions": n,
        "share": _r4(n / total) if total else None,
        "users": ctx.summary_now["users"],
        "outcomes": _outcomes(ctx.facts_now),
        "feelings": None,
        "measure": {
            "value": _r4(value),
            "previous": _r4(previous),
            "delta": _r4(delta_of(value, previous, ctx.measure["unit"])),
            "q": _chance(ctx.measure["unit"], value, previous, read_now, read_prev),
            "significant": significant(
                ctx.measure["unit"], value, previous, read_now, read_prev
            ),
        },
        "cost": (
            {
                "total_usd": _r4(cost_total),
                "per_session_usd": _r4(cost_each),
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
    # The row's read also draws the measure a day (the page's series) and
    # takes the units in scope the page reads anyway, so neither is read
    # twice.
    context: dict[str, Any] = {
        "config": ctx.config,
        "daily_measure": True,
        # The units of every topic: the row's change is judged among theirs.
        "list_unit_ids": ctx.unit_ids,
    }
    if getattr(analytics, "_unit", None) and analytics._unit(ctx.config) == ctx.unit:
        if ctx.unit_ids is None:
            context["matched"] = ctx.n_scope
        else:
            # Under filters that is a pass over their units: beside the row's
            # own reads, not ahead of them.
            context["matched_of"] = lambda: ctx.n_scope
            context["before_of"] = lambda: ctx.n_before
    # Read on the lens's data stamp, the row's grouped reads run at once and
    # share the Topics list's copies of the same window.
    if ctx.stamp is not None:
        context["stamp"] = ctx.stamp
    rows = analytics.topic_rows(
        ctx.project,
        ctx.lens,
        window=ctx.window,
        compare=ctx.compare,
        measure_id=ctx.measure_id,
        unit_ids=ctx.own_ids,
        # The filters' units are read over the compare window too
        # (``read_window``): the row's change and its Got worse, Grew and
        # Fewer chips are set against those of them that started in it.
        prev_unit_ids=ctx.own_ids,
        topic_ids=[ctx.tid],
        # The why link is looked up on every request (``_attach_why``).
        with_why=False,
        _context=context,
    )
    ctx.row_context = context
    for row in rows or []:
        if str(row.get("id")) == ctx.tid:
            return dict(row)
    return None


def _seen(topic):
    from tracer.services.topics import first_seen

    return first_seen.read(topic.project_id, topic.lens, [topic.id])


def _seen_at(topic) -> str | None:
    """When the topic was first seen: when its first session started."""
    at = _seen(topic).of(topic.id)
    return None if at is None else at.isoformat()


def _topic_row(ctx) -> dict:
    # A topic being split reads its own and its parts' units (``member_ids``):
    # its row is built from those, as the list's one-topic read would see
    # only its own, which have already sorted into the parts.
    row = (
        _fallback_row(ctx)
        if len(ctx.member_ids) > 1
        else _safe("topic_row", None, _analytics_row, ctx) or _fallback_row(ctx)
    )
    root_cause = getattr(ctx.topic, "root_cause", None) or None
    row.update(
        description=ctx.topic.description or "",
        first_seen_at=row.get("first_seen_at") or _seen_at(ctx.topic),
        origin_ref=_shown_ref(ctx.topic),
        merged_into=None,
        hidden=ctx.topic.status == TopicStatus.HIDDEN,
        human_locked=bool(ctx.topic.human_locked),
        expected_handoff=bool(getattr(ctx.topic, "expected_handoff", False)),
        root_cause=root_cause if isinstance(root_cause, dict) and root_cause else None,
    )
    row.setdefault("chips", [])
    if row.get("sorting") is None:
        row["sorting"] = _sorting(ctx.topic)
    row["chips"] = _sorting_chips(row, ctx.topic)
    row.setdefault("why", None)
    return row


def _shown_ref(topic) -> dict:
    """The topic's origin_ref without the note of where an added topic's
    sessions came from: it serves its undo only, and can name thousands of
    sessions."""
    ref = topic.origin_ref if isinstance(topic.origin_ref, dict) else {}
    return {key: value for key, value in ref.items() if key != TOOK_NOTE}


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
        "first_seen_at": _seen_at(topic),
        "origin_ref": _shown_ref(topic),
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
        "goal_why": None,
        "goal_behind": None,
        "count_goal": None,
        "measure_average": None,
        "errors": None,
        "route": None,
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


def _measure_cell(
    ctx, cell_id, label, measure_id, unit, higher, row=None, **extra
) -> dict:
    """``row``, the topic's: its measure is the cell's, so whether the change
    is real is said as the row says it, and with it the Topics list."""
    compare_on = ctx.facts_prev is not None
    value, read_now = ctx.reading_now(measure_id)
    previous, read_prev = ctx.reading_prev(measure_id) if compare_on else (None, 0)
    judged = (row or {}).get("measure") or {}
    return _cell(
        cell_id,
        label,
        value,
        previous,
        unit,
        higher_is_better=higher,
        compare_on=compare_on,
        is_significant=(
            judged["significant"]
            if judged.get("value") is not None and "significant" in judged
            else significant(unit, value, previous, read_now, read_prev)
        ),
        **extra,
    )


def _people_label(ctx) -> str:
    """Who the units are for, as the project counts them: callers of a voice
    project's calls, developers of a project's runs, else users."""
    if getattr(ctx.project, "source", "") == "simulator":
        return "Callers"
    return "Developers" if ctx.unit_label.get("many") == "runs" else "Users"


def _metrics(ctx, row: dict) -> list[dict]:
    short = ctx.lens == SHORT
    compare_on = ctx.facts_prev is not None
    n_now, n_prev = ctx.n_now, ctx.n_prev or 0
    # A compare longer than the window (a week against the 30 days before)
    # sets its count down to the window's length, so the two compare. Rates
    # keep the compare's own counts.
    scale = (ctx.cw or {}).get("scale")
    scaled = isinstance(scale, int | float) and 0 < scale != 1

    def before(count):
        """A count of the compare window as long as the window's."""
        return round(count * scale) if scaled and count is not None else count

    units_before = before(n_prev)
    words = ctx.unit_label
    cells = []

    # 1. Units: only a falls-short topic's volume takes a tone. More than in a
    # part of the period before is no change, of them or of their users.
    rel = (n_now / units_before - 1) if compare_on and units_before else None
    whole = not rel or rel < 0 or ctx.tells_growth(ctx.cw)
    if not whole:
        rel = None
    # The tone goes with the change shown: grew and up, or fading and down.
    moved = rel and ctx.volume == (growth.GROWN if rel > 0 else growth.FADING)
    meanwhile = ctx.all_words if rel is not None else ""
    cells.append(
        _cell(
            "sessions",
            capitalised(words["many"]),
            n_now,
            units_before or None,
            "count",
            higher_is_better=not short,
            compare_on=compare_on,
            is_significant=short and bool(moved),
            delta=rel,
            hint=meanwhile or None,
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
                row=row if ctx.measure_id == ENDED_BADLY else None,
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
                row=row,
                why=row.get("why"),
                why_metric=ctx.measure_id,
            )
        )
    # 4. Users (callers on a voice project, developers on a project of runs);
    # never coloured.
    users_now = ctx.summary_now["users"]
    users_prev = ctx.summary_prev["users"] if compare_on else None
    cells.append(
        _cell(
            "users",
            _people_label(ctx),
            users_now,
            # Distinct users over a longer span do not scale to the window's
            # length, so they are not set against it.
            None if scaled else users_prev or None,
            "count",
            higher_is_better=True,
            compare_on=compare_on,
            delta=_AUTO if whole else None,
        )
    )
    # 5. Escalated: the count, moved by its rate in points. A topic with no
    # units before has nothing to compare with (the page says New), as its
    # other counts.
    escalated_now = ctx.summary_now["escalated"]
    escalated_prev = ctx.summary_prev["escalated"] if compare_on and n_prev else None
    rate_now = escalated_now / n_now if n_now else None
    rate_prev = (
        escalated_prev / n_prev if escalated_prev is not None and n_prev else None
    )
    cells.append(
        _cell(
            "escalated",
            "Escalated",
            escalated_now,
            before(escalated_prev),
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
def _bad_count(point: dict) -> int | None:
    """The units that ended badly on a day: its Ended badly share times its
    units (None on a day with no reading)."""
    share = point.get("measure")
    if share is None:
        return None
    return round(float(share) * int(point.get("sessions") or 0))


def _daily_points(ctx, measure_id: str) -> list[dict]:
    """The topic's 14 days to the window's end on ``measure_id``; kept under
    the lens's data stamp when it has one, so a read ahead serves it."""
    analytics = _optional("analytics")
    if analytics is None:
        return []
    end = ctx.window[1]
    stamp = {"_stamp": ctx.stamp} if ctx.stamp is not None else {}
    found = analytics.daily(
        ctx.project,
        ctx.lens,
        [ctx.tid],
        window=(end - timedelta(days=SERIES_DAYS), end),
        measure_id=measure_id,
        unit_ids=ctx.own_ids,
        **stamp,
        **({"under": ctx.tid} if ctx.topic.parent_id else {}),
    )
    return (found or {}).get(ctx.tid) or []


def _series(ctx) -> list[dict]:
    """The 14 days to the window's end: units, the measure with how many of
    the units it was read from (``readings``), and how many units ended badly that day (the transcript's "Ended badly · N this week"
    card), read from the same daily aggregate on Ended badly, so a second
    read only when the page's measure is another one."""
    if _optional("analytics") is None:
        return []

    def daily(measure_id):
        return _daily_points(ctx, measure_id)

    # The topic's row read the same 14 days with the measure (same topic,
    # units and end); a hidden topic has no row, so its days are read here.
    row_series = (ctx.row_context or {}).get("series")
    if row_series is not None and ctx.tid in row_series:
        points = row_series.get(ctx.tid) or []
    else:
        points = daily(ctx.measure_id)
    if ctx.measure_id == ENDED_BADLY:
        bad_points = points
    else:
        bad_points = _safe("series_ended_badly", [], daily, ENDED_BADLY)
    bad = {_iso(point.get("date")): _bad_count(point) for point in bad_points}
    return [
        {
            "date": _iso(point.get("date")),
            "sessions": int(point.get("sessions") or 0),
            "measure": _r4(point.get("measure")),
            "readings": point.get("readings"),
            "ended_badly": bad.get(_iso(point.get("date"))),
        }
        for point in points
    ]


def _markers(ctx, behind: bool = False) -> list[dict]:
    """The releases over the chart's days, each saying whether this topic is
    clearly worse on it, then the changes marked as expected over the same
    days (kind ``expected``), which every chart of the project draws as a
    break. ``behind``: for a page answered with its last build
    (``release_attribution.attribute``)."""
    attribution = _optional("release_attribution")
    end = ctx.window[1]
    window = (end - timedelta(days=SERIES_DAYS), end)
    found = (
        attribution.attribute(
            ctx.project,
            ctx.lens,
            ctx.tid,
            window=window,
            measure_id=ctx.measure_id,
            **({"behind": True} if behind else {}),
        )
        if attribution is not None
        else []
    )
    releases = [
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
    return releases + _expected_marks(ctx.project, window, ctx.measure_id)


@measures.one_votes_measure
def read_markers_ahead(project, topic, *, window, measure_id: str) -> None:
    """Works out the page's release marks (``_markers``) into their copy:
    they are of the topic's every unit, whatever the hub filters keep, so a
    filtered page starts them beside its filters' read rather than after it.
    The page asked for in the meantime waits for them
    (``release_attribution.attribute``). Never raises."""
    ctx = _Context(
        project,
        topic,
        window=window,
        compare="none",
        measure_id=measure_id,
        unit_ids=None,
    )
    _safe("markers", [], _markers, ctx)


# At most this many changes marked as expected are drawn on one chart.
EXPECTED_MARKS = 5


def _explained_measure(asked) -> str | None:
    """The topic measure id an explanation's request is about (``eval:<id>``
    for an eval's own number), or None for any other number."""
    metric = (asked or {}).get("metric") if isinstance(asked, dict) else None
    if not isinstance(metric, dict) or not metric.get("id"):
        return None
    if metric.get("type") == "topic_measure":
        return str(metric["id"])
    if metric.get("type") == "eval_metric":
        return f"eval:{metric['id']}".lower()
    return None


def _expected_marks(project, window, measure_id=None) -> list[dict]:
    """The project's changes marked as expected inside ``window``, newest
    last, named as the explainer named the change. A mark made on an
    explanation is drawn only on charts of the number that explanation is
    about (a Tone eval's step on the Tone charts, not on Resolution rate's);
    one with no explanation behind it on every chart."""
    from tracer.models.why import EXPECTED, ChangeMarker, WhyExplanation

    start, end = window
    rows = list(
        ChangeMarker.no_workspace_objects.filter(
            project=project, kind=EXPECTED, at__gte=start, at__lt=end
        )
        .order_by("-at")
        .values("id", "name", "at", "metadata")[: EXPECTED_MARKS * 4]
    )
    explained = {}
    for row in rows:
        metadata = row["metadata"] if isinstance(row["metadata"], dict) else {}
        if metadata.get("explanation_id"):
            explained[row["id"]] = str(metadata["explanation_id"])
    measures = {}
    if explained and measure_id:
        # One read for every mark's explanation.
        measures = {
            str(found["id"]): _explained_measure(found["request"])
            for found in WhyExplanation.no_workspace_objects.filter(
                project=project, id__in=set(explained.values())
            ).values("id", "request")
        }
    wanted = str(measure_id or "").lower()

    def drawn(row) -> bool:
        explanation_id = explained.get(row["id"])
        if not explanation_id or not measure_id or explanation_id not in measures:
            return True
        about = measures[explanation_id]
        return about is not None and about.lower() == wanted

    rows = [row for row in rows if drawn(row)][:EXPECTED_MARKS]
    marks = []
    for row in reversed(rows):
        metadata = row["metadata"] if isinstance(row["metadata"], dict) else {}
        name = str(metadata.get("display_name") or row["name"] or "")
        marks.append(
            {
                "id": str(row["id"]),
                "name": name,
                "at": _iso(row["at"]),
                "kind": EXPECTED,
                "attributed": False,
                "rule": None,
            }
        )
    return marks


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

    # The default alert saves two monitors, a drop below N% and a growth in
    # a day, both under the page's measure: the measure line one leads, so
    # the chart draws "Alert below N%" and the alert view its goal mark,
    # whichever was saved last (newest first breaks ties).
    def rank(monitor):
        filters = monitor.filters or {}
        kind = filters.get("kind")
        return (
            filters.get("measure") != ctx.measure_id,
            ALERT_ORDER.index(kind) if kind in ALERT_ORDER else len(ALERT_ORDER),
        )

    chosen = min(monitors, key=rank)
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
    if not facts.exists():
        return None
    return ctx.own_reading(ctx.measure_id, (start, end), facts)[0]


def _goal_before(ctx, changes) -> str:
    """The level a goal goes back to, as its reason names it, in the change
    cards' words (``changes.goal_before_words``) so the overview and this
    page say the same: "before Prompt v2.4" against a release, "of the week
    before" against the 7 days before, and with no compare the period the
    goal reads ("of the 7 days before")."""
    if ctx.compare != "none":
        words = getattr(changes, "goal_before_words", None)
        if words is not None:
            return str(words(ctx.window, ctx.cw))
    return f"of the {COMPARE_DAYS[goal_compare(ctx.window)]} days before"


def _count_previous(ctx, per: float):
    """The topic's units a day in the window before, as the change cards
    count them: the compare window's, or with no compare the period the
    goal reads (``goal_compare``). None with none before, or with fewer than
    ``per`` in a part of it, which is no level to go back to."""
    if ctx.compare != "none":
        cw = ctx.cw
        start, end = ctx.prev_window or (None, None)
        n = ctx.n_prev
    else:
        cw = compare_window(ctx.project, ctx.window, goal_compare(ctx.window))
        start, end = _as_dt(cw.get("start")), _as_dt(cw.get("end"))
        n = (
            ctx._facts((start, end), ctx._assignments((start, end))).count()
            if start is not None and end is not None and start < end
            else None
        )
    if not n or start is None or end is None:
        return None
    days = max(1.0, (end - start).total_seconds() / 86400)
    previous = n / (cw.get("days_with_data") or days)
    return previous if previous >= per or ctx.tells_growth(cw) else None


def _count_goal(ctx, changes) -> dict | None:
    """On the falls-short lens, the goal the change cards set on the units a
    day (``changes.count_goal``): ``{now, previous, goal, why}``."""
    if ctx.lens != SHORT or not ctx.n_now:
        return None
    days = max(1.0, (ctx.window[1] - ctx.window[0]).total_seconds() / 86400)
    per = ctx.n_now / days
    previous = _count_previous(ctx, per)
    goal = changes.count_goal(per, previous)
    if goal is None:
        return None
    return {
        "now": round(per, 2),
        "previous": round(previous, 2) if previous is not None else None,
        "goal": goal,
        "why": changes.count_goal_why(per, previous, before=_goal_before(ctx, changes)),
    }


def _goal(ctx) -> dict:
    """``{"goal", "goal_why", "goal_behind", "count_goal",
    "measure_average"}`` for this window and these filters.

    The average is the selected measure over every unit in scope (the
    project, narrowed as the page is). The goal is the one the change cards
    suggest for a rate (``changes.rate_goal``): back to the level before a
    drop of 5 points or more, else up to that average, else 5 points better
    than now, with the reason its tooltip gives (``goal_why``) and whether the
    topic is behind where it was or the project (``goal_behind``): a goal is
    always ahead of today, so being under it says nothing by itself. No goal
    for any other measure, on the falls-short lens (its cards set their goal
    on the units a day: ``count_goal``), or without the changes module.
    """
    out: dict[str, Any] = {
        "goal": None,
        "goal_why": None,
        "goal_behind": None,
        "count_goal": None,
        "measure_average": None,
    }
    if not ctx.n_now:
        return out
    average, _ = ctx._reading(
        ctx.measure_id, ctx.window, ctx.summary_scope, ctx.scope_now
    )
    out["measure_average"] = _r4(average)
    changes = _optional("changes")
    if changes is None:
        return out
    if ctx.lens == SHORT:
        out["count_goal"] = _count_goal(ctx, changes)
        return out
    if ctx.measure["unit"] != "pct":
        return out
    previous = _goal_previous(ctx)
    higher = bool(ctx.measure["higher_is_better"])
    out["goal"] = _r4(changes.rate_goal(ctx.measure_now, previous, average, higher))
    out["goal_why"] = changes.rate_goal_why(
        ctx.measure_now,
        previous,
        average,
        higher,
        many=ctx.unit_label["many"],
        before=_goal_before(ctx, changes),
    )
    if out["goal"] is not None:
        out["goal_behind"] = changes.behind(ctx.measure_now, previous, average, higher)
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
def _worse_subs(ctx, read: list[tuple[float | None, int]]) -> list[bool]:
    """Whether each sub-topic, ``(its measure, the units with a reading of
    it)``, is clearly worse than its topic: SUB_WORSE_POINTS or more behind it
    on MIN_N units or more, and by more than chance gives against the rest of
    the topic. Money, time and scores never are: nothing tests them."""
    whole, total = ctx.reading_now(ctx.measure_id)
    if ctx.measure["unit"] != "pct" or whole is None:
        return [False] * len(read)
    sign = 1 if ctx.measure["higher_is_better"] else -1
    every = round(whole * total)
    tables = []
    for value, n in read:
        k = round((value or 0) * n)
        tables.append((k, n, every - k, total - n))
    return [
        told
        and n >= MIN_N
        and value is not None
        and sign * (whole - value) >= SUB_WORSE_POINTS - 1e-9
        for (value, n), told in zip(read, apart(tables), strict=True)
    ]


def _sub_groups(asg, facts, sub_ids, measure_id: str) -> dict | None:
    """{sub-topic id: {"n", "outcomes", "value"}} (the value with the units
    it is over) over one window in one read: the sub-topics' assignments
    whose facts are the page's. A fact has one live assignment a lens, so its
    rows count the facts. None when the measure can't be read inside it (read
    per sub-topic instead)."""
    annotations, plans = _measure_plan([measure_id], "fact__", facts)
    if measure_id not in plans:
        return None
    for outcome in OUTCOME_BUCKET:
        annotations[f"outcome_{outcome}"] = _count_if(Q(fact__outcome=outcome))
    rows = (
        asg.filter(sub_topic_id__in=sub_ids, fact_id__in=facts.values("id"))
        .order_by()
        .values("sub_topic_id")
        .annotate(n=Count("id"), **annotations)
    )
    out = {}
    for row in rows:
        n = int(row["n"] or 0)
        outcomes = dict.fromkeys(BUCKETS, 0)
        known = 0
        for outcome, bucket in OUTCOME_BUCKET.items():
            count = int(row.get(f"outcome_{outcome}") or 0)
            outcomes[bucket] += count
            known += count
        # An outcome the page has no bucket for counts as unclear.
        outcomes["unclear"] += n - known
        out[str(row["sub_topic_id"])] = {
            "n": n,
            "outcomes": outcomes,
            "value": _plan_values(row, plans)[measure_id] if n else (None, 0),
        }
    return out


def _counted_sub_groups(groups, unit: str, sub_ids, measure_id: str) -> dict | None:
    """``_sub_groups`` off the topic's counts (``topic_groups``), without the
    ``"value"`` of a measure they have no part of; None where they do not
    hold the topic."""
    if groups is None:
        return None
    wanted = {str(sub_id) for sub_id in sub_ids}
    by_sub: dict[str, list[dict]] = {}
    for group in groups:
        sub = str(group["sub_topic_id"] or "")
        if group["unit"] == unit and sub in wanted:
            by_sub.setdefault(sub, []).append(group)
    out = {}
    for sub, rows in by_sub.items():
        row = _total(rows)
        n = int(row["n"])
        outcomes = {bucket: int(row.get(f"o_{bucket}") or 0) for bucket in BUCKETS}
        # An outcome the page has no bucket for counts as unclear.
        outcomes["unclear"] += n - sum(outcomes.values())
        out[sub] = {"n": n, "outcomes": outcomes}
        values = _counted_values(row, [measure_id])
        if measure_id in values:
            out[sub]["value"] = values[measure_id]
    return out


def _subtopics(ctx) -> list[dict]:
    subs = list(
        Topic.objects.filter(
            project=ctx.project,
            lens=ctx.lens,
            parent=ctx.topic,
            status__in=OPEN_TOPICS,
        )
    )
    if not subs:
        return []
    ids = [sub.id for sub in subs]

    def read(groups, window, asg, facts) -> dict | None:
        counted = _counted_sub_groups(groups, ctx.unit, ids, ctx.measure_id)
        if counted is None:
            return _sub_groups(asg, facts, ids, ctx.measure_id)
        if any("value" not in group for group in counted.values()):
            values = ctx.sub_values(window, asg, ids)
            for sub, group in counted.items():
                group["value"] = values.get(sub, (None, 0))
        return counted

    # The window and the one before it, at once.
    reads: dict = {
        "now": lambda: read(ctx.groups_now, ctx.window, ctx.asg_now, ctx.facts_now)
    }
    if ctx.facts_prev is not None:
        reads["before"] = lambda: read(
            ctx.groups_prev, ctx.prev_window, ctx.asg_prev, ctx.facts_prev
        )
    found = _at_once(reads)
    now = found["now"]
    before = found.get("before") if now is not None else None
    if now is None or (ctx.facts_prev is not None and before is None):
        return _subtopics_one_by_one(ctx, subs)
    unit = ctx.measure["unit"]
    out: list[dict] = []
    readings: list[tuple] = []
    for sub in subs:
        found = now.get(str(sub.id)) or {}
        n = int(found.get("n") or 0)
        value, _ = reading = found["value"] if n else (None, 0)
        readings.append(reading)
        previous = None
        if before is not None:
            prior = before.get(str(sub.id)) or {}
            if prior.get("n"):
                previous, _ = prior["value"]
        out.append(
            {
                "id": str(sub.id),
                "name": sub.name,
                "sessions": n,
                "outcomes": found.get("outcomes") or dict.fromkeys(BUCKETS, 0),
                "measure": {
                    "value": _r4(value),
                    "delta": _r4(delta_of(value, previous, unit)),
                },
            }
        )
    for item, worse in zip(out, _worse_subs(ctx, readings), strict=True):
        item["worse"] = worse
    out.sort(key=lambda item: (-item["sessions"], item["name"]))
    return out


def _subtopics_one_by_one(ctx, subs) -> list[dict]:
    """Each sub-topic read on its own: the measure could not be read in one
    pass (no measures module, or one it refuses)."""
    unit = ctx.measure["unit"]
    out: list[dict] = []
    readings: list[tuple] = []
    for sub in subs:
        facts = ctx.facts_now.filter(
            id__in=ctx.asg_now.filter(sub_topic_id=sub.id).values("fact_id")
        )
        n = facts.count()
        value, _ = reading = measure_reading(ctx.measure_id, facts) if n else (None, 0)
        readings.append(reading)
        previous = None
        if ctx.facts_prev is not None:
            before = ctx.facts_prev.filter(
                id__in=ctx.asg_prev.filter(sub_topic_id=sub.id).values("fact_id")
            )
            if before.exists():
                previous, _ = measure_reading(ctx.measure_id, before)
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
            }
        )
    for item, worse in zip(out, _worse_subs(ctx, readings), strict=True):
        item["worse"] = worse
    out.sort(key=lambda item: (-item["sessions"], item["name"]))
    return out


def _cross_lens(ctx) -> list[dict]:
    other = SHORT if ctx.lens == WANT else WANT
    if other == ctx.lens or not _lens_on(ctx.config, other):
        return []
    others = ctx.store.assignments(
        ctx.project, other, window=ctx.window, unit_ids=None, include_other=False
    )

    def counted(facts) -> dict:
        return {
            str(row["topic_id"]): row["n"]
            for row in others.filter(fact_id__in=facts)
            .order_by()
            .values("topic_id")
            .annotate(n=Count("id"))
            if row["topic_id"] is not None
        }

    def in_topic_units() -> dict:
        # The topic's units by the other lens's topics. Its assignments name
        # them all when the counts say each is of the page's kind, so their
        # facts need not be read.
        if not ctx.n_now:
            return {}
        groups = ctx.groups_now
        if groups is not None and all(g["unit"] == ctx.unit for g in groups):
            return counted(ctx.asg_now.values("fact_id"))
        return counted(ctx.facts_now.values("id"))

    def in_scope() -> dict:
        groups = ctx.other_groups(other)
        if groups is None:
            return counted(ctx.scope_now.values("id"))
        out: dict[str, int] = {}
        for group in groups:
            if group["unit"] == ctx.unit:
                topic_id = str(group["topic_id"])
                out[topic_id] = out.get(topic_id, 0) + int(group["n"])
        return out

    # Every unit in scope and the topic's, at once (the first, the longer, is
    # read only to set against the second: it does not wait for the topic's
    # own count).
    found = _at_once({"base": in_scope, "topic": in_topic_units})
    n_topic = ctx.n_now
    in_topic = found["topic"]
    if not n_topic or not in_topic:
        return []
    base = found["base"]
    total = ctx.n_scope
    ranked = sorted(in_topic.items(), key=lambda kv: (-kv[1], kv[0]))
    names = {
        str(t.id): t.name
        for t in Topic.objects.filter(
            project=ctx.project, id__in=[tid for tid, _ in ranked]
        )
    }
    # The catch-all Other is not a kind of request or failure: never a row.
    top = [
        (topic_id, n)
        for topic_id, n in ranked
        if names.get(topic_id, "").strip().casefold() != OTHER_TOPIC_NAME
    ][:CROSS_TOP]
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
    if not n or not ctx.summary_now["model_read"]:
        return {}
    total = ctx.n_scope
    out = {}
    for key in SIGNAL_KEYS:
        rate = ctx.summary_now[f"signal_{key}"] / n
        project_rate = ctx.summary_scope[f"signal_{key}"] / total if total else 0.0
        out[key] = {"rate": _r4(rate), "project_rate": _r4(project_rate)}
    return out


def _silent_failure(ctx, signals: dict) -> bool:
    """The Topics list's own rule (``analytics.silent_signal``), so the page
    and the row it came from agree: 30 or more units, errors logged on at
    most 2% of them, yet some signal at least twice the project's rate and
    10 points above it. The topic's counts come from its row's read; the
    project's rates are the page's own averages. Without that read, the same
    rule runs on the page's own counts."""
    if not signals:
        return False
    base = {
        key: float(item.get("project_rate") or 0.0) for key, item in signals.items()
    }
    analytics = _optional("analytics")
    group = ((ctx.row_context or {}).get("now") or {}).get(ctx.tid)
    if analytics is not None and group:
        return bool(analytics.silent_signal(group, base))
    n = ctx.n_now
    if n < MIN_N or ctx.summary_now["errored"] > SILENT_MAX_ERRORS * n:
        return False
    return any(
        (item.get("rate") or 0.0) >= SILENT_LIFT * base[key]
        and (item.get("rate") or 0.0) >= base[key] + SILENT_POINTS - 1e-9
        for key, item in signals.items()
    )


# Chips a one-topic read can't decide: "Costs the most" compares the topic
# with every other topic of the lens, which the page does not read.
LIST_ONLY_CHIPS = frozenset({"costs_most"})


def _page_chips(row: dict) -> list:
    """The row's chips as the page shows them: the silent failure the page
    found, and none that only the whole list can decide."""
    chips = [
        chip
        for chip in row.get("chips") or []
        if chip not in LIST_ONLY_CHIPS and chip != "silent_failure"
    ]
    if row.get("silent_failure"):
        chips.insert(0, "silent_failure")
    return chips


def _errors(ctx) -> int | None:
    """How many of the topic's units logged an error (a span that failed),
    from the page's one pass: Close the loop's "N with errors" line, beside
    Error Feed, which holds those. Never one the reading only judged to fall
    short: nothing failed there, so Error Feed has nothing of it. The count the
    silent rule reads, so the number agrees with its "No errors" chip. None
    with no units."""
    if not ctx.n_now:
        return None
    return int(ctx.summary_now["errored"])


def _route(ctx, row: dict) -> dict | None:
    """A cheaper route for a well-served, high-volume request, by the change
    cards' cost rule (F279): a topic of What users want, resolved 85% or
    more, with 10% or more of the units, whose cheapest model already
    serving it does as well (within 2 points) on 30 or more units with a
    known cost for at least 20% less. ``{model, cost, routed_cost, saving,
    resolution, model_units, model_resolution, guard}`` (costs a unit, in
    USD), or None."""
    changes = _optional("changes")
    if changes is None or ctx.lens != WANT or ctx.n_now < MIN_N:
        return None
    n = int(row.get("sessions") or 0)
    resolved = int((row.get("outcomes") or {}).get("resolved") or 0)
    cost = (row.get("cost") or {}).get("per_session_usd")
    share = row.get("share") or 0
    if not n or not cost:
        return None
    resolution = resolved / n
    if resolution < changes.COST_RESOLUTION or share < changes.COST_SHARE:
        return None
    cheaper = changes.cheaper_model(
        ctx.project, ctx.lens, ctx.tid, ctx.window, ctx.own_ids, resolution, cost
    )
    if not cheaper:
        return None
    routed = float(cheaper["cost"])
    # A model a few cents cheaper by chance is no route: the plan swaps its
    # Create eval for this step only for a real saving.
    if 1 - routed / cost < ROUTE_MIN_SAVING:
        return None
    return {
        "model": str(cheaper["model"]),
        "cost": round(float(cost), 6),
        "routed_cost": round(routed, 6),
        "saving": _r4(1 - routed / cost),
        "resolution": _r4(resolution),
        "model_units": int(cheaper["n"]),
        "model_resolution": _r4(cheaper["resolution"]),
        # Resolution must stay at or above this after routing.
        "guard": _r4(max(0.0, resolution - changes.COST_GUARD)),
    }


def _row_and_route(ctx) -> tuple[dict, dict | None]:
    """The topic's row, then the cheaper route it calls for: read as soon as
    the row is, beside the page's longer parts."""
    row = _topic_row(ctx)
    return row, _safe("route", None, _route, ctx, row)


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


def _shown_label(key: str, label) -> str:
    """The name a card titles an attribute with: the label given, unless it
    only repeats the key ("language", "Ide"); then the attribute's own name
    ("Language", "IDE"), as Split by names it."""
    text = str(label or "").strip()
    if text and text.casefold() != key.casefold():
        return text
    if key in FALLBACK_LABELS:
        return FALLBACK_LABELS[key]
    if not key:
        return text
    # Naming only: read whether or not the split itself runs here.
    try:
        from tracer.services.topics.split import property_label
    except ImportError:
        return text or key
    return property_label(key)


def _prop_out(prop: dict) -> dict:
    key = str(prop.get("key") or "")
    return {
        "key": key,
        "label": _shown_label(key, prop.get("label")),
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


def _card_batch(ctx, props: list[dict]):
    """The topic's units read once with the values of every one of
    ``props`` (``split.read_batch``), so each card splits them without
    reading them again; None when the split module cannot."""
    split = _optional("split")
    if split is None or not props or not hasattr(split, "read_batch"):
        return None
    # What the suggestions read of the same units is not read again.
    known = {}
    if ctx.split_found and ctx.member_ids == [ctx.tid]:
        known["known"] = ctx.split_found[0]
    return split.read_batch(
        ctx.project,
        lens=ctx.lens,
        props=props,
        measure_id=ctx.measure_id,
        window=ctx.window,
        unit_ids=ctx.own_ids,
        topic_ids=ctx.member_ids,
        **known,
    )


def _attributes_seen(ctx) -> int:
    """Of how many attributes the page picks its cards for their gaps: those
    the suggestions read. One for a card of the attribute a person picked."""
    return len(ctx.split_found[0].by_read) if ctx.split_found else 1


def _measure_card(ctx, prop: dict, filters=(), batch=None) -> dict | None:
    """One card of the measure by an attribute's values. A value is worse
    where the split says so and the gap is more than chance gives among the
    card's values and the attributes looked at."""
    split = _optional("split")
    if split is None:
        return None
    if batch is not None:
        # The same split over the units the batch read (a blocked split
        # names no other property, which a card never shows).
        res = split.split_batch(batch, prop=prop, filters=list(filters or []))
    else:
        res = split.split(
            ctx.project,
            lens=ctx.lens,
            prop=prop,
            measure_id=ctx.measure_id,
            window=ctx.window,
            unit_ids=ctx.own_ids,
            topic_ids=ctx.member_ids,
            source="live",
            run_id=None,
            filters=list(filters or []),
        )
    found = res.get("property") or {}
    prop_out = _prop_out(prop)
    for name in ("label", "value_type"):
        if found.get(name):
            prop_out[name] = str(found[name])
    prop_out["label"] = _shown_label(prop_out["key"], prop_out["label"])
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
    # The units of each value with a reading of the measure, which the rest of
    # the topic weighs by, as the split does.
    measured = []
    for value in res.get("values") or []:
        cell = cells.get(value.get("v"))
        if not cell or not cell.get("sessions"):
            continue
        special = bool(value.get("is_other") or value.get("is_unset"))
        measured.append(int(cell.get("measured") or 0))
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
    tables = []
    for item, own in zip(values, measured, strict=True):
        others = [
            (o["value"], n)
            for o, n in zip(values, measured, strict=True)
            if o is not item and o["value"] is not None
        ]
        weight = sum(n for _, n in others)
        total = sum(v * n for v, n in others)
        item["rest"] = _r4(total / weight) if weight else None
        tables.append((round((item["value"] or 0) * own), own, round(total), weight))
    # Only a gap that was tested is called one: money, time and scores are not.
    rate = unit == "pct"
    told = apart(tables, _attributes_seen(ctx)) if rate else [False] * len(values)
    for item, real in zip(values, told, strict=True):
        item["worse"] = item["worse"] and real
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
        # Of many values the split keeps the top ones, by the units of this
        # topic alone: they are its own, whatever other topics hold.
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
    from tracer.services.topics.split import all_whole, range_label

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
    whole = all_whole(scope_numbers)
    for index in range(bucket_count):
        lo = cuts[index - 1] if index > 0 else None
        hi = cuts[index] if index < len(cuts) else None
        if lo is None and hi is None:
            label = "All values"
        else:
            label = range_label(lo, hi, _fmt_cut, whole)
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


def _incidence_card(ctx, prop: dict, *, most: int | None = None) -> dict:
    """How often this topic happens per value: the share of each value's
    units (all units in scope, not the topic's) that are in the topic. Of many
    values the topic's own top ones are kept, by its units; the rest are Other.
    With more than ``most`` values (a card the page picks itself) there are
    none. A property stored under a key whose values are never read back
    (``reserved_value_key``) has no values."""
    attrs_key = _attrs_key(prop)
    if attrs_key is not None and reserved_value_key(attrs_key):
        return _card("incidence", prop, note=RESERVED_KEY_MESSAGE)
    expr = _value_expr(prop)
    unit = ctx.unit_label["many"]
    note = None
    if prop.get("value_type") == "number":
        groups, n_scope, n_topic = _number_groups(ctx, expr)
    else:
        scope_counts = _counts(ctx.scope_now, expr, attrs_key)
        topic_counts = _counts(ctx.facts_now, expr, attrs_key)
        named = {k: v for k, v in scope_counts.items() if k is not None}
        if most is not None and len(named) > most:
            return _card("incidence", prop)
        present = [k for k in named if topic_counts.get(k, 0) > 0]
        present.sort(key=lambda k: (-topic_counts.get(k, 0), -named[k], k))
        kept = present[:TOP_VALUES]
        folded_keys = [k for k in named if k not in kept]
        biggest = max((named[k] for k in kept), default=0)
        if len(named) > TOP_VALUES and 0 < biggest < GROUP_MIN_UNITS:
            # A bar of one or two sessions says nothing of the topic.
            few = f"fewer than {GROUP_MIN_UNITS} {unit} each"
            own = f"This topic's top values have {few}, too few to compare"
            return _card("incidence", prop, note=own)
        if len(present) > TOP_VALUES:
            note = f"Top {TOP_VALUES} of {len(named):,} values · rest in Other"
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
    # Beyond what chance gives among the values and the attributes looked at.
    told = apart(
        [
            (n, all_v, n_topic - n, n_scope - all_v)
            for _, _, n, all_v, _, _, _ in groups
        ],
        _attributes_seen(ctx),
    )
    for (v, label, n, all_v, is_other, is_unset, cut), real in zip(
        groups, told, strict=True
    ):
        value = n / all_v if all_v else 0.0
        rest_all = n_scope - all_v
        rest = (n_topic - n) / rest_all if rest_all > 0 else 0.0
        worse = (
            real
            and not is_other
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
        note=note if values else f"No values on these {unit}",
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
        unit_ids=ctx.own_ids,
        source="live",
        run_id=None,
        topic_id=ctx.tid,
        # The cards split the same units by these next: read with the
        # suggestions' own (``_card_batch``).
        beside=[_system_prop(key) for key in FALLBACK_KEYS],
        found=ctx.split_found,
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


def _system_prop(key: str) -> dict:
    return {
        "key": key,
        "type": "system",
        "value_type": "string",
        "label": FALLBACK_LABELS[key],
    }


def _fallback_props(ctx) -> list[dict]:
    """The system attributes that hold at least two values in the topic,
    counted in one read of its units (empty is no value)."""
    units = ctx.units_now.order_by()
    values = {
        f"d{index}": Count(
            NullIf(KeyTextTransform(key, "fact__attrs"), Value("")), distinct=True
        )
        for index, key in enumerate(FALLBACK_KEYS)
    }
    facts_of = getattr(_optional("analytics"), "_facts_of", None)
    # Under a filter, each unit's fact is looked up, as its grouped reads do.
    with facts_of(units, ctx.own_ids) if facts_of else nullcontext():
        counts = units.aggregate(**values)
    return [
        _system_prop(key)
        for index, key in enumerate(FALLBACK_KEYS)
        if int(counts.get(f"d{index}") or 0) >= 2
    ]


def _spare_attributes(ctx, taken: set) -> list[dict]:
    """The attributes the topic's units hold most, each with a few values
    (two up to HIGH_CARDINALITY), never the user's, the model's or one
    ``taken``: what a lone Which groups card can get beside it. A read that
    fails gives none, and leaves the page whole."""
    split = _optional("split")
    keys = getattr(split, "attribute_keys", None) if split is not None else None
    if keys is None:
        return []
    try:
        held = keys(
            ctx.project,
            lens=ctx.lens,
            window=ctx.window,
            unit_ids=ctx.own_ids,
            topic_id=ctx.tid,
        )
    except Exception:  # noqa: BLE001 - a spare card is optional
        logger.info("topic_detail_spare_attributes_unavailable", exc_info=True)
        return []
    props = []
    for item in held or []:
        key = str(item.get("key") or "")
        distinct = int(item.get("distinct") or 0)
        if (
            not key
            or key in taken
            or key in USER_KEYS
            or key in AUTO_SKIP
            or reserved_value_key(key)
            or not 2 <= distinct <= HIGH_CARDINALITY
        ):
            continue
        props.append(
            {
                "key": key,
                "type": "attribute",
                "value_type": item.get("value_type") or "string",
                "label": key,
            }
        )
        if len(props) >= SPARE_ATTRIBUTES:
            break
    return props


def _strip(card: dict) -> dict:
    card.pop("_ratio", None)
    return card


def _auto_concentration(ctx) -> list[dict]:
    """Up to three cards: incidence on falls-short topics (all of them with
    the default measure, the first one otherwise), measure cards from the
    split's suggestions elsewhere. Model and provider are never auto-picked.

    The suggested keys and the system keys a topic falls back on are read
    at once, before the topic's own count: the page reads that beside them
    (``_detail_body``), and a topic without units gets no card either way."""
    short = ctx.lens == SHORT
    incidence_only = short and ctx.measure_id == ENDED_BADLY
    # The fallback is needed whenever the suggestions give no card.
    first = _at_once(
        {
            "suggested": lambda: _safe(
                "concentration_suggest", [], _suggested_props, ctx
            ),
            "fallback": lambda: _safe(
                "concentration_fallback", [], _fallback_props, ctx
            ),
        }
    )
    if not ctx.n_now:
        return []
    suggested = first["suggested"]
    fallback_props = first["fallback"]

    def incidence_cards() -> list[dict]:
        # The suggested keys first; when none of them gives a card with
        # values, the fallback keys, so Which groups always has one.
        tried: set = set()
        for candidates in (suggested, fallback_props):
            props = [prop for prop in candidates if prop["key"] not in tried]
            tried.update(prop["key"] for prop in props)
            found = [
                card
                for card in (
                    _safe(
                        "concentration_incidence",
                        None,
                        _incidence_card,
                        ctx,
                        prop,
                        most=HIGH_CARDINALITY,
                    )
                    for prop in props
                )
                if card and card["values"]
            ]
            if found:
                return found
        return []

    if incidence_only:
        cards = incidence_cards()
        cards.sort(key=lambda card: -card.get("_ratio", 0.0))
        return [_strip(card) for card in cards[:MAX_CARDS]]

    cards = []
    if short:
        incidence = incidence_cards()
        if incidence:
            incidence.sort(key=lambda card: -card.get("_ratio", 0.0))
            cards.append(_strip(incidence[0]))
    lead_key = cards[0]["property"]["key"] if cards else None
    others = [prop for prop in suggested if prop["key"] != lead_key]
    # The attributes a lone card gets beside it: the system keys with two
    # values or more the suggestions left out and, when the suggestions
    # can give one card at most, the attributes the topic's units hold most.
    taken = {lead_key, *(prop["key"] for prop in others)}
    spare = [prop for prop in fallback_props if prop["key"] not in taken]
    if len(cards) + len(others) < 2:
        spare += _spare_attributes(ctx, taken | {prop["key"] for prop in spare})
    # One read of the topic's units for every card, not one per card.
    batch = _safe("concentration_batch", None, _card_batch, ctx, others + spare)

    def first_cards(props, want: int) -> list[dict]:
        found = []
        for prop in props:
            card = _safe(
                "concentration_measure", None, _measure_card, ctx, prop, batch=batch
            )
            if card and card["values"]:
                found.append(card)
                if len(found) >= want:
                    break
        return found

    measure_cards = [
        card
        for card in (
            _safe("concentration_measure", None, _measure_card, ctx, prop, batch=batch)
            for prop in others
        )
        if card and card["values"]
    ]
    measure_cards.sort(key=lambda card: 0 if card["worst"] else 1)
    cards.extend(measure_cards[: MAX_CARDS - len(cards)])
    if not cards:
        # No group stands out: the top-ranked attribute still shows, saying
        # "No clear gap", so a topic can always be broken down by group (the
        # design's concentrated() keeps its first candidate). The batch above
        # read every system key with two values or more.
        cards.extend(first_cards(fallback_props, 1))
    if len(cards) == 1:
        # Never half a row (topic.js concentrated): a lone card gets the next
        # attribute beside it, saying "No clear gap" when nothing stands out.
        shown = {card["property"]["key"] for card in cards}
        cards.extend(
            first_cards([prop for prop in spare if prop["key"] not in shown], 1)
        )
    return cards[:MAX_CARDS]


# ─── The page ────────────────────────────────────────────────────────────────
def story_of(detail: dict) -> str:
    """Which story the page tells first: silent, concentrated, falls_short
    or default."""
    topic = detail.get("topic") or {}
    chips = topic.get("chips") or []
    if topic.get("silent_failure") or "silent_failure" in chips:
        return "silent"
    concentrated = any(
        any(value.get("worse") for value in card.get("values") or [])
        for card in detail.get("concentration") or []
    )
    if concentrated and "grew" not in chips:
        return "concentrated"
    if (detail.get("lens") or {}).get("id") == SHORT:
        return "falls_short"
    return "default"


def _kept(key: str | None) -> dict | None:
    """The page's copy under ``key``, or None (no key, none kept, or the
    cache could not be read)."""
    if key is None:
        return None
    try:
        found = cache.get(key)
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        return None
    return found if isinstance(found, dict) and "topic" in found else None


def _keep(key: str | None, result: dict) -> None:
    if key is None:
        return
    try:
        cache.set(key, result, freshness.life(DETAIL_CACHE_S))
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        logger.warning("topic_detail_cache_unwritable", exc_info=True)


@pg_memory.parallel_fallback()
@measures.one_votes_measure
def detail(
    project,
    topic: Topic,
    *,
    window,
    compare: str,
    measure_id: str,
    unit_ids,
    part: str = PART_ALL,
) -> dict:
    """E10's result for ``topic`` over ``window`` (narrowed to ``unit_ids``
    when the hub filters narrow), compared as ``compare``; ``part="head"``
    reads only the header and the number strip (``_detail_head``)."""
    # The page tests its changes with scipy: imported beside its reads.
    stats = _optional("stats")
    if stats is not None and hasattr(stats, "warm"):
        stats.warm()
    ctx = _Context(
        project,
        topic,
        window=window,
        compare=compare,
        measure_id=measure_id,
        unit_ids=unit_ids,
    )
    ctx.picks_own = part == PART_ALL
    if topic.status == TopicStatus.MERGED:
        return _minimal_merged(ctx)
    key = _detail_key(ctx)
    cached = _kept(key)
    # A head asked for once the whole page is kept is the whole page.
    if part == PART_HEAD and cached is None:
        return _head(ctx, key)
    # The markers are read on every request, outside the copy (a release
    # marked a minute ago shows at once): beside the page's own reads when
    # those run, as neither needs the other.
    if cached is not None:
        result = cached
        if night.standing(project).ending:
            # As its last build is (``analytics.serve_last``).
            result = {**cached, "refreshing": True}
        markers = _safe("markers", [], _markers, ctx)
    else:
        made: dict = {}
        request_thread = threading.current_thread()

        def build() -> tuple[dict, bool]:
            # A rebuild in the background reads its own parts: the request
            # that started it reads its live parts on ``ctx`` meanwhile.
            own = ctx
            if threading.current_thread() is not request_thread:
                own = _Context(
                    project,
                    topic,
                    window=window,
                    compare=compare,
                    measure_id=measure_id,
                    unit_ids=unit_ids,
                )
                own.picks_own = ctx.picks_own

            def markers_now() -> list:
                # Not kept with the page: how old they are is not its matter.
                with freshness.apart():
                    found: list = _safe("markers", [], _markers, own)
                return found

            failed: list[str] = []
            token = _FAILED_PARTS.set(failed)
            try:
                parts = _at_once(
                    {"body": lambda: _detail_body(own), "markers": markers_now}
                )
            finally:
                _FAILED_PARTS.reset(token)
            # A page with a part that could not be read is not kept: a later
            # read tries that part again, and the last build has it meanwhile.
            if not failed and (
                last is None or not analytics.short_of_last(last, project)
            ):
                _keep(key, parts["body"])
            made.update(result=parts["body"], markers=parts["markers"])
            return parts["body"], not failed

        analytics = _optional("analytics")
        last = _detail_last_key(ctx)
        serve_last = getattr(analytics, "serve_last", None)
        if serve_last is None:
            result = build()[0]
        else:
            # A new batch of reads serves the page built before it while
            # the next is read; a topic or taxonomy change reads again.
            result = serve_last(
                last, lambda: _kept(key), build, analytics.refreshing, project
            )
        if result is made.get("result"):
            markers = made["markers"]
        else:
            behind = bool(result.get("refreshing"))
            markers = _safe("markers", [], _markers, ctx, behind)
    # Read on every request, outside the copy: an alert set, a release
    # marked or an explanation saved a minute ago shows at once.
    result["markers"] = markers
    _live_parts(ctx, result)
    return result


def _live_parts(ctx, result: dict) -> None:
    """What every read adds outside the copy: the alert, the why links and
    the story they and the page's parts tell."""
    result["alert"] = _safe("alert", None, _alert, ctx)
    _safe("why", None, _attach_why, ctx, result)
    result["story"] = story_of(result)


def _head(ctx, key: str | None) -> dict:
    """The page's head (``part="head"``), kept beside the whole page's copy
    under its own key, with ``partial`` set: the sections below the strip
    are empty until the whole page is read."""
    head_key = f"{key}:{PART_HEAD}" if key is not None else None
    result = _kept(head_key)
    if result is None:
        failed: list[str] = []
        token = _FAILED_PARTS.set(failed)
        try:
            with freshness.building():
                result = _detail_head(ctx)
                if not failed:
                    _keep(head_key, result)
        finally:
            _FAILED_PARTS.reset(token)
    _live_parts(ctx, result)
    result["partial"] = True
    return result


def _at_once(calls: dict, *, every: bool = False) -> dict:
    """``{name: fn()}`` for independent parts of the page, read at once
    (``analytics.prefetch``: each in its own thread and connection, one
    after another inside a transaction), so the page waits for the slowest
    rather than for their sum; ``every`` asks for a reader per part (the
    request's and the process's limits still hold). A part whose thread
    failed is read again here."""
    out: dict = {}
    analytics = _optional("analytics")
    prefetch = getattr(analytics, "prefetch", None)
    if prefetch is not None:

        def keep(name, fn):
            return lambda: out.__setitem__(name, fn())

        kept = [keep(name, fn) for name, fn in calls.items()]
        if every:
            prefetch(kept, workers=len(kept))
        else:
            prefetch(kept)
    for name, fn in calls.items():
        if name not in out:
            out[name] = fn()
    return out


def _detail_body(ctx) -> dict:
    """The page apart from its markers, alert and why links (``detail``).

    The parts read at once: the topic's own numbers and every part beside
    them in one round, then the parts that read the topic's row. A part
    that needs the topic's numbers waits for the thread reading them (each
    is read once, ``_read_once``); the others do not wait. Each part reads
    what it read before, so the page is the same."""
    # Cheap and read by the numbers below: once, before anything runs.
    _ = (ctx.measure, ctx.prev_window)
    # The longest first.
    reads = {
        "concentration": lambda: _safe("concentration", [], _auto_concentration, ctx),
        "now": lambda: ctx.summary_now,
        "prev": lambda: ctx.summary_prev,
        "scope": lambda: ctx.summary_scope,
        "row": lambda: _row_and_route(ctx),
        "subtopics": lambda: _safe("subtopics", [], _subtopics, ctx),
        "cross_lens": lambda: _safe("cross_lens", [], _cross_lens, ctx),
    }
    if ctx.measure_id != ENDED_BADLY:
        # The series' Ended badly a day, read ahead into its copy (kept
        # under the lens's stamp; without one there is no copy to fill).
        reads["ended_badly"] = lambda: (
            _safe("series_ended_badly", [], _daily_points, ctx, ENDED_BADLY)
            if ctx.stamp is not None
            else []
        )
    parts = _at_once(reads, every=True)
    # The parts that only read the topic's numbers, once those are read
    # (the round reads again here any it could not).
    parts.update(
        signals=_safe("signals", {}, _signals, ctx),
        goal=_safe("goal", {}, _goal, ctx),
    )
    row, route = parts["row"]
    signals = parts["signals"]
    # These read the row, or what its read left (``ctx.row_context``).
    late = _at_once(
        {
            "silent_failure": lambda: _safe(
                "silent_failure", False, _silent_failure, ctx, signals
            ),
            "metrics": lambda: _safe("metrics", [], _metrics, ctx, row),
            "series": lambda: _safe("series", [], _series, ctx),
        }
    )
    result = _envelope(ctx, row)
    row["silent_failure"] = late["silent_failure"]
    row["chips"] = _page_chips(row)
    goal = parts["goal"]
    result.update(
        goal=goal.get("goal"),
        goal_why=goal.get("goal_why"),
        goal_behind=goal.get("goal_behind"),
        count_goal=goal.get("count_goal"),
        measure_average=goal.get("measure_average"),
        errors=_safe("errors", None, _errors, ctx),
        route=route,
        metrics=late["metrics"],
        series=late["series"],
        subtopics=parts["subtopics"],
        cross_lens=parts["cross_lens"],
        signals=signals,
        concentration=parts["concentration"],
    )
    return result


def _detail_head(ctx) -> dict:
    """The page's header and number strip (``part="head"``): the topic's
    row, its chips (the silent failure among them), the strip's cells, the
    signals they read and the cheaper route the header's button names, read
    as the whole page reads them (``_detail_body``), so the two agree. The
    trend, its release marks, the sub-topics, the other grouping, Which
    groups and the goals are left empty."""
    _ = (ctx.measure, ctx.prev_window)
    parts = _at_once(
        {
            "now": lambda: ctx.summary_now,
            "prev": lambda: ctx.summary_prev,
            "scope": lambda: ctx.summary_scope,
            "row": lambda: _row_and_route(ctx),
        },
        every=True,
    )
    row, route = parts["row"]
    signals = _safe("signals", {}, _signals, ctx)
    late = _at_once(
        {
            "silent_failure": lambda: _safe(
                "silent_failure", False, _silent_failure, ctx, signals
            ),
            "metrics": lambda: _safe("metrics", [], _metrics, ctx, row),
        }
    )
    result = _envelope(ctx, row)
    row["silent_failure"] = late["silent_failure"]
    row["chips"] = _page_chips(row)
    result.update(
        errors=_safe("errors", None, _errors, ctx),
        route=route,
        metrics=late["metrics"],
        signals=signals,
    )
    return result


def _attach_why(ctx, result: dict) -> None:
    """The topic's why link, on its row and its measure's cell, looked up
    now (the lookup keeps its own copies)."""
    row = result.get("topic") or {}
    # Only an open topic's row comes from the Topics list, which links why.
    if not row.get("measure") or ctx.topic.status not in OPEN_TOPICS:
        return
    analytics = _optional("analytics")
    if analytics is None or not hasattr(analytics, "why_refs"):
        return
    refs = analytics.why_refs(
        ctx.project,
        ctx.lens,
        [row],
        ctx.window,
        _parsed_measure(ctx.measure_id),
        ctx.compare,
    )
    ref = refs.get(str(row.get("id")))
    row["why"] = ref
    for cell in result.get("metrics") or []:
        if cell.get("id") == "measure":
            cell["why"] = ref


def _parsed_measure(measure_id: str) -> str:
    """The measure id as the measures module spells it (its alias resolved),
    or as given without the module."""
    measures = _optional("measures")
    if measures is None:
        return measure_id
    try:
        parsed: str = measures.parse_id(measure_id)
    except Exception:  # noqa: BLE001 - kept as given
        return measure_id
    return parsed


def _detail_key(ctx) -> str | None:
    """The page's cache key: the topic, the request (window, compare,
    measure, filtered units) and what the page shows of the data: the newest
    read, the taxonomy version and both lenses' topics (``topics_stamp``,
    which also catches a moved session and the settings). None without the
    analytics module, or when any of them can't be read: then nothing is
    kept."""
    payload = _detail_request(ctx)
    if payload is None:
        return None
    analytics = _optional("analytics")
    try:
        payload = {**payload, "read": _iso(analytics._latest_read(ctx.project))}
    except Exception:  # noqa: BLE001 - read without a copy
        logger.warning("topic_detail_cache_key_failed", exc_info=True)
        return None
    raw = json.dumps(payload, sort_keys=True, default=str)
    digest = hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()
    return f"{DETAIL_CACHE_PREFIX}:{ctx.project.id}:{digest}"


def _detail_last_key(ctx) -> str | None:
    """Where the page's last build is kept (``analytics.serve_last``): its
    cache key without the newest read, and without what the nightly run
    changed last (``night.shown``). None when that can't be read."""
    payload = _detail_request(ctx)
    analytics = _optional("analytics")
    if payload is None or not hasattr(analytics, "last_key"):
        return None
    version, topics = night.shown(
        ctx.project, ctx.lens, payload["version"], payload["topics"]
    )
    _, other = night.shown(ctx.project, _other_lens(ctx.lens), 0, payload["other"])
    key: str = analytics.last_key(
        "detail",
        ctx.project.id,
        {**payload, "version": version, "topics": topics, "other": other},
    )
    return key


def _other_lens(lens: str) -> str:
    """The grouping a topic page also reads."""
    return SHORT if lens == WANT else WANT


def _detail_request(ctx) -> dict | None:
    """What the page's copies are kept under besides the newest read: the
    topic, the request and both lenses' topics (read once a page)."""
    if "_detail_request" in ctx.__dict__:
        held: dict | None = ctx.__dict__["_detail_request"]
        return held
    analytics = _optional("analytics")
    payload: dict | None = None
    if analytics is not None and hasattr(analytics, "topics_stamp"):
        other = _other_lens(ctx.lens)
        try:
            payload = {
                "topic": ctx.tid,
                "window": [_iso(ctx.window[0]), _iso(ctx.window[1])],
                "compare": ctx.compare,
                "measure": ctx.measure_id,
                "ids": _ids_digest(ctx.unit_ids),
                "version": analytics._taxonomy_version(ctx.project, ctx.lens),
                "topics": analytics.topics_stamp(ctx.project, ctx.lens),
                "other": analytics.topics_stamp(ctx.project, other),
            }
        except Exception:  # noqa: BLE001 - read without a copy
            logger.warning("topic_detail_cache_key_failed", exc_info=True)
            payload = None
    ctx.__dict__["_detail_request"] = payload
    return payload


def _stored_key(ctx, prop: dict) -> dict:
    """The attribute as the readings store it. The picker can name a key in
    another case than the one stored ("Language" for ``language``): with no
    reading holding the key as named, the stored key that matches it but for
    case is read instead. Only the topic's newest KEY_SAMPLE units are read
    for it, and the answer is kept a few minutes per topic and key, so a
    pick redraws at once."""
    key = str(prop.get("key") or "")
    if (prop.get("type") or "attribute") in ("eval", "annotation") or not key:
        return prop
    named = hashlib.md5(key.encode(), usedforsecurity=False).hexdigest()
    kept_as = f"topics:stored-key:{ctx.project.id}:{ctx.tid}:{named}"
    stored_as = cache.get(kept_as)
    if stored_as is None:
        try:
            stored_as = _key_as_stored(ctx, key)
        except Exception:  # noqa: BLE001 - the key as named still reads
            logger.warning("topic_concentration_key_unresolved", exc_info=True)
            return prop
        cache.set(kept_as, stored_as, timeout=STORED_KEY_TTL_S)
    return prop if stored_as == key else {**prop, "key": stored_as}


def _key_as_stored(ctx, key: str) -> str:
    newest = ctx.facts_now.order_by("-started_at").values("id")[:KEY_SAMPLE]
    sample = ctx.scope_now.filter(id__in=newest)
    if sample.filter(attrs__has_key=key).exists():
        return key
    wanted = key.casefold()
    stored = (
        sample.annotate(k=Func(F("attrs"), function="jsonb_object_keys"))
        .order_by()
        .values_list("k", flat=True)
        .distinct()[:KEY_SCAN]
    )
    for found in stored:
        # A key whose values are never read back is never the one read.
        if str(found).casefold() == wanted and not reserved_value_key(str(found)):
            return str(found)
    return key


@pg_memory.parallel_fallback()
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
    if str(prop.get("key") or "").casefold() in USER_KEYS:
        return _card(kind, prop, answer="Differs per topic", folded=True)
    ctx = _Context(
        project,
        topic,
        window=window,
        compare="none",
        measure_id=measure_id,
        unit_ids=unit_ids,
        filters=filters,
    )
    prop = _stored_key(ctx, prop)
    if kind == "incidence":
        return _strip(_incidence_card(ctx, prop))
    card = _measure_card(ctx, prop, filters=filters)
    if card is None:
        return _card("measure", prop, note="This breakdown is not available yet.")
    return card


@pg_memory.parallel_fallback()
def topic_units(
    project, topic: Topic, *, window, unit_ids, limit: int = UNITS_LIMIT
) -> dict:
    """The topic's unit ids in the window, newest first (E10u). A topic
    being split reads its parts' units too, as its strip counts them
    (``_Context.member_ids``), so the list and the picks agree with it."""
    store = _store()
    config = TopicConfig.objects.filter(project=project).first()
    members = (
        [str(topic.id), *_split_parts(topic)] if _splitting(topic) else [str(topic.id)]
    )
    rows = store.assignments(
        project,
        topic.lens,
        window=window,
        topic_ids=members,
        unit_ids=unit_ids,
        include_other=False,
    ).order_by("-started_at")
    # A unit read under the source and again under a part counts once; the
    # dict keeps the newest-first order.
    scan = (limit + 1) * len(members)
    seen: dict[str, None] = {}
    for unit_id in rows.values_list("unit_id", flat=True)[:scan]:
        seen.setdefault(str(unit_id), None)
        if len(seen) > limit:
            break
    ids = list(seen)
    return {
        "unit": _config_unit(config),
        "unit_ids": ids[:limit],
        "truncated": len(ids) > limit,
    }
