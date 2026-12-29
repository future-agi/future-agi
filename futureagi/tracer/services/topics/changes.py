"""Worth your attention: the overview's change cards (E09, F037–F040).

``cards`` picks at most 3 cards (each topic once) from what the lens's
topics did in the window against the compare window, all recomputed on the
filtered units (F123):

- built-in lenses use the story kinds in their priority order
  (want: regression, new, unmet, silent, cost, concentration, grew/fewer,
  most_unresolved; short: regression (a count), silent, unmet, peaks,
  concentration, grew/fewer, most_unresolved);
- the feel lens and custom lenses use the generated set: the biggest drops
  (or "the mix changed"), peaks, the biggest volume change, then the topics
  that end unresolved most.

The first card that can be fixed and tested is the hero (``hero_id``). The
thresholds marked "new" are this chunk's (tune them on real data).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import structlog
from django.core.cache import cache
from django.db.models import Count, F, Q, Sum
from django.db.models.fields.json import KeyTextTransform

from tracer.services.topics import (
    analytics,
    first_seen,
    freshness,
    growth,
    measures,
    night,
    pg_memory,
    stats,
)

logger = structlog.get_logger(__name__)

MAX_CARDS = 3
# Kept as long as the Topics list's copy, keyed the same way.
CARDS_CACHE_S = analytics.OVERVIEW_CACHE_S
CARDS_CACHE_PREFIX = "topics-changes:v2"
MIN_N = 30
DROP_POINTS = 0.03  # overview.js:1369
UNMET_NO_TOOL = 0.5  # new
UNMET_ENDED_BADLY = 0.5  # new
COST_RESOLUTION = 0.85  # overview.js:660
COST_SHARE = 0.10
COST_GUARD = 0.02
PEAK_MIN_N = 30  # new (the prototype's 200 is demo scale)
PEAK_LIFT = 1.6  # overview.js:1392
UNRESOLVED_SHARE = 0.2  # overview.js:1414
MIX_SHARE = 0.10  # overview.js:1374
CONCENTRATION_GAP = -0.08
CONCENTRATION_TOPICS = 2
GENERIC_DROPS = 2
GENERIC_PEAKS = 2
# How a drop's "picked by" line ends on a card whose fix Simulate can test;
# a card that only opens its topic leaves it out.
FIX_TESTED = ", where a fix can be tested"

KIND_CHIP = {
    "regression": "got_worse",
    "mix_changed": "got_worse",
    "new": "new",
    "unmet": "no_tool",
    "cost": "costs_most",
    "silent": "no_errors",
    "concentration": "concentrated",
    "peaks": "concentrated",
    "grew": "grew",
    "fewer": "fewer",
    "most_unresolved": "worth_a_look",
}
NOT_HERO = frozenset({"cost", "unmet", "new", "mix_changed"})
PRIORITY = {
    # The cheaper route comes before "worst on": the design's coding
    # overview shows a drop, a new topic and the cost card (data.js
    # whatChanged), and two concentrated topics would otherwise always fill
    # the last slots.
    "want": (
        "regression",
        "new",
        "unmet",
        "silent",
        "cost",
        "concentration",
        "volume",
        "most_unresolved",
    ),
    "short": (
        "regression",
        "silent",
        "unmet",
        "peaks",
        "concentration",
        "volume",
        "most_unresolved",
    ),
}
SIGNAL_WORDS = {
    "reasked": "asked again",
    "corrected": "corrected the agent",
    "left_mid": "left mid-conversation",
    "asked_human": "asked for a human",
}
BAD_OUTCOMES = ("escalated", "unresolved")


# ── Formatting ──────────────────────────────────────────────────────────────
def _pct(value) -> str:
    return f"{math.floor(value * 100 + 0.5)}%"


def fmt(value, unit: str) -> str:
    if value is None:
        return "–"
    if unit == measures.PCT:
        return _pct(value)
    if unit == measures.USD:
        return f"${value:.3f}" if abs(value) < 0.1 else f"${value:,.2f}"
    if unit == measures.MS:
        return f"{round(value):,} ms"
    if unit == measures.COUNT:
        return f"{round(value):,}"
    return f"{value:.1f}"


def _day(value) -> str:
    return f"{value.strftime('%b')} {value.day}"


def _short_marker(name: str) -> str:
    """A release's name as a card title says it: "Prompt v2.4" is "v2.4",
    but "Agent 1.9" keeps its prefix, since "after 1.9" names nothing."""
    for prefix in ("Prompt ", "Agent ", "Voice model "):
        if name.startswith(prefix):
            rest = name[len(prefix) :]
            return rest if rest[:1] == "v" and rest[1:2].isdigit() else name
    return name


def _period_words(window, compared: dict | None = None) -> tuple[str, str]:
    """(this period, the period before) in words. A compare longer than the
    window (the 30 days before a week) is named for what its counts are: a
    stretch as long as this one, read off the 30 days before."""
    days = (window[1] - window[0]).total_seconds() / 86400
    longer = analytics.count_scale(compared) != 1
    # A window shorter than a week on the 7 days before is set against the
    # same span a week earlier (``analytics._previous``), named as its label
    # names it: "the same day last week".
    label = str((compared or {}).get("label") or "")
    if not longer and label.startswith("Same "):
        return "this period", f"the {label[:1].lower()}{label[1:]}"
    if 6.5 <= days <= 7.5:
        return "this week", (
            "a week in the 30 days before" if longer else "the week before"
        )
    return "this period", (
        "as long in the 30 days before" if longer else "the period before"
    )


def goal_before_words(window, compared: dict | None) -> str:
    """The level a goal goes back to, as its tooltip names it, in the same
    words on the overview's cards and on the topic page: before the release
    the changes are measured against, else the period before ("of the week
    before"; "of the 30 days before" for a longer compare)."""
    marker = compared.get("marker") if isinstance(compared, dict) else None
    if isinstance(marker, dict) and marker.get("name"):
        return f"before {marker['name']}"
    if analytics.count_scale(compared) != 1:
        return "of the 30 days before"
    return f"of {_period_words(window, compared)[1]}"


# ── Goals (overview.js:607-678) ─────────────────────────────────────────────
def floor5(value: float) -> float:
    return math.floor(round(value * 100, 6) / 5) * 5 / 100


def ceil5(value: float) -> float:
    return math.ceil(round(value * 100, 6) / 5) * 5 / 100


def nice_down(value: float) -> int:
    if value < 10:
        return max(1, math.floor(value))
    step = 5 if value < 100 else 10 if value < 1000 else 50
    return max(step, math.floor(value / step) * step)


# What a rate's goal stands on: the level before a drop, the project's
# average, or, for a topic with neither ahead of it, a step from today.
GOAL_BEFORE = "before"
GOAL_AVERAGE = "average"
GOAL_STEP = "step"
# A step is at least this far from today, up to the next 5 points.
STEP_POINTS = 0.03
# A falls-short topic with this many units a day or fewer is no bad topic.
FEW_A_DAY = 5


def _flipped(value, higher_is_better: bool):
    """A rate with higher as better: itself, or what is left of it."""
    return value if value is None or higher_is_better else 1 - value


def _held(goal: float) -> float:
    return max(0.05, min(0.95, goal))


def _goal_line(value, previous, average, higher_is_better: bool):
    """``(what the goal stands on, the level there)``, higher as better: the
    level before a drop of 5 points or more, else the project's average when
    the topic is under it, rounded down to 5 points and between 5% and 95%.
    ``(GOAL_STEP, None)`` when neither is ahead of the topic."""
    v, p, a = (_flipped(x, higher_is_better) for x in (value, previous, average))
    if p is not None and p - v >= 0.05:
        return GOAL_BEFORE, _held(floor5(p))
    if a is not None and v < a:
        return GOAL_AVERAGE, _held(floor5(a))
    return GOAL_STEP, None


def _better(line: float, today: float) -> bool:
    """Whether a goal reads better than today, both as the page writes them."""
    return _whole_pct(round(line, 6)) > _whole_pct(round(today, 6))


def rate_goal(value, previous, average, higher_is_better: bool) -> float | None:
    """A suggested goal for a rate (a fraction), always better than today:
    back to the level before a drop of 5 points or more, else up to the
    project's average, else a step on from today (the next 5 points at least
    3 away). Rounding never leaves a goal at or behind today: it moves a step
    on too. Between 5% and 95%, mirrored for lower-is-better; None when there
    is no better goal in that range (a topic already at 95%)."""
    if value is None:
        return None
    _, line = _goal_line(value, previous, average, higher_is_better)
    today = _flipped(value, higher_is_better)
    if line is None or not _better(line, today):
        line = _held(ceil5(today + STEP_POINTS))
    if not _better(line, today):
        return None
    rounded: float = round(_flipped(line, higher_is_better), 4)
    return rounded


def behind(value, previous, average, higher_is_better: bool) -> bool:
    """Whether a topic is worse than where it was or than the project: it
    dropped 5 points or more, or is under the average by more than its
    rounding. A goal a step on from today never makes a healthy topic one."""
    if value is None:
        return False
    _, line = _goal_line(value, previous, average, higher_is_better)
    return line is not None and _flipped(value, higher_is_better) < line


def count_goal(per_day, prev_per_day) -> int | None:
    """A suggested goal for the units a day of a topic that should have
    fewer: the level before it grew, else a 30% cut to start from. Always
    under today as the page writes it; None for a topic with one a day or
    fewer, which has no lower whole count to aim for."""
    if prev_per_day and per_day >= prev_per_day * 1.15:
        goal = nice_down(prev_per_day)
    else:
        goal = nice_down(per_day * 0.7)
    goal = min(goal, math.floor(per_day + 0.5) - 1)
    return goal if goal >= 1 else None


def rate_goal_why(
    value,
    previous,
    average,
    higher_is_better: bool,
    *,
    many: str = "sessions",
    before: str = "of the period before",
) -> str | None:
    """Why ``rate_goal`` suggests its goal, as the goal's tooltip says it
    (overview.js:675-677): back to the level before a drop, up to the
    project's average, or a step on from today. None without a goal.
    ``before`` names the level before: "of the week before", or "before
    Prompt v2.4" when the change is measured against a release."""
    goal = rate_goal(value, previous, average, higher_is_better)
    if goal is None:
        return None
    basis, _ = _goal_line(value, previous, average, higher_is_better)
    if basis == GOAL_BEFORE:
        # "just under the 92%" when the goal is rounded down from it, "just
        # over" when rounding would have left it at today.
        near = ""
        if abs(goal - previous) >= 0.005:
            near = "just over " if goal > previous else "just under "
        return f"{near}the {_pct(previous)} {before}"
    if basis == GOAL_AVERAGE:
        ahead = _flipped(goal, higher_is_better) - _flipped(average, higher_is_better)
        near = "just past " if ahead >= 0.005 else ""
        return f"{near}the average across all {many}: {_pct(average)}"
    way = "up" if higher_is_better else "down"
    step = f"a step {way} from today's {_pct(value)}"
    if average is None:
        return step
    return f"{step}, already no worse than the {_pct(average)} across all {many}"


def count_goal_why(
    per_day, prev_per_day, *, before: str = "of the period before"
) -> str:
    """Why ``count_goal`` suggests its goal: the level before the topic
    grew, else a 30% cut to start from (overview.js:633-646)."""
    if prev_per_day and per_day >= prev_per_day * 1.15:
        return f"the level {before}: {round(prev_per_day):,} a day"
    return (
        f"a starting goal Topics suggests, 30% under today ({round(per_day):,} "
        "a day). Set your own any time"
    )


# ── Reads ───────────────────────────────────────────────────────────────────
def _store():
    from tracer.services.topics import store

    return store


def _series_ids(project, unit, filters, span):
    """The filtered units over the 14 days a card draws, or None."""
    if not filters:
        return None
    try:
        from tracer.services.topics import scope
    except ImportError:
        return set()
    try:
        found = scope.matching_unit_ids(str(project.id), unit, filters, span)
    except (ValueError, TimeoutError) as exc:
        logger.warning(
            "topics_changes_series_scope_unreadable", project_id=str(project.id)
        )
        freshness.note_unread(exc)
        return set()
    # A set as it came (scope.AllUnits stays one).
    return None if found is None else found if isinstance(found, set) else set(found)


def _attributed_marker(project, lens, topic_id, window, measure_id):
    """The first release attributed to the topic over ``window`` (the span
    the card's chart draws): ``{"id", "name", "at", "version"}``, where
    ``version`` is the prompt version the release names ("" when none), or
    None."""
    try:
        from tracer.services.topics.release_attribution import attribute
    except ImportError:
        return None
    try:
        markers = (
            attribute(project, lens, topic_id, window=window, measure_id=measure_id)
            or []
        )
    except (LookupError, TypeError, ValueError):
        logger.warning("topics_changes_attribution_failed", topic_id=str(topic_id))
        return None
    for marker in markers:
        if marker.get("attributed"):
            return {
                "id": str(marker["id"]),
                "name": marker["name"],
                "at": marker["at"],
                "version": str(marker.get("version") or ""),
            }
    return None


def _card_marker(marker: dict | None) -> dict | None:
    """The release as a card names it: ``{"id", "name", "at"}``."""
    if not marker:
        return None
    return {key: marker[key] for key in ("id", "name", "at")}


def _concentration(project, lens, topic_id, window, measure_id, unit_ids):
    try:
        from tracer.services.topics import split
    except ImportError:
        return None
    try:
        items = split.suggest(
            project,
            lens=lens,
            measure_id=measure_id,
            window=window,
            unit_ids=unit_ids,
            source="live",
            run_id=None,
            topic_id=topic_id,
        )
    except (LookupError, TypeError, ValueError):
        logger.warning("topics_changes_suggest_failed", topic_id=str(topic_id))
        return None
    for item in items or []:
        gap = item.get("gap")
        if gap is not None and gap <= CONCENTRATION_GAP:
            return item
    return None


def _cross(project, lens, other_lens, window, unit_ids) -> dict:
    """{(topic_id, other_topic_id): units} for units sorted into a topic of
    ``lens`` and a topic of ``other_lens``."""
    rows = (
        _store()
        .assignments(
            project, lens, window=window, unit_ids=unit_ids, include_other=False
        )
        .filter(
            fact__assignments__lens=other_lens,
            fact__assignments__deleted=False,
            fact__assignments__topic__isnull=False,
        )
        .order_by()
        .values("topic_id", other=F("fact__assignments__topic_id"))
        .annotate(n=Count("id"))
    )
    return {(str(r["topic_id"]), str(r["other"])): int(r["n"]) for r in rows}


class _WantReads:
    """What the peaks and "mix changed" cards read of What users want, read
    once for both: the units sorted into a topic of each grouping, and the
    want topics' counts with their resolution rate. Those counts are the
    want Topics list's own grouped read (no users), so they come from its
    copy when the list was read on this window (``analytics.shared_read``)."""

    def __init__(self, project, lens, window, unit_ids):
        self.project = project
        self.lens = lens
        self.window = window
        self.unit_ids = unit_ids
        self._cross = None
        self._rows = None

    def cross(self) -> dict:
        if self._cross is None:
            self._cross = _cross(
                self.project, self.lens, "want", self.window, self.unit_ids
            )
        return self._cross

    def rows(self) -> dict:
        if self._rows is None:
            stamp = analytics.data_stamp(
                analytics._latest_read(self.project),
                analytics._taxonomy_version(self.project, "want"),
                analytics.topics_stamp(self.project, "want"),
            )
            self._rows = analytics.topic_aggregates(
                self.project,
                "want",
                window=self.window,
                unit_ids=self.unit_ids,
                measure_id="resolution_rate",
                with_users=False,
                _stamp=stamp,
            )
        return self._rows


def _cheaper_model(project, lens, topic_id, window, unit_ids, resolution, cost):
    """The cheapest model that already serves the topic at its resolution
    (within 2 points) on 30+ units whose cost is known: {"model", "cost", "n",
    "resolution"} (the units it served and how many it resolved), or None."""
    model = KeyTextTransform("model", "fact__attrs")
    rows = (
        _store()
        .assignments(
            project, lens, window=window, unit_ids=unit_ids, topic_ids=[topic_id]
        )
        .order_by()
        .values(model_name=model)
        .annotate(
            n=Count("id"),
            resolved=measures.count_if(Q(fact__outcome__in=list(measures.RESOLVED))),
            cost_sum=Sum(measures.json_number("cost_usd", "fact__metrics")),
            cost_n=Count(measures.json_number("cost_usd", "fact__metrics")),
        )
    )
    best = None
    for row in rows:
        n = int(row["n"] or 0)
        cost_n = int(row["cost_n"] or 0)
        if not row["model_name"] or cost_n < MIN_N:
            continue
        per = float(row["cost_sum"] or 0) / cost_n
        rate = int(row["resolved"] or 0) / n
        if rate < resolution - COST_GUARD or per >= cost:
            continue
        if best is None or per < best["cost"]:
            best = {"model": row["model_name"], "cost": per, "n": n, "resolution": rate}
    return best


def _route_chip(row: dict) -> str:
    """The cheaper-route card's chip. "costs_most" only on the row the topic
    list marks Costs the most (its chips, read from the same rows: the top
    spend holding COSTS_MOST_SHARE of it), so one page never names two
    topics, or a topic the list does not mark. Else "cheaper" (Could run
    cheaper): the card is there only when a cheaper model already serves the
    topic. The overview shows no chip on a cost card (its title says it); the
    chip is for the API's other readers."""
    return "costs_most" if "costs_most" in (row.get("chips") or []) else "cheaper"


def cheaper_model(project, lens, topic_id, window, unit_ids, resolution, cost):
    """``_cheaper_model`` for the topic page's Cheaper model step."""
    return _cheaper_model(project, lens, topic_id, window, unit_ids, resolution, cost)


_VERSION_COLUMNS = ("prompt_version", "service_version")


def _pinned_versions(filters) -> set[str]:
    """The one prompt or service version each such filter holds the units to
    ("Prompt version is v2.4"); a column held to several keeps none."""
    from tracer.services.topics.scope import pinned_values

    pinned = pinned_values(filters or [])
    held = set()
    for column in _VERSION_COLUMNS:
        values = pinned.get(column) or []
        if len(values) == 1 and values[0]:
            held.add(str(values[0]))
    return held


def _release_kept(marker, versions: set[str]) -> bool:
    """Whether ``versions`` (``_pinned_versions``) name the release
    ``marker``, by its name ("v2.4") or the version it names ("Prompt v2.4"
    names "v2.4")."""
    if not marker or not versions:
        return False
    named = str(marker.get("version") or "")
    return marker.get("name") in versions or bool(named and named in versions)


def _filtered_note(
    project,
    unit,
    lens,
    topic_id,
    window,
    unit_ids,
    marker,
    words,
    *,
    move: str = "drop",
):
    """F123: whether the filters keep only the release's units (no before)
    or none of them; None when they keep a mix, or nothing narrows. A unit is
    on the release when its service or prompt version is the release's name,
    or its prompt version is the version a prompt release names ("v2.4" for
    "Prompt v2.4"). ``move`` names the worse change: a drop where higher is
    better, else a rise."""
    if unit_ids is None or not marker:
        return None
    members = _store().assignments(
        project, lens, window=window, unit_ids=unit_ids, topic_ids=[topic_id]
    )
    total = members.count()
    if not total:
        return None
    name = marker["name"]
    on = Q(fact__attrs__service_version=name) | Q(fact__attrs__prompt_version=name)
    version = marker.get("version")
    if version:
        on |= Q(fact__attrs__prompt_version=version)
    on_release = members.filter(on).count()
    if on_release == total:
        return "only", f"Filtered to {name} only, so there is no before"
    if on_release == 0:
        return (
            "none",
            f"The filters leave out {name}, so this {move} is not in these {words['many']}",
        )
    return None


# ── Cards ───────────────────────────────────────────────────────────────────
def _rate_change(measure_id: str, now_group: dict, before_group: dict) -> dict:
    """{value, previous, delta, n, n0} of a topic's measure between two
    grouped reads: ``n`` and ``n0`` are the units with a reading of it."""
    value = measures.from_aggregates(measure_id, now_group) if now_group else None
    previous = (
        measures.from_aggregates(measure_id, before_group) if before_group else None
    )
    delta = value - previous if value is not None and previous is not None else None
    return {
        "value": value,
        "previous": previous,
        "delta": delta,
        "n": measures.readings(measure_id, now_group),
        "n0": measures.readings(measure_id, before_group),
    }


def _relative_change(change: dict) -> bool:
    """A change of money, time or a score worth a card: large
    (``analytics.moved_far``), on 30+ units with a reading each side. Nothing
    tests it, so its card says that and is no alarm."""
    if change["n"] < MIN_N or change["n0"] < MIN_N:
        return False
    return analytics.moved_far(change["value"], change["previous"])


def _effective_compare(compare: str, window) -> str:
    """Cards always need a before: with no compare, the period before."""
    if compare and compare != "none":
        return compare
    days = (window[1] - window[0]).total_seconds() / 86400
    return "prev7" if days <= 8 else "prev30"


@pg_memory.parallel_fallback()
@measures.one_votes_measure
def cards(
    project,
    lens: str,
    *,
    window,
    compare: str,
    measure_id: str,
    unit_ids,
    filters: list[dict],
    _stamp: str | None = None,
    _before_of: Callable[[], int] | None = None,
) -> dict:
    """E09: {"hero_id", "cards": [...]} (CONTRACT §2.7.2).

    Kept CARDS_CACHE_S per exact window and request, keyed as the Topics
    list's copy is (the newest read, the taxonomy version and
    ``analytics.topics_stamp``); the page reads both beside each other on
    one window. A drop's why link is looked up on every read, outside the
    copy. The cards' Topics list is read without the users and the daily
    series (``analytics.topic_rows``'s ``_context["lean"]``), which no card
    reads: the users alone are a pass over every unit of the window.

    ``_stamp`` is the lens's ``analytics.data_stamp`` when the caller has
    read it for the rows it shows these cards beside (All projects): the
    cards are then of the same grouped reads, though reads land meanwhile.
    ``_before_of`` gives the units of the compare window, where that caller
    reads them too (``analytics.topic_rows``)."""
    # The cards test their changes with scipy: imported beside these reads.
    stats.warm()
    measure_id = measures.parse_id(measure_id)
    if _stamp is None:
        version = analytics._taxonomy_version(project, lens)
        topics = analytics.topics_stamp(project, lens)
        stamp = analytics.data_stamp(analytics._latest_read(project), version, topics)
    else:
        stamp = _stamp
        _, version, topics = json.loads(stamp)
    key = _cards_key(
        project,
        lens,
        window=window,
        compare=compare,
        measure_id=measure_id,
        unit_ids=unit_ids,
        filters=filters,
        stamp=stamp,
    )

    def current() -> dict | None:
        try:
            found = cache.get(key)
        except Exception:  # noqa: BLE001 - a cache outage only costs a read
            return None
        if not isinstance(found, dict) or "result" not in found:
            return None
        # All projects keeps a card with its own page.
        freshness.note_kept(found, CARDS_CACHE_S)
        return found

    built: list[dict] = []

    def build() -> tuple[dict, bool]:
        why_rows: list[dict] = []
        result = _cards_body(
            project,
            lens,
            window=window,
            compare=compare,
            measure_id=measure_id,
            unit_ids=unit_ids,
            filters=filters,
            why_rows=why_rows,
            stamp=stamp,
            before_of=_before_of,
        )
        made = freshness.entry(result=result, why_rows=why_rows)
        built.append(made)
        if analytics.short_of_last(last, project):
            return made, True
        try:
            cache.set(key, made, freshness.life(CARDS_CACHE_S))
        except Exception:  # noqa: BLE001 - a cache outage only costs a read
            logger.warning("topics_changes_cache_unwritable", exc_info=True)
        return made, True

    # A new batch of reads serves the cards built before it while the next
    # are read (``analytics.serve_last``), and so does a nightly run that
    # changed the topics (``night.shown``); any other topic or taxonomy change
    # reads again at once.
    shown_version, shown_topics = night.shown(project, lens, version, topics)
    last = analytics.last_key(
        "cards",
        project.id,
        {
            "lens": lens,
            "window": [analytics._iso(window[0]), analytics._iso(window[1])],
            "compare": compare,
            "measure": measure_id,
            "ids": analytics.ids_digest(unit_ids),
            "filters": filters or [],
            "version": shown_version,
            "topics": shown_topics,
        },
    )
    cached = analytics.serve_last(
        last, current, build, analytics.refreshing_result, project
    )
    result: dict = cached["result"]
    if built and cached is built[0]:
        # Built by this read: its drops' why links are looked up already.
        return result
    rows = cached.get("why_rows") or []
    against = _effective_compare(compare, window)
    refs = (
        analytics.why_refs(project, lens, rows, window, measure_id, against)
        if rows
        else {}
    )
    for card in result["cards"]:
        if card["kind"] == "regression":
            card["why"] = refs.get(card["topic_id"])
    return result


def _cards_key(
    project, lens, *, window, compare, measure_id, unit_ids, filters, stamp: str
) -> str:
    """The cards' copy: the request and the lens's ``analytics.data_stamp``
    (the newest read, the taxonomy version and the topics)."""
    payload = {
        "window": [analytics._iso(window[0]), analytics._iso(window[1])],
        "compare": compare,
        "measure": measure_id,
        "ids": analytics.ids_digest(unit_ids),
        "filters": filters or [],
        "stamp": stamp,
    }
    raw = json.dumps(payload, sort_keys=True, default=str)
    digest = hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()
    return f"{CARDS_CACHE_PREFIX}:{project.id}:{lens}:{digest}"


def _read_ahead(
    project,
    lens: str,
    *,
    window,
    compare: str,
    measure_id: str,
    unit: str,
    config,
    stamp: str,
    want_reads: _WantReads,
) -> None:
    """The cards' independent reads at once, as the Topics list's first read
    runs its own (``analytics.prefetch``): the window's totals, the rows'
    grouped reads, the series the cards draw and, beside a lens other than
    What users want, its reads. Each is kept (under the stamp, or on
    ``want_reads``), so the cards then read them from their copies."""
    ids = [
        str(t)
        for t in analytics._open_topics(project, lens).values_list("id", flat=True)
    ]

    def totals() -> dict:
        return analytics.window_totals(
            project,
            lens,
            unit,
            window,
            None,
            analytics.resolved_measure(project, measure_id, window),
            stamp=stamp,
        )

    calls: list[Callable[[], object]] = [
        totals,
        lambda: analytics.topic_rows(
            project,
            lens,
            window=window,
            compare=_effective_compare(compare, window),
            measure_id=measure_id,
            unit_ids=None,
            filters=[],
            # The units in the window from the totals' copy, read beside.
            _context={
                "config": config,
                "stamp": stamp,
                "matched_of": lambda: totals()["matched"],
                "lean": True,
            },
        ),
        lambda: analytics.daily(
            project,
            lens,
            ids,
            window=window,
            measure_id=measure_id,
            unit_ids=None,
            _stamp=stamp,
        ),
    ]
    if lens != "want":
        calls += [want_reads.rows, want_reads.cross]
    if lens != "short":
        # A drop names the release it follows: which units carry each
        # release is read (and kept) here, over the span its chart draws.
        end = window[1]
        span_start = min(window[0], end - timedelta(days=analytics.DAILY_DAYS))
        calls.append(lambda: _warm_releases(project, lens, (span_start, end)))
    analytics.prefetch(calls)


def warm_releases(project, lens: str, window) -> None:
    """Works out which units carry each release a drop of the lens may name
    over the days its chart draws (or the whole window when it is longer),
    kept for the cards' own read. No filter narrows it."""
    end = window[1]
    start = min(window[0], end - timedelta(days=analytics.DAILY_DAYS))
    _warm_releases(project, lens, (start, end))


def _warm_releases(project, lens: str, window) -> None:
    try:
        from tracer.services.topics.release_attribution import warm_bases
    except ImportError:
        return
    warm_bases(project, lens, window=window)


def _cards_body(
    project,
    lens: str,
    *,
    window,
    compare: str,
    measure_id: str,
    unit_ids,
    filters: list[dict],
    why_rows: list[dict],
    stamp: str | None = None,
    before_of: Callable[[], int] | None = None,
) -> dict:
    """The cards (``cards``); ``why_rows`` gets the drops' rows the why
    lookup reads, so a copy can look their links up again. ``stamp`` shares
    the grouped reads with the Topics list (``analytics.shared_read``);
    ``before_of`` is ``cards``' own."""
    from tracer.models.topics import Topic, TopicConfig
    from tracer.services.topics.topic_detail import ROUTE_MIN_SAVING

    measure_id = measures.parse_id(measure_id)
    config = TopicConfig.objects.filter(project=project).first()
    unit = getattr(config, "unit", None) or "sessions"
    words = measures.unit_words(project, unit)
    meta = measures.describe(project, measure_id, lens)
    hib = bool(meta["higher_is_better"])
    m_unit = meta["unit"]
    m_label = meta["label"]
    # A worse change is a drop where higher is better, else a rise.
    move = "drop" if hib else "rise"
    start, end = window
    # Peaks and "mix changed" read What users want: once, for both.
    want_reads = _WantReads(project, lens, window, unit_ids)
    if stamp is not None and unit_ids is None and not filters:
        _read_ahead(
            project,
            lens,
            window=window,
            compare=compare,
            measure_id=measure_id,
            unit=unit,
            config=config,
            stamp=stamp,
            want_reads=want_reads,
        )

    # The window's units and the measure over them, read once and kept beside
    # the Topics list's (whose read is the same).
    totals = analytics.window_totals(
        project,
        lens,
        unit,
        window,
        unit_ids,
        analytics.resolved_measure(project, measure_id, window),
        stamp=stamp,
    )
    context: dict[str, Any] = {
        "config": config,
        "stamp": stamp,
        "matched": totals["matched"],
        # Where AI falls short: silent failures against every unit of the
        # window, as the Topics list reads them.
        "base_rates": analytics.window_signal_rates(totals, lens),
        "lean": True,
        "before_of": before_of,
    }
    rows = analytics.topic_rows(
        project,
        lens,
        window=window,
        compare=_effective_compare(compare, window),
        measure_id=measure_id,
        unit_ids=unit_ids,
        filters=filters,
        _context=context,
    )
    if not rows:
        return {"hero_id": None, "cards": []}
    now, prev = context["now"], context["prev"]
    seen = context["seen"]
    compared = context["compare"]
    agg_measure = context["agg_measure"]
    this_period, period_before = _period_words(window, compared)
    # After a figure a day: the 30 days before a week give one a day too, not
    # "a week in the 30 days before".
    longer = analytics.count_scale(compared) != 1
    day_before = "a day in the 30 days before" if longer else period_before
    by_id = {row["id"]: row for row in rows}
    topics = {
        str(t.id): t for t in Topic.objects.filter(project=project, id__in=list(by_id))
    }
    # A topic where handing over to a person is expected is never a
    # concentration card or the hero: its low rate is by design.
    handoffs = {
        tid for tid, t in topics.items() if getattr(t, "expected_handoff", False)
    }

    total = totals["matched"]
    average = totals["measure"] if agg_measure else None
    days = max(1.0, (end - start).total_seconds() / 86400)
    prev_days = days
    if compared["start"] is not None:
        # The days of it that hold data, where its counts are set against those.
        prev_days = compared.get("days_with_data") or max(
            1.0, (compared["end"] - compared["start"]).total_seconds() / 86400
        )
    # Every topic has more than in a part of the period before.
    whole = seen.tells_growth(compared)
    # Whether each topic grew or is fading, as its row's chips say it, and
    # what all units did meanwhile, said beside a topic's own change.
    volume_of = context["volume"]
    all_words = growth.all_words(context["all_change"], words["many"])
    meanwhile = f", {all_words}" if all_words else ""
    project_rates = analytics.silent_base(context.get("base_rates"), now)
    goal_before = goal_before_words(window, compared)

    span = (end - timedelta(days=analytics.DAILY_DAYS), end)
    # A release is looked for over the days the card's chart draws, or the
    # whole window when it is longer: a short window (the past 24 hours)
    # still names the release its chart shows.
    release_span = (min(start, span[0]), end)
    series = analytics.daily(
        project,
        lens,
        list(by_id),
        window=window,
        measure_id=measure_id,
        unit_ids=_series_ids(project, unit, filters, span),
        _stamp=stamp,
    )

    unfiltered_before: dict[str, dict] = {}

    def prev_all() -> dict:
        """The compare window over every unit (no filters), read once, for
        the topics set against it: those the filters leave few units of
        before, or, under a filter holding a version, every one. A topic new
        this week, the usual one, had no unit then: reading it alone reads
        its rows, not every unit of the week before."""
        if "groups" not in unfiltered_before:
            wanted = [
                tid
                for tid in by_id
                if n_of(tid) >= MIN_N and (pinned_versions or n_of(tid, prev) < MIN_N)
            ]
            unfiltered_before["groups"] = analytics.topic_aggregates(
                project,
                lens,
                window=(compared["start"], compared["end"]),
                unit_ids=None,
                measure_id=agg_measure,
                topic_ids=None if len(wanted) == len(by_id) else wanted,
                with_users=False,
                _stamp=stamp,
            )
        return unfiltered_before["groups"]

    def n_of(tid, groups=now) -> int:
        return int((groups.get(tid) or {}).get("n") or 0)

    def share(tid, key) -> float:
        n = n_of(tid)
        return (int((now.get(tid) or {}).get(key) or 0) / n) if n else 0.0

    def ended_badly(tid) -> float:
        n = n_of(tid)
        group = now.get(tid) or {}
        bad = sum(int(group.get(f"o_{b}") or 0) for b in BAD_OUTCOMES)
        return bad / n if n else 0.0

    def frame(tid) -> dict:
        """{"goal", "why", "bad", "count"}: what fixing the topic means, and
        why the goal is where it is."""
        row = by_id[tid]
        if lens == "short":
            per = n_of(tid) / days
            prev_per = n_of(tid, prev) / prev_days if prev else None
            if prev_per is not None and prev_per < per and not whole:
                # No level to go back to, and no change to show.
                prev_per = None
            goal: float | None = count_goal(per, prev_per)
            return {
                "goal": goal,
                "why": count_goal_why(per, prev_per, before=goal_before),
                "bad": per > FEW_A_DAY,
                "count": True,
                "per": per,
                "prev_per": prev_per,
            }
        value = row["measure"]["value"]
        if m_unit == measures.PCT:
            previous = row["measure"]["previous"]
            goal = rate_goal(value, previous, average, hib)
            why = rate_goal_why(
                value,
                previous,
                average,
                hib,
                many=words["many"],
                before=goal_before,
            )
            return {
                "goal": goal,
                "why": why,
                "bad": behind(value, previous, average, hib),
                "count": False,
            }
        # Money, time or a score: nothing tests its change, so none is bad.
        return {"goal": None, "bad": False, "count": False}

    candidates: dict[str, list[dict]] = {}

    def add(kind, tid, score, **card):
        candidates.setdefault(kind, []).append(
            {"kind": kind, "topic_id": tid, "score": score, **card}
        )

    def series_of(tid, *, volume: bool):
        # Every point carries the measure a day as well, so a card that
        # counts can still draw the measure.
        points = series.get(tid, [])
        return [
            {
                "date": p["date"],
                "value": p["sessions"] if volume else p["measure"],
                "sessions": p["sessions"],
                "measure": p["measure"],
            }
            for p in points
        ]

    pinned_versions = _pinned_versions(filters) if unit_ids is not None else set()
    # Regressions: rates by points (a count on falls short).
    for tid, row in by_id.items():
        n, n0 = n_of(tid), n_of(tid, prev)
        if n < MIN_N:
            continue
        name = row["name"]
        if lens == "short":
            per, prev_per = n / days, (n0 / prev_days if n0 else 0)
            # It grew, and its own count is up: the title says how many times.
            if volume_of.get(tid) != growth.GROWN or not 0 < prev_per < per:
                continue
            ratio = per / prev_per
            add(
                "regression",
                tid,
                (per - prev_per) * days,
                title=f"{name}: {ratio:.1f}×".replace(".0×", "×"),
                tooltip=(
                    f"{fmt(per, measures.COUNT)} {words['many']} a day {this_period}, "
                    f"against {fmt(prev_per, measures.COUNT)} {day_before}"
                    f"{meanwhile}."
                ),
                value={
                    "now": per,
                    "before": prev_per,
                    "unit": measures.COUNT,
                    "delta": per - prev_per,
                },
                volume=True,
            )
            continue
        if not agg_measure:
            continue
        # Filters can leave no units before (a filter on the release keeps
        # only units after it): the drop is then found on every unit before,
        # and the card says there is no before (F123). A filter holding the
        # version to the topic's release keeps, in the week before, only the
        # units after the release (a release late in that week leaves it
        # hundreds): none of them is a before either.
        before_group = prev.get(tid) or {}
        fallback = False
        comparable = unit_ids is not None and compared["start"] is not None
        after_release = False
        if comparable and n0 >= MIN_N and pinned_versions:
            # The release is looked up only for a topic worse than every
            # unit before, the only kind this can make a card of.
            trial = _rate_change(
                agg_measure, now.get(tid) or {}, prev_all().get(tid) or {}
            )
            if trial["delta"] is not None and analytics.is_worse(trial["delta"], hib):
                marker = _attributed_marker(
                    project, lens, tid, release_span, measure_id
                )
                if _release_kept(marker, pinned_versions):
                    # Only when this week's units are all on the release
                    # too; a filter that leaves it out keeps its before.
                    kept = _filtered_note(
                        project,
                        unit,
                        lens,
                        tid,
                        window,
                        unit_ids,
                        marker,
                        words,
                        move=move,
                    )
                    after_release = bool(kept) and kept[0] == "only"
        if comparable and (n0 < MIN_N or after_release):
            before_group = prev_all().get(tid) or {}
            fallback = True
        if int(before_group.get("n") or 0) < MIN_N:
            continue
        change = _rate_change(agg_measure, now.get(tid) or {}, before_group)
        if change["delta"] is None or not analytics.is_worse(change["delta"], hib):
            continue
        counts_now = measures.rate_counts(agg_measure, now.get(tid) or {})
        counts_prev = measures.rate_counts(agg_measure, before_group)
        if m_unit == measures.PCT and counts_now and counts_prev:
            if abs(
                change["delta"]
            ) < DROP_POINTS - 1e-12 or not stats.significant_rate_change(
                counts_now[0],
                counts_now[1],
                counts_prev[0],
                counts_prev[1],
                min_points=DROP_POINTS,
                q=None if fallback else row["measure"]["q"],
            ):
                continue
        elif m_unit == measures.PCT:
            continue
        elif not _relative_change(change):
            continue
        tested = m_unit == measures.PCT
        untold = "" if tested else ", not tested against chance"
        add(
            "regression",
            tid,
            abs(change["delta"]) * n,
            _n=n,
            _name=name,
            _fallback=fallback,
            title=f"{name} dropped" if hib else f"{name}: {m_label.lower()} up",
            tooltip=(
                f"{m_label} {fmt(change['previous'], m_unit)} to {fmt(change['value'], m_unit)} "
                f"{this_period}{untold}. Biggest {move} {this_period}: picked by the {move} in "
                f"{m_label.lower()} times {words['many']}{FIX_TESTED}."
            ),
            # "Got worse" is of a change that was tested.
            chip=None if tested else "worth_a_look",
            value={
                "now": change["value"],
                "before": change["previous"],
                "unit": m_unit,
                "delta": change["delta"],
            },
            volume=False,
        )

    # New topics.
    for tid, row in by_id.items():
        first = seen.of(tid)
        if first is None or not seen.new(tid, window) or n_of(tid) < MIN_N:
            continue
        unresolved = share(tid, "o_unresolved")
        add(
            "new",
            tid,
            n_of(tid),
            title=f"New: {row['name']}",
            tooltip=f"First seen {_day(first)}. {_pct(unresolved)} end unresolved.",
            value={
                "now": n_of(tid),
                "before": None,
                "unit": measures.COUNT,
                "delta": None,
            },
            volume=True,
        )

    # Unmet: users ask, the agent has no tool.
    for tid, row in by_id.items():
        if n_of(tid) < MIN_N:
            continue
        if (
            share(tid, "no_tool") >= UNMET_NO_TOOL
            and ended_badly(tid) >= UNMET_ENDED_BADLY
        ):
            add(
                "unmet",
                tid,
                n_of(tid) * ended_badly(tid),
                title=f"Unmet: {row['name']}",
                tooltip=(
                    "Users ask for it, but the agent has no tool that can do it. "
                    f"{_pct(ended_badly(tid))} end badly."
                ),
                value={
                    "now": ended_badly(tid),
                    "before": None,
                    "unit": measures.PCT,
                    "delta": None,
                },
                volume=False,
                action={"id": "copy_request", "label": "Open topic"},
            )

    # Silent failures: users struggle, few errors are logged (F032).
    for tid, row in by_id.items():
        signal = analytics.silent_signal(
            now.get(tid) or {}, project_rates, expected_handoff=tid in handoffs
        )
        if not signal:
            continue
        rate = share(tid, f"s_{signal}")
        base = project_rates.get(signal) or 0.0
        add(
            "silent",
            tid,
            (rate - base) * n_of(tid),
            title=f"{row['name']}: users struggle, few errors logged",
            tooltip=(
                f"{_pct(rate)} of users {SIGNAL_WORDS[signal]} ({_pct(base)} overall). "
                "Error Feed shows little."
            ),
            value={
                "now": rate,
                "before": base,
                "unit": measures.PCT,
                "delta": rate - base,
            },
            volume=False,
        )

    # Cost: a cheaper route for well-served, high-volume requests (F279).
    if lens == "want":
        best = None
        for tid, row in by_id.items():
            resolution = share(tid, "o_resolved")
            cost = row.get("cost")
            if (
                # The units whose cost is known: what one costs is over them.
                int((now.get(tid) or {}).get("cost_n") or 0) < MIN_N
                or resolution < COST_RESOLUTION
                or (row["share"] or 0) < COST_SHARE
                or not cost
            ):
                continue
            if best is None or cost["total_usd"] > best[1]["cost"]["total_usd"]:
                best = (tid, row, resolution)
        if best is not None:
            tid, row, resolution = best
            per = row["cost"]["per_session_usd"]
            cheaper = (
                _cheaper_model(project, lens, tid, window, unit_ids, resolution, per)
                if per
                else None
            )
            # No card without a model that serves it for clearly less: the
            # saving the topic's own page asks of a route.
            saving = 1 - cheaper["cost"] / per if cheaper else 0.0
            if cheaper and saving >= ROUTE_MIN_SAVING:
                add(
                    "cost",
                    tid,
                    row["cost"]["total_usd"],
                    # "Costs the most" only where the topic list says it.
                    chip=_route_chip(row),
                    title=(
                        f"Same answers for less: {row['name']} on a cheaper route "
                        f"(estimated {_pct(saving)} lower cost)"
                    ),
                    tooltip=(
                        f"{_pct(resolution)} resolved and {_pct(row['share'])} of "
                        f"{words['many']}: the biggest spend that a cheaper model could serve."
                    ),
                    value={
                        "now": per,
                        "before": cheaper["cost"],
                        "unit": measures.USD,
                        "delta": None,
                    },
                    volume=False,
                )

    # Volume: the biggest change in units, of the topics that grew or are
    # fading and whose own count went that way (the card's title says it). A
    # compare longer than the window (the 30 days before a week) is counted
    # at the window's length.
    scale = analytics.count_scale(compared)
    volume = []
    for tid in by_id:
        n, n0_raw = n_of(tid), n_of(tid, prev)
        n0 = round(n0_raw * scale) if scale != 1 else n0_raw
        if not n0:
            continue
        r = (n - n0) / n0
        if volume_of.get(tid) == (growth.GROWN if r > 0 else growth.FADING) and r:
            volume.append((abs(r), tid, r, n, n0))
    volume.sort(key=lambda v: (-v[0], v[1]))
    for _, tid, r, n, n0 in volume[:1]:
        kind = "grew" if r > 0 else "fewer"
        add(
            "volume",
            tid,
            abs(r),
            title=f"{by_id[tid]['name']} {'up' if r > 0 else 'down'} {_pct(abs(r))} {this_period}",
            tooltip=(
                f"{fmt(n, measures.COUNT)} {words['many']} {this_period} against "
                f"{fmt(n0, measures.COUNT)} {period_before}{meanwhile}."
            ),
            value={"now": n, "before": n0, "unit": measures.COUNT, "delta": n - n0},
            volume=True,
            chip=kind,
            card_kind=kind,
        )

    # The topics that end unresolved most, of those with as many units as every
    # other kind asks for: a share of a handful is one conversation.
    for tid, row in by_id.items():
        unresolved = share(tid, "o_unresolved")
        if n_of(tid) >= MIN_N and unresolved >= UNRESOLVED_SHARE:
            k = int((now.get(tid) or {}).get("o_unresolved") or 0)
            add(
                "most_unresolved",
                tid,
                unresolved,
                title=f"{row['name']}: {_pct(unresolved)} end unresolved",
                tooltip=(
                    f"{fmt(k, measures.COUNT)} of its {fmt(n_of(tid), measures.COUNT)} "
                    f"{words['many']} {this_period} ended unresolved."
                ),
                value={
                    "now": unresolved,
                    "before": None,
                    "unit": measures.PCT,
                    "delta": None,
                },
                volume=False,
            )

    # Peaks: a topic that over-indexes on one request (falls short, generic).
    def peaks():
        cross = want_reads.cross()
        if not cross:
            return
        # Only the want topics' sizes: no users (a distinct count costs more
        # than the rest of the read).
        want_rows = want_reads.rows()
        want_names = {
            str(t.id): t.name
            for t in Topic.objects.filter(
                project=project, id__in=[w for _, w in cross if w in want_rows]
            )
        }
        picks = []
        for (tid, wid), n in cross.items():
            if (
                tid not in by_id
                or analytics._is_other(by_id[tid])
                or wid not in want_names
                or n < PEAK_MIN_N
            ):
                continue
            w_n = int((want_rows.get(wid) or {}).get("n") or 0)
            t_n = n_of(tid)
            if not w_n or not t_n or not total:
                continue
            lift = (n / w_n) / (t_n / total)
            if lift >= PEAK_LIFT:
                picks.append((lift, tid, wid, n, w_n, t_n))
        picks.sort(key=lambda p: (-p[0], p[1], p[2]))
        used_want = set()
        for lift, tid, wid, n, w_n, t_n in picks:
            if wid in used_want:
                continue
            used_want.add(wid)
            name, want = by_id[tid]["name"], want_names[wid]
            add(
                "peaks",
                tid,
                lift,
                title=f"{name} peaks on {want.lower()}",
                tooltip=(
                    f"{_pct(n / w_n)} of {want} {words['many']} end {name.lower()}, "
                    f"against {_pct(t_n / total)} across all {words['many']}."
                ),
                value={
                    "now": n / w_n,
                    "before": t_n / total,
                    "unit": measures.PCT,
                    "delta": None,
                },
                volume=False,
            )

    def card_for(candidate) -> dict | None:
        tid = candidate["topic_id"]
        row = by_id[tid]
        kind = candidate.get("card_kind") or candidate["kind"]
        fr = frame(tid)
        marker = None
        note = None
        title = candidate["title"]
        value = dict(candidate["value"])
        if kind == "regression" and not fr["count"]:
            marker = _attributed_marker(project, lens, tid, release_span, measure_id)
            filtered = (
                _filtered_note(
                    project,
                    unit,
                    lens,
                    tid,
                    window,
                    unit_ids,
                    marker,
                    words,
                    move=move,
                )
                if marker
                else None
            )
            # A drop found only on unfiltered units shows only when the
            # filters keep the release alone: then there is no before.
            if candidate.get("_fallback") and not (filtered and filtered[0] == "only"):
                return None
            if filtered:
                note = filtered[1]
                if filtered[0] == "only":
                    # No before: the card names the topic, not a drop.
                    value["before"] = None
                    value["delta"] = None
                    title = row["name"]
                marker = None
            elif marker and hib:
                title = f"{row['name']} dropped after {_short_marker(marker['name'])}"
        # Only a drop's card draws the goal: the other kinds' numbers are not
        # the measure the goal is set on.
        goal = fr["goal"] if kind in ("regression", "mix_changed") else None
        chip = candidate.get("chip") or KIND_CHIP.get(kind, "worth_a_look")
        return {
            "kind": kind,
            "topic_id": tid,
            "title": title,
            "tooltip": candidate["tooltip"],
            "value": value,
            "goal": goal,
            "goal_why": fr.get("why") if goal is not None else None,
            "chip": chip,
            "series": series_of(tid, volume=candidate.get("volume", False)),
            "marker": _card_marker(marker),
            "action": candidate.get("action"),
            "why": None,
            "filtered_note": note,
            "_bad": fr["bad"],
            "_row": row,
            "_frame": fr,
        }

    chosen: list[dict] = []
    used: set[str] = set()

    def read_drops_ahead(limit: int) -> None:
        """The releases behind the drops a card may name, read at once for
        the first ``limit`` drops in the order ``take`` picks them (each
        topic's attribution is kept), so picking them reads their copies."""
        drops = [
            candidate["topic_id"]
            for candidate in sorted(
                candidates.get("regression", []),
                key=lambda c: (-c["score"], c["topic_id"]),
            )
            if (candidate.get("card_kind") or candidate["kind"]) == "regression"
            and candidate["topic_id"] not in used
            and not frame(candidate["topic_id"])["count"]
        ]
        analytics.prefetch(
            [
                lambda tid=tid: _attributed_marker(
                    project, lens, tid, release_span, measure_id
                )
                for tid in list(dict.fromkeys(drops))[:limit]
            ]
        )

    def take(kind, limit=None):
        taken = 0
        for candidate in sorted(
            candidates.get(kind, []), key=lambda c: (-c["score"], c["topic_id"])
        ):
            if len(chosen) >= MAX_CARDS or (limit is not None and taken >= limit):
                return
            if candidate["topic_id"] in used:
                continue
            card = card_for(candidate)
            if card is None:
                continue
            used.add(candidate["topic_id"])
            chosen.append(card)
            taken += 1

    if lens in PRIORITY:
        if lens == "short":
            peaks()
        for kind in PRIORITY[lens]:
            if len(chosen) >= MAX_CARDS:
                # Every card is picked: the kinds left would only be read.
                break
            if kind == "regression":
                read_drops_ahead(MAX_CARDS - len(chosen))
            if kind == "concentration":
                _concentration_cards(
                    candidates,
                    by_id,
                    frame,
                    used | handoffs,
                    project,
                    lens,
                    window,
                    measure_id,
                    unit_ids,
                    m_unit,
                )
            take(kind)
    else:
        _mix_changed(candidates, project, lens, window, want_reads)
        read_drops_ahead(GENERIC_DROPS)
        take("regression", GENERIC_DROPS)
        peaks()
        take("peaks", GENERIC_PEAKS)
        take("volume", 1)
        take("most_unresolved")

    regression_rows = [c["_row"] for c in chosen if c["kind"] == "regression"]
    why_rows.extend(
        {"id": row["id"], "measure": row["measure"]} for row in regression_rows
    )
    against = _effective_compare(compare, window)
    refs = (
        analytics.why_refs(project, lens, regression_rows, window, measure_id, against)
        if regression_rows
        else {}
    )

    hero_id = None
    out = []
    for index, card in enumerate(chosen, start=1):
        card_id = f"c{index}"
        row = card.pop("_row")
        bad = card.pop("_bad")
        fr = card.pop("_frame")
        # The catch-all Other is not a kind of request anyone can fix, and a
        # topic that clearly got better is not the one to fix first, even
        # below its goal (voice's Billing question, up 21 points).
        eligible = (
            lens != "feel"
            and card["kind"] not in NOT_HERO
            and card["topic_id"] not in handoffs
            and not analytics._is_other(row)
            and share(card["topic_id"], "no_tool") < analytics.NO_TOOL_SHARE
            and bad
            and not _improved(row, hib, volume_of.get(card["topic_id"]), fr)
        )
        if eligible and hero_id is None:
            hero_id = card_id
            if card["kind"] != "regression":
                # The hero tells what fixing the topic means: the measure (a
                # count a day on falls short), its goal and its 14 days.
                _hero_frame(card, row, fr, m_unit, series_of)
        if card["action"] is None:
            card["action"] = (
                {"id": "simulate_fix", "label": "Simulate fix"}
                if eligible
                else {"id": "open_topic", "label": "Open topic"}
            )
        # Only a card whose fix can be simulated says one can be tested.
        if card["action"]["id"] != "simulate_fix" and card.get("tooltip"):
            card["tooltip"] = card["tooltip"].replace(FIX_TESTED, "")
        if card["kind"] == "regression":
            card["why"] = refs.get(card["topic_id"])
        out.append({"id": card_id, **card})
    return {"hero_id": hero_id, "cards": out}


def _improved(
    row: dict, hib: bool, volume: str | None = None, fr: dict | None = None
) -> bool:
    """Whether the topic clearly moved the right way this period. On a frame
    that counts (Where AI falls short) the count is the story: it is fading
    (``growth``). Otherwise its measure changed significantly, and not for
    the worse."""
    if fr and fr.get("count"):
        return volume == growth.FADING
    measure = row.get("measure") or {}
    delta = measure.get("delta")
    return (
        bool(measure.get("significant"))
        and delta is not None
        and abs(delta) > 1e-12
        and not analytics.is_worse(delta, hib)
    )


def _hero_frame(card: dict, row: dict, fr: dict, m_unit: str, series_of) -> None:
    """Puts the topic's frame on a hero card that is not a drop."""
    if fr.get("count"):
        per, prev_per = fr.get("per"), fr.get("prev_per")
        card["value"] = {
            "now": per,
            "before": prev_per,
            "unit": measures.COUNT,
            "delta": per - prev_per if per is not None and prev_per else None,
        }
        card["series"] = series_of(card["topic_id"], volume=True)
    else:
        measure = row.get("measure") or {}
        card["value"] = {
            "now": measure.get("value"),
            "before": measure.get("previous"),
            "unit": m_unit,
            "delta": measure.get("delta"),
        }
        card["series"] = series_of(card["topic_id"], volume=False)
    card["goal"] = fr.get("goal")
    card["goal_why"] = fr.get("why") if card["goal"] is not None else None


def _whole_pct(value: float) -> int:
    """A rate as the card prints it: whole percent, halves rounded up."""
    return math.floor(float(value) * 100 + 0.5)


def _shown_points(why: str, group_value: float, rest_value: float) -> str:
    """``why`` ("Language = Go is 20 points lower on …") with its points
    taken from the two rounded rates the card prints beside it (41% and
    62% read 21 points, though 41.3 against 61.7 is 20.4)."""
    points = abs(_whole_pct(group_value) - _whole_pct(rest_value))
    return re.sub(r" is \d+ points? ", f" is {points} points ", why, count=1)


def _worst_group(item: dict) -> str:
    """The group a topic is worst on, in words: "worst on English", and for a
    range of numbers "worst where Turn number is 4 or more"."""
    label = str(item.get("label") or "")
    group = str(item.get("why") or "").split(" is ", 1)[0]
    if " = " in group:
        return f"worst on {group.split(' = ', 1)[1]}"
    if not label or not group.startswith(f"{label} "):
        return f"worst on {group or label}"
    range_ = group[len(label) + 1 :]
    if range_.startswith("≥ "):
        range_ = f"{range_[2:]} or more"
    elif range_.startswith("< "):
        range_ = f"under {range_[2:]}"
    return f"worst where {label} is {range_}"


def _concentration_cards(
    candidates,
    by_id,
    frame,
    used,
    project,
    lens,
    window,
    measure_id,
    unit_ids,
    m_unit: str,
):
    """Up to 2 bad topics whose worst value of one property sits 8 points
    (or 8%) under the rest of the topic. ``m_unit`` is the measure's
    catalog unit."""
    if candidates.get("concentration") is not None:
        return
    candidates["concentration"] = []
    bad = [
        tid
        for tid, row in sorted(
            by_id.items(), key=lambda pair: -int(pair[1]["sessions"] or 0)
        )
        if tid not in used
        and not analytics._is_other(row)
        and int(row["sessions"] or 0) >= MIN_N
        and frame(tid)["bad"]
    ][:CONCENTRATION_TOPICS]
    # Each topic's suggestions at once (each read on its own), then in order.
    found: dict[str, dict | None] = {}

    def suggest(tid):
        return lambda: found.__setitem__(
            tid, _concentration(project, lens, tid, window, measure_id, unit_ids)
        )

    analytics.prefetch([suggest(tid) for tid in bad])
    for tid in bad:
        if tid not in found:
            found[tid] = _concentration(
                project, lens, tid, window, measure_id, unit_ids
            )
        item = found[tid]
        if not item:
            continue
        why = str(item.get("why") or "")
        # The card draws the group against the rest of its topic ("47% vs
        # 80% for the rest"), as a peak draws its ask against all; without
        # the group's own values it keeps the topic's.
        group_value = item.get("group_value")
        rest_value = item.get("rest_value")
        compared = group_value is not None and rest_value is not None
        if (
            group_value is not None
            and rest_value is not None
            and why
            and m_unit == measures.PCT
        ):
            why = _shown_points(why, group_value, rest_value)
        candidates["concentration"].append(
            {
                "kind": "concentration",
                "topic_id": tid,
                "score": abs(float(item.get("gap") or 0)),
                "title": f"{by_id[tid]['name']}: {_worst_group(item)}",
                "tooltip": why or item.get("gap_label") or "",
                "value": {
                    "now": group_value if compared else by_id[tid]["measure"]["value"],
                    "before": rest_value if compared else None,
                    "unit": m_unit,
                    "delta": item.get("gap"),
                },
                "volume": False,
            }
        )


def _mix_changed(candidates, project, lens, window, want_reads: _WantReads):
    """Generic drops caused by a new request joining the topic: a want topic
    first seen in the window that is 10%+ of the topic's units."""
    drops = candidates.get("regression") or []
    if not drops or lens == "want":
        return
    from tracer.models.topics import Topic

    # First seen when its first session started: never after the topic was
    # stored, so one stored before the window is no candidate.
    found = list(
        Topic.objects.filter(
            project=project,
            lens="want",
            first_seen_at__gte=window[0],
            status__in=("active", "candidate"),
        )
    )
    seen = first_seen.read(project, "want", [t.id for t in found])
    new_want = {str(t.id): t.name for t in found if seen.new(t.id, window)}
    if not new_want:
        return
    cross = want_reads.cross()
    want_rows = want_reads.rows()
    for candidate in drops:
        tid = candidate["topic_id"]
        n = candidate.get("_n") or sum(v for (t, _), v in cross.items() if t == tid)
        best = None
        for (t, wid), count in cross.items():
            if t != tid or wid not in new_want:
                continue
            share = count / n if n else 0.0
            if share >= MIX_SHARE and (best is None or share > best[1]):
                best = (wid, share)
        if best is None:
            continue
        wid, share = best
        resolved = (want_rows.get(wid) or {}).get("value")
        candidate["card_kind"] = "mix_changed"
        candidate["title"] = (
            f"{candidate.get('_name') or 'This topic'}: the mix changed"
        )
        candidate["tooltip"] = (
            f"New {new_want[wid]} ({_pct(resolved or 0)} resolved) is {_pct(share)} of it now."
        )
