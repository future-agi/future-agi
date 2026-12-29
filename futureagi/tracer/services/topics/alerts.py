"""Topic alerts (CONTRACT §2.2.10, E39–E42).

A topic alert is an Observe alert monitor (``UserAlertMonitor``) with a topic
metric type, so it is listed under Observe › Alerts and fires through the
existing senders. One monitor holds one condition:

    kind                 metric_type     threshold
    measure_below        topic_measure   a fraction (0.85 = 85%); where higher
                                         is worse fires on above → below
    measure_above        topic_measure   a fraction; fires on below → above
    measure_drop_points  topic_measure   fraction points (0.10 = 10 points)
    volume_jump          topic_volume    a percent (50 = +50% in a day; a
                                         topic's against the others as well)
    volume_below         topic_volume    units a day; fires on over → under
    new_topic           topic_new       0 (any new topic in the lens)

``monitor.metric`` holds the topic id ("" for a project-wide alert), and
``monitor.filters`` holds ``{lens, measure, kind}``. The existing hourly
``check_alerts`` sweep reaches ``process_topic_monitor`` through the hook in
``tracer.utils.monitor._process_monitor``; no ClickHouse builder runs for a
topic monitor.
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicConfigStatus,
    TopicReviewItem,
    TopicReviewState,
    TopicStatus,
)
from tracer.services.topics import growth, night
from tracer.services.topics.loop import maker

logger = structlog.get_logger(__name__)

TOPIC_MEASURE = "topic_measure"
TOPIC_VOLUME = "topic_volume"
TOPIC_NEW = "topic_new"
TOPIC_METRIC_TYPES = (TOPIC_MEASURE, TOPIC_VOLUME, TOPIC_NEW)

KINDS = (
    "measure_below",
    "measure_above",
    "volume_jump",
    "new_topic",
    "measure_drop_points",
    # A falls-short topic's goal is fewer units a day: tell me when it is
    # back under N a day (fires on above -> under).
    "volume_below",
)
MEASURE_KINDS = ("measure_below", "measure_above", "measure_drop_points")
# The kinds that set a measure's level against a fixed line.
LEVEL_KINDS = ("measure_below", "measure_above")
# The kinds judged only on enough units (LEVEL_WINDOWS): their row says on how
# many days, or that there are too few.
JUDGED_KINDS = (*LEVEL_KINDS, "volume_below")
# Kinds that need a topic; drop and jump may also watch the whole project.
TOPIC_ONLY_KINDS = ("measure_below", "measure_above", "volume_below")
KIND_TO_METRIC = {
    "measure_below": TOPIC_MEASURE,
    "measure_above": TOPIC_MEASURE,
    "measure_drop_points": TOPIC_MEASURE,
    "volume_jump": TOPIC_VOLUME,
    "volume_below": TOPIC_VOLUME,
    "new_topic": TOPIC_NEW,
}
KIND_TO_OPERATOR = {
    "measure_below": "less_than",
    "measure_drop_points": "less_than",
    "measure_above": "greater_than",
    "volume_jump": "greater_than",
    "volume_below": "less_than",
    "new_topic": "greater_than",
}
# E10 `alert` picks the first of these when a topic has several.
ALERT_ORDER = ("measure_below", "measure_above", "volume_below", "volume_jump")

DEFAULT_MEASURE = "resolution_rate"
WINDOW = timedelta(hours=24)
BASE_WINDOW = (timedelta(days=8), timedelta(days=1))
MIN_UNITS = 30
# A level (measure_below, measure_above) is read on the first of these that
# holds MIN_UNITS units with a reading: a topic of a few sessions a day is
# judged on more days, never on fewer sessions. A rate goes on to more days
# while its line lies within what chance moves so many units by.
LEVEL_WINDOWS = (
    WINDOW,
    timedelta(days=3),
    timedelta(days=7),
    timedelta(days=14),
)
# How far a rate must be from its line to be taken for past it, in standard
# errors of a rate at the line. The check looks every hour and goals lie a few
# points from today: at 3 a topic where nothing changed is told of about once in
# two years (its line 3 points off, 15 units a day), at 2 every ten weeks.
CLEAR_ERRORS = 3.0
# A rate over its line by less is told as well where it changed: this many
# standard errors of the difference from the rate its alert waits at
# (RateStart), by the days it is read on. A few days are looked at anew more
# often in a year than many, so each look there must be the rarer chance: the
# four together keep a topic where nothing changed at once in two years.
CHANGE_ERRORS = dict(zip(LEVEL_WINDOWS, (3.7, 3.4, 3.2, 3.0), strict=True))
# A count a day (volume_below) is judged on the same days: on the first of them
# in which a topic at its line would hold MIN_UNITS units. It is told once every
# look of COUNT_HELD found it under: one quiet night is not the end of a failure.
COUNT_HELD = timedelta(hours=24)
WEEK = timedelta(days=7)
DEDUPE = timedelta(hours=24)
VOLUME_MIN_BASE = 20
LOG_KEEP = 50
NEW_NAMED = 3
FREQUENCY_MIN = 60

TOPIC_EVENTS = ("topic_hidden", "topic_merged", "topic_gone")
BUILTIN_LENS_NAMES = {
    "want": "What users want",
    "short": "Where AI falls short",
    "feel": "How users feel",
    "did": "What the AI did",
}
MEASURE_LABELS = {
    "resolution_rate": "Resolution rate",
    "ended_badly": "Ended badly",
    "escalation_rate": "Escalation rate",
    "unresolved_rate": "Unresolved rate",
    "error_share": "Error share",
    "cost_per_session": "Cost per session",
    "latency_p50": "Median latency",
    "latency_p95": "Latency p95",
    "sentiment_avg": "Average sentiment",
    "thumbs_down_rate": "Thumbs-down rate",
    "frustrated_share": "Frustrated share",
    "satisfied_share": "Satisfied share",
    "confused_share": "Confused share",
}
RATE_MEASURES = frozenset(
    {
        "resolution_rate",
        "ended_badly",
        "escalation_rate",
        "unresolved_rate",
        "error_share",
        "thumbs_down_rate",
        "signal_reasked",
        "signal_corrected",
        "signal_left_mid",
        "signal_asked_human",
        "frustrated_share",
        "satisfied_share",
        "confused_share",
    }
)


# ─── Words ───────────────────────────────────────────────────────────────────
def measure_label(measure_id: str | None) -> str:
    measure_id = measure_id or DEFAULT_MEASURE
    if measure_id in MEASURE_LABELS:
        return MEASURE_LABELS[measure_id]
    words = measure_id.split(":", 1)[-1].replace("_", " ").strip()
    return words[:1].upper() + words[1:] if words else "Measure"


def is_rate(measure_id: str | None) -> bool:
    return (measure_id or DEFAULT_MEASURE) in RATE_MEASURES or str(
        measure_id or ""
    ).startswith("eval:")


def pct(value) -> str:
    return f"{round(float(value) * 100)}%"


def fmt_value(measure_id, value) -> str:
    if value is None:
        return "–"
    return pct(value) if is_rate(measure_id) else f"{float(value):.2f}"


def whole(value) -> str:
    number = float(value or 0)
    return str(int(number)) if number == int(number) else f"{number:g}"


def count_line(threshold, one: str, many: str) -> str:
    """ "640 sessions a day", "1 session a day"."""
    return f"{whole(threshold)} {one if float(threshold) == 1 else many} a day"


def unit_words(project, config=None) -> tuple[str, str]:
    """(one, many): session/sessions, call/calls for voice, run/runs for any
    other trace project (CONTRACT C2)."""
    unit = getattr(config, "unit", None) or "sessions"
    if unit == "sessions":
        return "session", "sessions"
    if getattr(project, "source", "") == "simulator":
        return "call", "calls"
    return "run", "runs"


def lens_name(config, lens: str) -> str:
    for entry in getattr(config, "lenses", None) or []:
        if isinstance(entry, dict) and entry.get("id") == lens and entry.get("name"):
            return str(entry["name"])
    return BUILTIN_LENS_NAMES.get(lens, lens)


def above_word(measure_id: str | None) -> str:
    """How an above-the-line alert reads: "back above" for a measure where
    higher is better (resolution climbs back to its goal), "rises above" for
    one where higher is worse (ended badly crossing its line is bad news)."""
    try:
        from tracer.services.topics import measures

        higher = measures.higher_is_better(measure_id or DEFAULT_MEASURE)
    except (ImportError, ValueError):
        higher = True
    return "back above" if higher else "rises above"


def alert_name(
    kind,
    *,
    topic_name=None,
    measure=None,
    threshold=0,
    lens_label="",
    unit_many="sessions",
    unit_one="session",
) -> str:
    """The alert's name in Observe › Alerts."""
    label = measure_label(measure).lower()
    where = f"Topic · {topic_name}" if topic_name else "Topics"
    if kind == "measure_below":
        # Below the line is the drop on a rate where higher is better, and
        # the way back to the goal on one where higher is worse.
        below = "below" if above_word(measure) == "back above" else "back below"
        return f"{where} · {label} {below} {pct(threshold)}"
    if kind == "measure_above":
        return f"{where} · {label} {above_word(measure)} {pct(threshold)}"
    if kind == "volume_jump":
        return f"{where} · {unit_many} up {whole(threshold)}% in a day"
    if kind == "volume_below":
        return f"{where} · back under {count_line(threshold, unit_one, unit_many)}"
    if kind == "measure_drop_points":
        return f"{where} · {label} drops {round(float(threshold) * 100)} points"
    return f"Topics · new topic in {lens_label or 'this grouping'}"


def _generated_name(project, topic, kind, *, lens, measure, threshold) -> str:
    """The name an alert gets when nobody gave it one."""
    config = TopicConfig.objects.filter(project=project).first()
    one, many = unit_words(project, config)
    return alert_name(
        kind,
        topic_name=topic.name if topic is not None else None,
        measure=measure,
        threshold=threshold,
        lens_label=lens_name(config, lens),
        unit_many=many,
        unit_one=one,
    )


def _unique_name(project, name: str, exclude_id=None) -> str:
    name = name[:240]
    taken = UserAlertMonitor.no_workspace_objects.filter(project=project)
    if exclude_id is not None:
        taken = taken.exclude(id=exclude_id)
    names = set(taken.values_list("name", flat=True))
    if name not in names:
        return name
    n = 2
    while f"{name} ({n})" in names:
        n += 1
    return f"{name} ({n})"


def threshold_problem(kind: str, threshold) -> str | None:
    """Why a threshold doesn't fit its kind, or None."""
    if threshold is None:
        return "Set a threshold."
    value = float(threshold)
    if kind in MEASURE_KINDS and not 0 <= value <= 1:
        return "A measure threshold is a share from 0 to 1."
    if kind == "volume_jump" and not 1 <= value <= 1000:
        return "Growth is a percent from 1 to 1000."
    if kind == "volume_below" and value < 1:
        return "A count a day is at least 1."
    if value < 0:
        return "A threshold can't be negative."
    return None


def _uuid(value) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        return None


def _kind_of(monitor) -> str | None:
    kind = (monitor.filters or {}).get("kind")
    return kind if kind in KINDS else None


# ─── Reading the store ───────────────────────────────────────────────────────
def _rows(project, topic_id, lens, window):
    from tracer.services.topics import store

    return store.assignments(
        project,
        lens,
        window=window,
        topic_ids=[str(topic_id)] if topic_id else None,
        include_other=topic_id is None,
    )


def unit_count(project, topic_id: str | None, lens: str, window) -> int:
    """Units sorted into the topic (or any topic of the lens) in ``window``."""
    count: int = _rows(project, topic_id, lens, window).count()
    return count


def day_growth(
    project, topic_id: str | None, today: int, daily: float, windows
) -> tuple[float, str]:
    """``(percent, what all units did)``: how much a day's units are over the
    ``daily`` average of the week before. A topic's counts only as far as it
    also grew against the other units (``growth.times``): a rise every topic
    shares is not the topic's. The second is "all sessions +65%", or "".
    ``windows`` are the day and that week."""
    own = (today - daily) / daily * 100
    if topic_id is None:
        return own, ""
    config = TopicConfig.objects.filter(project_id=project.pk).first()
    day, week = (all_units(project, config, window) for window in windows)
    # The week's own count and not its average, so none outside it reads as 0.
    times = growth.times(today, round(daily * 7), day, week, scale=1 / 7)
    _, many = unit_words(project, config)
    meanwhile = growth.all_words(growth.all_change(day, week / 7), many)
    return own if times is None else min(own, (times - 1) * 100), meanwhile


def all_units(project, config, window) -> int:
    """Every unit in ``window``, in a topic or not."""
    from tracer.services.topics import store

    unit = getattr(config, "unit", None) or "sessions"
    count: int = store.facts(project, unit=unit, window=window).count()
    return count


def traffic_began(project, config) -> datetime | None:
    """When the project's traffic began: the start of its MIN_UNITS-th unit,
    for a few sent to try it out are no traffic yet. None while it has fewer."""
    from tracer.services.topics import store

    unit = getattr(config, "unit", None) or "sessions"
    starts = store.facts(project, unit=unit).order_by("started_at")
    began: datetime | None = (
        starts.values_list("started_at", flat=True)[MIN_UNITS - 1 : MIN_UNITS]
    ).first()
    return began


def current_reading(
    project, topic_id: str | None, lens: str, measure_id: str, window
) -> tuple[float | None, int]:
    """The measure over the topic's units in ``window`` (every unit of the
    lens when ``topic_id`` is None), from the store's facts, and how many of
    them have a reading of it."""
    try:
        from tracer.services.topics import measures, store
    except ImportError:
        return None, 0
    fact_ids = _rows(project, topic_id, lens, window).values_list("fact_id", flat=True)
    facts_qs = store.facts(project).filter(id__in=fact_ids)
    value, measured = measures.reading(measure_id or DEFAULT_MEASURE, facts_qs)
    return None if value is None else float(value), measured


def current_value(
    project, topic_id: str | None, lens: str, measure_id: str, window
) -> float | None:
    return current_reading(project, topic_id, lens, measure_id, window)[0]


class RateStart(NamedTuple):
    """The rate an alert waits at, how many units it was read from and since
    when they are: what it was when the alert first looked, or when it last
    crossed its line."""

    value: float
    units: int
    since: datetime


class Margins(NamedTuple):
    """How far ``over`` its line a rate must be to be past it, and how far
    ``under``, more than chance moves the rate of so few units."""

    over: float
    under: float


class LevelReading(NamedTuple):
    """What a level alert judges: the measure (or the units a day) over the
    topic's ``units`` in the last ``span``; None when even the longest span
    holds too few of them, with how many it holds. ``line`` is what a count is
    held against: the alert's own, less where the project had fewer units.
    ``judged_from`` is when a count can be judged at the earliest, where the
    project's traffic is too young to say what is usual. ``margins`` say how far
    a rate must be from its line to be past it, and ``measured`` how many units
    have a reading of it."""

    value: float | None
    units: int
    span: timedelta
    line: float | None = None
    judged_from: datetime | None = None
    margins: Margins | None = None
    measured: int = 0

    @property
    def judged(self) -> bool:
        return self.value is not None

    def side(self, line: float) -> int:
        """1 where the measure is past its line, -1 where it is under it, and 0
        where chance can bring a rate this far from it either way."""
        if self.value is None:
            return 0
        over, under = self.margins or (0.0, 0.0)
        if self.value > line + over:
            return 1
        return -1 if self.value < line - under else 0


def rate_margins(
    measure_id: str,
    line: float | None,
    units: int,
    span: timedelta,
    start: RateStart | None,
) -> Margins | None:
    """How far from ``line`` the rate of ``units`` units must be to be past it:
    further than a rate at the line goes by chance (CLEAR_ERRORS), or past it
    and further from ``start`` than one that did not change (CHANGE_ERRORS).
    None without a line, and for a measure that is no rate."""
    if line is None or not is_rate(measure_id):
        return None
    share = min(max(float(line), 0.0), 1.0)
    clear = CLEAR_ERRORS * math.sqrt(share * (1 - share) / units)
    if start is None:
        return Margins(clear, clear)
    # A rate that did not change lies between its start and the line. Of those
    # the one nearest a half moves the most.
    usual = min(max(0.5, min(start.value, share)), max(start.value, share))
    change = CHANGE_ERRORS[span] * math.sqrt(
        usual * (1 - usual) * (1 / max(start.units, 1) + 1 / units)
    )
    return Margins(
        over=min(clear, max(0.0, start.value + change - share)),
        under=min(clear, max(0.0, share - start.value + change)),
    )


def level_reading(
    project,
    topic_id: str | None,
    lens: str,
    measure_id: str,
    now,
    line: float | None = None,
    start: RateStart | None = None,
) -> LevelReading:
    """The measure on the first of LEVEL_WINDOWS that holds MIN_UNITS units,
    and as many with a reading of the measure: one vote is no level. Against a
    ``line``, a rate is read on the first of them that puts it on one side
    (``side``), else on the longest. ``start`` is what its alert waits at; one
    that has not looked yet would wait at this very reading. Days from before
    those it was read on are left out where fewer say enough: they are what it
    changed from. The sweep judges this and the alert's row shows it, so the two
    can't disagree."""
    units, span = 0, LEVEL_WINDOWS[-1]
    level = None
    for span in LEVEL_WINDOWS:
        window = (now - span, now)
        older = start is not None and window[0] < start.since
        if older and level is not None:
            break
        units = unit_count(project, topic_id, lens, window)
        if units < MIN_UNITS:
            continue
        value, measured = current_reading(project, topic_id, lens, measure_id, window)
        if value is None or measured < MIN_UNITS:
            units = min(units, measured)
            continue
        waits = start or RateStart(value, measured, window[0])
        margins = rate_margins(
            measure_id, line, measured, span, None if older else waits
        )
        level = LevelReading(value, units, span, margins=margins, measured=measured)
        if line is None or margins is None or level.side(line):
            break
    return level or LevelReading(None, units, span)


def level_goal(
    project, topic_id: str, lens: str, measure_id: str, level: LevelReading, now
) -> tuple[float | None, bool | None]:
    """The goal the pages suggest for a rate and whether the topic is behind
    (``changes.rate_goal``), from the days that were judged and as many before
    them: a page of a few sessions sets one that says nothing."""
    from tracer.services.topics import changes, measures

    if level.value is None or not is_rate(measure_id):
        return None, None
    window = (now - level.span, now)
    average = current_value(project, None, lens, measure_id, window)
    before, had = current_reading(
        project, topic_id, lens, measure_id, (window[0] - level.span, window[0])
    )
    known = (level.value, before if had >= MIN_UNITS else None, average)
    higher = measures.higher_is_better(measure_id)
    return changes.rate_goal(*known, higher), changes.behind(*known, higher)


def count_level_goal(
    project, topic_id: str, lens: str, level: LevelReading, now
) -> int | None:
    """The goal the pages suggest for units a day (``changes.count_goal``), from
    the days that were judged and as many before them, as ``level_goal``."""
    from tracer.services.topics import changes

    if level.value is None:
        return None
    since = now - level.span
    before = unit_count(project, topic_id, lens, (since - level.span, since))
    goal: int | None = changes.count_goal(level.value, before / level.span.days)
    return goal


def count_reading(
    project, config, topic_id: str, lens: str, line: float, now
) -> LevelReading:
    """The topic's units a day, on the first of LEVEL_WINDOWS in which a topic
    at its line would hold MIN_UNITS of them: that many are expected, so fewer
    is news and not chance. Nothing is judged where even the longest holds too
    few, or where the project read nothing.

    Days that brought the project fewer units than usual (a day of the busier
    of the two weeks before them) lower the line as much: a quiet day has fewer
    of every topic. Busier days never raise it. What is usual takes a full week
    before them, so nothing is judged until there is one."""
    began = traffic_began(project, config)
    units, span = 0, LEVEL_WINDOWS[-1]
    for span in LEVEL_WINDOWS:
        since = now - span
        units = unit_count(project, topic_id, lens, (since, now))
        if line * span.days < MIN_UNITS:
            continue
        if began is None or began > since - WEEK:
            ready = None if began is None else began + WEEK + span
            return LevelReading(None, units, span, judged_from=ready)
        daily = all_units(project, config, (since, now)) / span.days
        usual = (
            max(
                all_units(project, config, (since - WEEK, since)),
                all_units(project, config, (since - 2 * WEEK, since - WEEK)),
            )
            / WEEK.days
        )
        there = line * min(1.0, daily / usual) if usual else line
        if daily and there * span.days >= MIN_UNITS:
            return LevelReading(units / span.days, units, span, there)
    return LevelReading(None, units, span)


def count_words(value: float) -> str:
    """Units a day, as an average of days gives them: "4.3", "12", "1,268"."""
    return f"{value:,.0f}" if value >= 10 else f"{value:.1f}".removesuffix(".0")


def span_words(span: timedelta) -> str:
    """The days an alert was judged on, as in "24 hours" or "3 days"."""
    return "24 hours" if span <= WINDOW else f"{span.days} days"


# ─── Rows (E39) ──────────────────────────────────────────────────────────────
def _topics_by_id(project, monitors) -> dict[str, Topic]:
    ids = {_uuid(m.metric) for m in monitors if m.metric}
    ids.discard(None)
    if not ids:
        return {}
    topics = Topic.all_objects.filter(project=project, id__in=ids)
    return {str(t.id): t for t in topics}


def status_of(monitor, topic) -> tuple[str, str | None]:
    """("disabled", reason) for a hidden, merged or deleted topic, else
    ("muted", None) or ("on", None). Read at request time: a muted monitor
    is never evaluated again, so its row can't wait for the sweep."""
    if monitor.metric:
        if topic is None or getattr(topic, "deleted", False):
            return "disabled", "topic_gone"
        if topic.status == TopicStatus.HIDDEN:
            return "disabled", "topic_hidden"
        if topic.status == TopicStatus.MERGED:
            return "disabled", "topic_merged"
    return ("muted" if monitor.is_mute else "on"), None


def _last_state(logs) -> dict | None:
    for entry in reversed(list(logs or [])):
        if isinstance(entry, dict) and "state" in entry:
            return entry
    return None


class LevelState(NamedTuple):
    """Where a level alert stands: ``above`` or ``below`` its line, and the rate
    it waits at (None in a state kept before that was noted)."""

    state: str
    start: RateStart | None


def level_state(monitor, kind, threshold) -> LevelState | None:
    """What the last look left (``_append``), or None before the first, and
    once the alert's line or condition was changed: it starts anew then."""
    entry = _last_state(monitor.logs)
    if entry is None or entry["state"] not in ("above", "below"):
        return None
    if entry.get("line", threshold) != threshold or entry.get("kind", kind) != kind:
        return None
    kept = entry.get("start")
    since = parse_datetime(str(kept["since"])) if kept else None
    if kept is None or since is None:
        # Kept without its rate, "above" may be a first look by chance: an alert
        # on a rise looks anew, or it stays silent until the rate was under.
        if kind == "measure_above" and entry["state"] == "above":
            return None
        return LevelState(entry["state"], None)
    start = RateStart(float(kept["value"]), int(kept["units"]), since)
    return LevelState(entry["state"], start)


def judged_now(
    project,
    topic_id: str | None,
    lens: str,
    *,
    kind,
    measure,
    threshold,
    now=None,
    start: RateStart | None = None,
) -> LevelReading:
    """What an alert of one of JUDGED_KINDS judges now (``level_reading``,
    ``count_reading``): of a saved alert, with the rate it waits at (``start``),
    or of one before it is saved."""
    now = now or timezone.now()
    if kind == "volume_below":
        config = TopicConfig.objects.filter(project_id=project.pk).first()
        return count_reading(
            project, config, topic_id or "", lens, float(threshold or 0), now
        )
    return level_reading(
        project,
        topic_id,
        lens,
        measure or DEFAULT_MEASURE,
        now,
        float(threshold) if threshold else None,
        start,
    )


def level_row(level: LevelReading) -> dict:
    """Whether the topic holds enough units to judge, and on how many days;
    from when it is judged, where the project's traffic is too young; what a
    count is held against now, less than its line on days quiet for all; and
    how far over or under its line a rate must be to be past it."""
    ready = level.judged_from
    over, under = level.margins or (None, None)
    return {
        "judged": level.judged,
        "units": level.units,
        "needed": MIN_UNITS,
        "days": level.span.days,
        "judged_from": None if ready is None else ready.isoformat(),
        "line": None if level.line is None else round(level.line, 2),
        "margin_over": None if over is None else round(over, 4),
        "margin_under": None if under is None else round(under, 4),
    }


def _live_value(monitor, kind, now) -> float | None:
    """The value any other condition reads now: the points a measure fell or
    the day's growth in percent."""
    filters = monitor.filters or {}
    lens = filters.get("lens") or "want"
    measure_id = filters.get("measure") or DEFAULT_MEASURE
    topic_id = _uuid(monitor.metric) if monitor.metric else None
    project = monitor.project
    window = (now - WINDOW, now)
    base = (now - BASE_WINDOW[0], now - BASE_WINDOW[1])
    if kind == "measure_drop_points":
        now_value = current_value(project, topic_id, lens, measure_id, window)
        before = current_value(project, topic_id, lens, measure_id, base)
        if now_value is None or before is None:
            return None
        return before - now_value
    if kind == "volume_jump":
        today = unit_count(project, topic_id, lens, window)
        daily = unit_count(project, topic_id, lens, base) / 7
        if not daily:
            return None
        return day_growth(project, topic_id, today, daily, (window, base))[0]
    return None


def fires_now(
    kind,
    value: float | None,
    threshold: float | None,
    margins: Margins | None = None,
) -> bool:
    if value is None or threshold is None:
        return False
    over, under = margins or (0.0, 0.0)
    if kind in ("measure_below", "volume_below"):
        return value < threshold - under
    if kind in ("measure_above", "volume_jump"):
        return value > threshold + over
    if kind == "measure_drop_points":
        return value >= threshold
    return False


def alert_row(
    monitor, *, now=None, with_value=True, topic=None, topic_known=False
) -> dict:
    """AlertRow (CONTRACT §2.7.0)."""
    now = now or timezone.now()
    filters = monitor.filters or {}
    kind = _kind_of(monitor) or "measure_below"
    if not topic_known and monitor.metric:
        topic = _topics_by_id(monitor.project, [monitor]).get(
            _uuid(monitor.metric) or ""
        )
    status, reason = status_of(monitor, topic)
    threshold = monitor.critical_threshold_value
    live = None
    level = None
    if with_value and kind != "new_topic" and status != "disabled":
        try:
            if kind in JUDGED_KINDS:
                stands = level_state(monitor, kind, threshold)
                level = judged_now(
                    monitor.project,
                    _uuid(monitor.metric) if monitor.metric else None,
                    filters.get("lens") or "want",
                    kind=kind,
                    measure=filters.get("measure"),
                    threshold=threshold,
                    now=now,
                    start=stands.start if stands is not None else None,
                )
                live = level.value
            else:
                live = _live_value(monitor, kind, now)
        except Exception:  # noqa: BLE001 - a failed read leaves the value out, not the row
            logger.warning("topic_alert_value_unread", monitor_id=str(monitor.id))
            live = level = None
    state = _last_state(monitor.logs)
    last_value = state.get("value") if state else None
    if last_value is None or (level is not None and level.judged):
        # What `level` was read from, not what the last look an hour ago was.
        last_value = live
    return {
        "id": str(monitor.id),
        "name": monitor.name,
        "topic_id": _uuid(monitor.metric) if monitor.metric else None,
        "lens": filters.get("lens") or "want",
        "kind": kind,
        "measure": filters.get("measure") or DEFAULT_MEASURE,
        "threshold": threshold,
        "status": status,
        "disabled_reason": reason,
        "frequency_min": monitor.alert_frequency,
        "send_to": {
            "slack": bool(monitor.slack_webhook_url),
            "emails": list(monitor.notification_emails or []),
            "other": bool(
                monitor.webhook_url
                or monitor.pagerduty_routing_key
                or (monitor.dynatrace_environment_url and monitor.dynatrace_api_token)
            ),
        },
        "last_value": last_value,
        "fires_now": fires_now(
            kind,
            live,
            level.line if level is not None and level.line is not None else threshold,
            level.margins if level is not None else None,
        ),
        # Whether the topic holds enough units to judge its level, and on how
        # many days; null for a condition that needs none, or left unread.
        "level": None if level is None else level_row(level),
        "made_by": maker(monitor.created_by),
        "created_at": monitor.created_at.isoformat() if monitor.created_at else None,
    }


def topic_monitors(project, topic_id=None):
    """The project's topic monitors (one topic's when given), newest first."""
    monitors = UserAlertMonitor.no_workspace_objects.filter(
        project=project, metric_type__in=TOPIC_METRIC_TYPES
    )
    if topic_id:
        monitors = monitors.filter(metric=str(topic_id))
    return monitors.select_related("project", "created_by").order_by("-created_at")


def alert_rows(project, topic_id=None, *, now=None, with_value=None) -> list[dict]:
    """E39: AlertRows for the project's topic alerts (one topic's when
    ``topic_id`` is given). Values are read live only for short lists."""
    monitors = list(topic_monitors(project, topic_id))
    if with_value is None:
        with_value = len(monitors) <= 20
    topics = _topics_by_id(project, monitors)
    return [
        alert_row(
            monitor,
            now=now,
            with_value=with_value,
            topic=topics.get(_uuid(monitor.metric) or ""),
            topic_known=True,
        )
        for monitor in monitors
    ]


def alert_for_topic(project, topic_id) -> dict | None:
    """E10 `alert`: ``{id, threshold, measure, kind}`` of the topic's alert,
    measure_below first, then measure_above, then volume_jump."""
    monitors = [
        m for m in topic_monitors(project, topic_id) if _kind_of(m) in ALERT_ORDER
    ]
    if not monitors:
        return None
    monitors.sort(key=lambda m: ALERT_ORDER.index(_kind_of(m)))
    first = monitors[0]
    return {
        "id": str(first.id),
        "threshold": first.critical_threshold_value,
        "measure": (first.filters or {}).get("measure") or DEFAULT_MEASURE,
        "kind": _kind_of(first),
    }


# ─── Writes (E40–E42) ────────────────────────────────────────────────────────
class NoDestination(ValueError):
    """A new alert with no Slack webhook or email to send to."""


NO_DESTINATION = "Add a Slack webhook or an email to send the alert to."


def saved_slack(project) -> str | None:
    """The Slack webhook the project's newest topic alert sends to, if any:
    a blank webhook on a new alert keeps sending where Topics already does."""
    return (
        UserAlertMonitor.no_workspace_objects.filter(
            project=project, metric_type__in=TOPIC_METRIC_TYPES
        )
        .exclude(slack_webhook_url__isnull=True)
        .exclude(slack_webhook_url="")
        .order_by("-created_at")
        .values_list("slack_webhook_url", flat=True)
        .first()
    )


def save_alert(
    project,
    *,
    organization,
    workspace,
    user,
    topic,
    lens,
    kind,
    measure,
    threshold,
    slack_webhook_url=None,
    emails=None,
    name=None,
) -> UserAlertMonitor:
    """Creates the alert, or updates the one already watching this topic (or
    the project, for a project-wide alert) in this lens for this kind (and
    measure, where the kind sets one against a line). A new
    alert with no webhook and no email sends to the project's saved Topics
    webhook; with none saved it raises NoDestination."""
    metric = str(topic.id) if topic is not None else ""
    lens = topic.lens if topic is not None else lens
    measure = measure or DEFAULT_MEASURE
    if kind == "volume_below":
        # A count a day watches the topic's volume, not a rate: store it so,
        # whatever measure the page was showing when it was saved.
        measure = TOPIC_VOLUME
    threshold = 0.0 if kind == "new_topic" else float(threshold)
    auto = not name
    label = name or _generated_name(
        project, topic, kind, lens=lens, measure=measure, threshold=threshold
    )
    slack = (slack_webhook_url or "").strip() or None
    same = Q(filters__kind=kind, filters__lens=lens)
    if kind in MEASURE_KINDS:
        # Latency back above its line and resolution back above its goal are
        # two alerts: saving one leaves the other.
        on_measure = Q(filters__measure=measure)
        if measure == DEFAULT_MEASURE:
            # Rows saved before the measure was stored read as the default.
            on_measure |= (
                Q(filters__measure__isnull=True)
                | Q(filters__measure=None)
                | Q(filters__measure="")
            )
        same &= on_measure
    with transaction.atomic():
        # Two saves at once take turns on the project's settings row: the
        # second finds what the first made and changes it.
        TopicConfig._base_manager.select_for_update(no_key=True, of=("self",)).filter(
            project=project
        ).first()
        existing = (
            UserAlertMonitor.no_workspace_objects.select_for_update()
            .filter(
                project=project,
                metric=metric,
                metric_type__in=TOPIC_METRIC_TYPES,
            )
            .filter(same)
            .order_by("created_at")
            .first()
        )
        if existing is not None:
            existing.critical_threshold_value = threshold
            existing.filters = {
                **(existing.filters or {}),
                "lens": lens,
                "measure": measure,
                "kind": kind,
                "auto_name": auto,
            }
            existing.name = _unique_name(project, label, exclude_id=existing.id)
            if slack:
                existing.slack_webhook_url = slack
            if emails:
                existing.notification_emails = list(emails)
            existing.is_mute = False
            existing.save()
            return existing
        if not slack and not emails:
            slack = saved_slack(project)
            if not slack:
                raise NoDestination(NO_DESTINATION)
        from tracer.utils.monitor import check_monitor_limit

        check_monitor_limit(organization)
        monitor = UserAlertMonitor(
            name=_unique_name(project, label),
            metric_type=KIND_TO_METRIC[kind],
            metric=metric,
            organization=organization,
            workspace=getattr(project, "workspace", None) or workspace,
            created_by=user,
            project=project,
            filters={"lens": lens, "measure": measure, "kind": kind, "auto_name": auto},
            threshold_type="static",
            threshold_operator=KIND_TO_OPERATOR[kind],
            critical_threshold_value=threshold,
            alert_frequency=FREQUENCY_MIN,
            slack_webhook_url=slack,
            notification_emails=list(emails or []),
            is_mute=False,
            logs=[],
        )
        monitor.save()
        return monitor


def update_alert(monitor, data: dict, *, topic=None) -> UserAlertMonitor:
    """E41: any of threshold, is_mute, slack_webhook_url (blank keeps it,
    null clears it), emails and kind. A kind change re-derives the metric
    type, operator and filters; a generated name follows the change."""
    filters = dict(monitor.filters or {})
    kind = filters.get("kind")
    renamed = False
    if "kind" in data and data["kind"] and data["kind"] != kind:
        kind = data["kind"]
        monitor.metric_type = KIND_TO_METRIC[kind]
        monitor.threshold_operator = KIND_TO_OPERATOR[kind]
        filters["kind"] = kind
        renamed = True
    if "threshold" in data and data["threshold"] is not None:
        monitor.critical_threshold_value = (
            0.0 if kind == "new_topic" else float(data["threshold"])
        )
        renamed = True
    if "is_mute" in data and data["is_mute"] is not None:
        monitor.is_mute = bool(data["is_mute"])
    if "slack_webhook_url" in data:
        value = data["slack_webhook_url"]
        if value is None:
            monitor.slack_webhook_url = None
        elif str(value).strip():
            monitor.slack_webhook_url = str(value).strip()
    if "emails" in data and data["emails"] is not None:
        monitor.notification_emails = list(data["emails"])
    monitor.filters = filters
    if renamed and filters.get("auto_name", True):
        _name_again(monitor, topic)
    monitor.save()
    updated: UserAlertMonitor = monitor
    return updated


def _name_again(monitor, topic) -> None:
    """The generated name of the alert as it and its topic are now."""
    filters = monitor.filters or {}
    name = _generated_name(
        monitor.project,
        topic,
        filters.get("kind"),
        lens=filters.get("lens") or "want",
        measure=filters.get("measure"),
        threshold=monitor.critical_threshold_value or 0,
    )
    monitor.name = _unique_name(monitor.project, name, exclude_id=monitor.id)


def rename_for_topic(project, topic) -> int:
    """A renamed topic's alerts carry its new name; one a person named keeps
    theirs. Offered to the rename edit and its undo."""
    count = 0
    for monitor in topic_monitors(project, topic.id):
        if not (monitor.filters or {}).get("auto_name", True) or not _kind_of(monitor):
            continue
        _name_again(monitor, topic)
        UserAlertMonitor.no_workspace_objects.filter(id=monitor.id).update(
            name=monitor.name
        )
        count += 1
    return count


def _log_event(logs, entry) -> list:
    return [*(logs or []), entry][-LOG_KEEP:]


def disable_for_topics(
    project, topic_ids, reason: str, *, skip_muted: bool = False
) -> int:
    """Mutes the alerts of hidden or merged topics, each with a log entry
    naming why. Offered to the hide and merge edits, which pass
    ``skip_muted``: an alert a person muted keeps no topic event, so showing
    the topic again leaves it muted."""
    ids = [str(t) for t in topic_ids or [] if t]
    if not ids:
        return 0
    now = timezone.now().isoformat()
    count = 0
    monitors = UserAlertMonitor.no_workspace_objects.filter(
        project=project, metric_type__in=TOPIC_METRIC_TYPES, metric__in=ids
    )
    if skip_muted:
        monitors = monitors.filter(is_mute=False)
    for monitor in monitors:
        UserAlertMonitor.no_workspace_objects.filter(id=monitor.id).update(
            is_mute=True, logs=_log_event(monitor.logs, {"event": reason, "at": now})
        )
        count += 1
    return count


def restore_for_topics(project, topic_ids) -> int:
    """Turns back on the alerts a hide or merge muted (not ones a person
    muted). Offered to the unhide and unmerge edits."""
    ids = [str(t) for t in topic_ids or [] if t]
    if not ids:
        return 0
    now = timezone.now().isoformat()
    count = 0
    for monitor in UserAlertMonitor.no_workspace_objects.filter(
        project=project,
        metric_type__in=TOPIC_METRIC_TYPES,
        metric__in=ids,
        is_mute=True,
    ):
        events = [
            e.get("event")
            for e in monitor.logs or []
            if isinstance(e, dict) and e.get("event")
        ]
        if not events or events[-1] not in TOPIC_EVENTS:
            continue
        UserAlertMonitor.no_workspace_objects.filter(id=monitor.id).update(
            is_mute=False,
            logs=_log_event(monitor.logs, {"event": "topic_restored", "at": now}),
        )
        count += 1
    return count


# ─── Evaluation (the hourly sweep) ───────────────────────────────────────────
def _mute(monitor, reason: str, now) -> None:
    logs = _log_event(monitor.logs, {"event": reason, "at": now.isoformat()})
    UserAlertMonitor.no_workspace_objects.filter(id=monitor.id).update(
        is_mute=True, logs=logs
    )
    monitor.is_mute = True
    monitor.logs = logs
    logger.info("topic_alert_muted", monitor_id=str(monitor.id), reason=reason)


def _append(monitor, entry: dict) -> None:
    logs = _log_event(monitor.logs, entry)
    UserAlertMonitor.no_workspace_objects.filter(id=monitor.id).update(logs=logs)
    monitor.logs = logs


def _cursor(monitor):
    for entry in reversed(list(monitor.logs or [])):
        if isinstance(entry, dict) and entry.get("cursor"):
            try:
                value = parse_datetime(str(entry["cursor"]))
            except (TypeError, ValueError):
                value = None
            if value is not None:
                return value
    return monitor.created_at


def _under_since(previous: dict | None, now: datetime) -> datetime | None:
    """Since when a count that is under its line now has been, while that is
    still to be told; None for one that was under from the first look, and for
    one already told. The state keeps it as ``since`` until then."""
    if previous is None:
        return None
    if previous.get("state") != "under":
        return now
    since = previous.get("since")
    return parse_datetime(str(since)) if since else None


def _topic_url(project_id, lens, topic_id=None, *, days=None) -> str:
    """The topic's page, on the ``days`` an alert judged: its own last week may
    hold none of the topic by the time somebody reads the message."""
    # Not APP_URL: that setting is a bare host, without https://.
    base = (
        getattr(settings, "FRONTEND_BASE_URL", "")
        or getattr(settings, "APP_BASE_URL", "")
        or ""
    ).rstrip("/")
    if not topic_id:
        return f"{base}/dashboard/topics/{project_id}?lens={lens}"
    page = f"{base}/dashboard/topics/{project_id}/topic/{lens}/{topic_id}?source=live"
    if days is None:
        return page
    start, end = (at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") for at in days)
    return f"{page}&start={start}&end={end}"


def _fire(
    monitor, message, *, link, now, window_start, value, threshold, good=""
) -> None:
    """Writes the alert log and sends it with the ``link`` its message ends in.
    ``good`` is the headline of good news, a topic back at its goal, which is
    not sent as an alarm. Never raises after a send: the task retries on an
    error and would fire the alert twice."""
    from tracer.models.monitor import AlertTypeChoices
    from tracer.utils.monitor import AlertTold, _handle_alert_trigger

    told = AlertTold(
        headline=good or monitor.name,
        url=link,
        action="Open topic" if monitor.metric else "Open Topics",
        hint=f"Open {'the topic' if monitor.metric else 'Topics'} to see what is "
        "behind it, or to change or remove this alert.",
        good=bool(good),
    )
    try:
        _handle_alert_trigger(
            monitor,
            message,
            AlertTypeChoices.WARNING if good else AlertTypeChoices.CRITICAL,
            time_window_start=window_start,
            now=now,
            current_value=value,
            threshold_value=threshold,
            told=told,
        )
    except Exception:  # noqa: BLE001 - a raise here would retry the task and send twice
        logger.exception("topic_alert_send_failed", monitor_id=str(monitor.id))


EVAL_MEASURE_PREFIX = "eval:"
EXPECTED_READ = 50


def _same_number(request, topic_id, measure_id: str) -> bool:
    """Whether an explanation's request measured what a topic alert reads:
    this topic's measure, or the eval this measure is (``eval:<id>``), whose
    marked change every chart of that eval shares."""
    metric = (request or {}).get("metric") or {}
    if metric.get("type") == "topic_measure":
        return (
            metric.get("id") == measure_id
            and topic_id is not None
            and str(metric.get("topic_id") or "").lower() == str(topic_id).lower()
        )
    evaluated = measure_id.removeprefix(EVAL_MEASURE_PREFIX)
    if metric.get("type") == "eval_metric" and evaluated != measure_id:
        return str(metric.get("id") or "").lower() == evaluated.lower()
    return False


def expected_step(project, topic_id, measure_id, since, until) -> bool:
    """Whether a change marked as expected from an explanation of this same
    number (``_same_number``) lands in ``[since, until)``. Marks are few: at
    most ``EXPECTED_READ`` in the window are read, then their explanations
    in one query."""
    from tracer.models.why import EXPECTED, ChangeMarker, WhyExplanation

    marks = ChangeMarker.no_workspace_objects.filter(
        project_id=project.pk, kind=EXPECTED, at__gte=since, at__lt=until
    ).values_list("metadata", flat=True)[:EXPECTED_READ]
    ids = {
        _uuid((metadata or {}).get("explanation_id"))
        for metadata in marks
        if isinstance(metadata, dict)
    }
    ids.discard(None)
    if not ids:
        return False
    requests = WhyExplanation.no_workspace_objects.filter(
        project_id=project.pk, id__in=ids
    ).values_list("request", flat=True)
    return any(_same_number(r, topic_id, measure_id) for r in requests)


def eval_expected_step(project, eval_config_id, since, until) -> bool:
    """Whether the eval's own change, marked as expected from an explanation
    of that eval, lands in ``[since, until)``: Observe's eval monitors skip
    that step as topic alerts on the eval's measure do."""
    if not eval_config_id:
        return False
    measure = f"{EVAL_MEASURE_PREFIX}{eval_config_id}"
    return expected_step(project, None, measure, since, until)


def process_topic_monitor(monitor: UserAlertMonitor, now) -> None:
    """Evaluates one topic monitor for the hourly sweep and sends its alert
    through the Observe senders (at most one message a day per monitor)."""
    from tracer.utils.monitor import MonitorConfigError

    kind = _kind_of(monitor)
    if monitor.project_id is None or kind is None:
        raise MonitorConfigError("This topic alert has no project or condition.")
    topic_id = None
    if monitor.metric:
        topic_id = _uuid(monitor.metric)
        if topic_id is None:
            raise MonitorConfigError("This topic alert names no topic.")
    elif kind in TOPIC_ONLY_KINDS:
        raise MonitorConfigError("This topic alert names no topic.")

    config = TopicConfig.objects.filter(project_id=monitor.project_id).first()
    if config is None or config.status != TopicConfigStatus.LIVE:
        return
    project = monitor.project
    # project_id is set (checked above), so the project loads.
    assert project is not None
    filters = monitor.filters or {}
    lens = filters.get("lens") or "want"
    measure_id = filters.get("measure") or DEFAULT_MEASURE

    topic = None
    if topic_id:
        topic = Topic.all_objects.filter(
            id=topic_id, project_id=monitor.project_id
        ).first()
        if topic is None or topic.deleted:
            return _mute(monitor, "topic_gone", now)
        if topic.status == TopicStatus.HIDDEN:
            return _mute(monitor, "topic_hidden", now)
        if topic.status == TopicStatus.MERGED:
            return _mute(monitor, "topic_merged", now)
        lens = topic.lens

    sent = UserAlertMonitorLog.no_workspace_objects.filter(
        alert=monitor, time_window_end__gt=now - DEDUPE
    )
    if sent.exists():
        return

    one, many = unit_words(project, config)
    where = topic.name if topic is not None else project.name
    label = measure_label(measure_id).lower()
    threshold = float(monitor.critical_threshold_value or 0)
    window_start = now - WINDOW
    window = (window_start, now)
    base = (now - BASE_WINDOW[0], now - BASE_WINDOW[1])
    link = _topic_url(monitor.project_id, lens, topic_id, days=window)

    if kind in LEVEL_KINDS:
        before = level_state(monitor, kind, threshold)
        start = before.start if before is not None else None
        level = level_reading(
            project, topic_id, lens, measure_id, now, threshold or None, start
        )
        value, n, span = level.value, level.units, level.span
        if value is None:
            return None
        side = level.side(threshold)
        # Too near its line to tell, it stays where it was, and at first where
        # its alert waits: under the line to be told of a rise, over it of a drop.
        waits = "below" if kind == "measure_above" else "above"
        state = before.state if before is not None else waits
        if side:
            state = "above" if side > 0 else "below"
        window_start = now - span
        if before is None or start is None or state != before.state:
            start = RateStart(value, level.measured, window_start)
        _append(
            monitor,
            {
                "state": state,
                "value": value,
                "at": now.isoformat(),
                "kind": kind,
                "line": threshold,
                "start": {**start._asdict(), "since": start.since.isoformat()},
            },
        )
        link = _topic_url(monitor.project_id, lens, topic_id, days=(window_start, now))
        over = span_words(span)
        higher = above_word(measure_id) == "back above"
        good = ""
        # A level against a fixed line, not a step against the days before:
        # a change marked as expected does not mute it (the drop alert and
        # Observe's percentage-change eval monitors skip the step).
        if kind == "measure_below" and not higher:
            # Fewer of what is better lower: the way back, told on the crossing.
            if before is None or before.state != "above" or state != "below":
                return None
            line_words = fmt_value(measure_id, threshold)
            headline = f"{where}: {label} is back below {line_words}"
            good = headline
            message = (
                f"{headline} at {fmt_value(measure_id, value)} over the last {over}. "
                f"{n:,} {many}.\n{link}"
            )
        elif kind == "measure_below":
            if state != "below" or value >= threshold:
                return None
            # A drop already sent about these same days is not sent again.
            if UserAlertMonitorLog.no_workspace_objects.filter(
                alert=monitor, time_window_end__gt=window_start
            ).exists():
                return None
            message = (
                f"{where}: {label} is {fmt_value(measure_id, value)} over the last "
                f"{over} (alert below {fmt_value(measure_id, threshold)}). "
                f"{n:,} {many}.\n{link}"
            )
        else:
            if before is None or before.state != "below" or state != "above":
                return None
            crossed = "is back above" if higher else "rose above"
            headline = f"{where}: {label} {crossed} {fmt_value(measure_id, threshold)}"
            good = headline if higher else ""
            message = (
                f"{headline} at {fmt_value(measure_id, value)} over the last {over}. "
                f"{n:,} {many}.\n{link}"
            )
        return _fire(
            monitor,
            message,
            link=link,
            now=now,
            window_start=window_start,
            value=value,
            threshold=threshold,
            good=good,
        )

    if kind == "measure_drop_points":
        n = unit_count(project, topic_id, lens, window)
        n_before = unit_count(project, topic_id, lens, base)
        if n < MIN_UNITS or n_before < MIN_UNITS:
            return None
        # A step someone marked as expected in the days the drop compares is
        # not a drop to send: it skips that step until it leaves them.
        if expected_step(project, topic_id, measure_id, base[0], now):
            return None
        value, measured = current_reading(project, topic_id, lens, measure_id, window)
        earlier, had = current_reading(project, topic_id, lens, measure_id, base)
        if value is None or earlier is None or min(measured, had) < MIN_UNITS:
            return None
        drop = earlier - value
        if drop < threshold:
            return None
        message = (
            f"{where}: {label} fell {round(drop * 100)} points to "
            f"{fmt_value(measure_id, value)} over the last 24 hours, from "
            f"{fmt_value(measure_id, earlier)} the week before (alert at "
            f"{round(threshold * 100)} points). {n:,} {many}.\n{link}"
        )
        return _fire(
            monitor,
            message,
            link=link,
            now=now,
            window_start=window_start,
            value=drop,
            threshold=threshold,
        )

    if kind == "volume_below":
        assert topic_id is not None  # a TOPIC_ONLY kind, checked above
        level = count_reading(project, config, topic_id, lens, threshold, now)
        value, span, line = level.value, level.span, level.line
        # Too few to judge, or nothing arrived or was read: neither is fewer.
        # A project that stopped sending would else be told it got better.
        if value is None or line is None:
            return None
        state = "under" if value < line else "over"
        entry = {"state": state, "value": round(value, 2), "at": now.isoformat()}
        since = _under_since(_last_state(monitor.logs), now) if value < line else None
        held = since is not None and now - since >= COUNT_HELD
        if since is not None and not held:
            entry["since"] = since.isoformat()
        _append(monitor, entry)
        if not held:
            return None
        quiet = growth.all_words(line / threshold - 1, many) if threshold else ""
        beside = f", {quiet}" if line <= threshold * (1 - growth.ALL_MOVED) else ""
        good = f"{where} is back under {count_line(threshold, one, many)}"
        link = _topic_url(monitor.project_id, lens, topic_id, days=(now - span, now))
        message = (
            f"{good}: {count_words(value)} a day "
            f"over the last {span_words(span)}{beside}.\n{link}"
        )
        return _fire(
            monitor,
            message,
            link=link,
            now=now,
            window_start=now - span,
            value=round(value, 2),
            threshold=threshold,
            good=good,
        )

    if kind == "volume_jump":
        today = unit_count(project, topic_id, lens, window)
        daily = unit_count(project, topic_id, lens, base) / 7
        if daily < VOLUME_MIN_BASE:
            return None
        own = (today - daily) / daily * 100
        if not own > threshold:
            return None
        # And against the others: a day busier for every topic sends nothing.
        up, meanwhile = day_growth(project, topic_id, today, daily, (window, base))
        if not up > threshold:
            return None
        beside = f", {meanwhile}" if meanwhile else ""
        message = (
            f"{where}: {today:,} {many} in the last 24 hours, up {round(own)}% "
            f"on the daily average of the week before{beside} (alert above "
            f"{whole(threshold)}%).\n{link}"
        )
        return _fire(
            monitor,
            message,
            link=link,
            now=now,
            window_start=window_start,
            value=up,
            threshold=threshold,
        )

    # new_topic: topics and suggestions that appeared since the last look.
    # What the first sort found was asked before: it is not named, also where
    # the project was erased and sorted again since the last look. While a
    # nightly run is under way only what there was when it began is looked at:
    # the first look after it goes on from there, and names all it found once.
    # Whether one is, is asked before its topics are read: they come in sight
    # before it is over.
    until = night.began_at(monitor.project_id) or now
    cursor = _cursor(monitor)
    if config.enabled_at and (cursor is None or cursor < config.enabled_at):
        cursor = config.enabled_at
    topics = Topic.objects.filter(
        project_id=monitor.project_id,
        lens=lens,
        status__in=(TopicStatus.ACTIVE, TopicStatus.CANDIDATE),
        origin__in=("discovered", "review"),
        created_at__lte=until,
    )
    items = TopicReviewItem.objects.filter(
        project_id=monitor.project_id,
        lens=lens,
        state=TopicReviewState.OPEN,
        created_at__lte=until,
    )
    if cursor is not None:
        topics = topics.filter(created_at__gt=cursor)
        items = items.filter(created_at__gt=cursor)
    names = [t.name for t in topics.order_by("created_at")] + [
        r.proposed_name for r in items.order_by("created_at")
    ]
    looked = until if cursor is None else max(cursor, until)
    _append(monitor, {"cursor": looked.isoformat()})
    if not names:
        return None
    shown = ", ".join(names[:NEW_NAMED])
    more = f" and {len(names) - NEW_NAMED} more" if len(names) > NEW_NAMED else ""
    message = f"New in {lens_name(config, lens)}: {shown}{more}.\n{link}"
    return _fire(
        monitor,
        message,
        link=link,
        now=now,
        window_start=cursor,
        value=float(len(names)),
        threshold=threshold,
    )
