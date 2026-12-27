"""The conversation map (E33): one lens of a project's topics drawn as dots.

Each dot stands for about ``sessions_per_point`` units of the 14 days ending
at ``end``. Positions come from the nightly layout (``TopicMapLayout`` and
``TopicMapPoint``, written by ``ee.agenthub.topics.map_job``), so groups stay
put from one night to the next; units read since then are drawn hollow
(``placed``: placed by neighbours and read after the layout ran).

The catch-all topic (a top-level topic named "Other", which the overview also
lists last) is not a kind of request: its units draw with the units that fit
no topic, as the map's Other, and suggestions are carved out of both.

Sizes and outcome mixes are exact counts over the store's assignments for the
7 days ending at ``end`` (``prev_size`` for the 7 days before). Dots are a
deterministic sample: units in md5(unit_id) order, so the same unit is picked
in every lens and dots keep their ids when the grouping changes. Small groups
get at least ``MIN_DOTS`` dots this week and ``MIN_DOTS_LAST`` last week.

Optional parts come from other modules and are skipped when absent: failing
parts and regions (``map_lobes``), release markers
(``release_attribution``) and "Show me" links (``map_lobes.highlights``).
"""

from __future__ import annotations

import contextvars
import hashlib
import math
import re
import threading
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.core.cache import cache
from django.db.models import (
    Case,
    CharField,
    Count,
    Exists,
    F,
    IntegerField,
    Lookup,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
    Window,
)
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import MD5, Cast, RowNumber
from django.utils import timezone

from tracer.services.topics import first_seen, growth, night, pg_memory
from tracer.utils.skill_files_read import nonspan_attributes, reserved_value_key

logger = structlog.get_logger(__name__)

SPP_STEPS = (1, 2, 5, 10, 12, 15, 20, 25, 30, 40, 50, 60, 75, 90, 100, 120, 150)
MAX_DOTS_WEEK = 2100
MIN_DOTS = 10
MIN_DOTS_LAST = 3
DAYS = 14
WEEK = 7
MAPPED = ("want", "short", "feel", "did")
OUTCOME_BUCKET = {
    "resolved": "resolved",
    "partially_resolved": "partial",
    "escalated": "escalated",
    "unresolved": "unresolved",
    "abandoned": "unresolved",
    "unclear": "unclear",
}
BUCKETS = ("resolved", "partial", "escalated", "unresolved", "unclear")
FACT_OUTCOMES = {
    "resolved": ("resolved",),
    "partial": ("partially_resolved",),
    "escalated": ("escalated",),
    "unresolved": ("unresolved", "abandoned"),
    "unclear": ("unclear",),
}
BAD = frozenset({"unresolved", "escalated"})
CAT_SEQ = (2, 6, 3, 5, 7, 4)
# Palette slots close enough in hue to read as one colour side by side
# (amber 4 and orange 6): near groups never take both.
LOOK_ALIKE = {4: frozenset({6}), 6: frozenset({4})}
# Groups whose centres are closer than this many times their two radii
# together count as side by side and never share a colour.
NEAR_RADII = 2.0
EMERGING_COLOR = 1
OTHER_COLOR = 8
OTHER = "other"
LENS_LABEL = {
    "want": "What users want",
    "short": "Where AI falls short",
    "feel": "How users feel",
    "did": "What the AI did",
}
KIND_OF_LENS = {
    "want": "topic",
    "short": "topic",
    "feel": "feeling",
    "did": "behaviour",
}
# The lens each cluster's links pair with (exact counts, ``_pair_counts``).
LINK_LENS = {"want": "short", "short": "want", "feel": "want", "did": "want"}
# Groupings a lens also links to, after its paired one: a want topic's panel
# lists What the AI did.
EXTRA_LINK_LENS = {"want": ("did",)}
DID_CAPTION = "Showing what the AI did · Group by still applies to the other views"
# The region of a What the AI did group whose units often fail with no error
# logged (map_lobes.regions_for).
QUIET = "failed_quietly"
# Per project: whether its last map of What the AI did had such a group
# (``_quiet_expected``).
QUIET_SEEN = "topics-map-quiet:v1"
QUIET_SEEN_S = 7 * 24 * 3600
# The feelings a user's words can show (tracer.models.topics.Feeling); neutral
# is none.
FELT = ("satisfied", "confused", "frustrated")
# One build per project, grouping, layout and hour serves every read of it:
# the hub map, a topic page, the Explore tile, a group panel and filtered
# reads. An edit to the grouping's topics or a decided suggestion changes the
# key, so names, hides and merges show on the next read.
CACHE_SECONDS = 300
# A build the sweep's warm made (about every 5 minutes) is kept until after
# the next warm, so a read between them never builds it again.
WARM_TTL_S = 600
# A warm builds a grouping's map again only when sessions were read since its
# last build, or once that build is this old, so whatever else the map shows
# is never older than this. Until then it keeps the build it made.
WARM_REBUILD_S = 900
WARM_STAMP = "warm-build"
# A build is kept this long, and is fresh while its stamp lasts
# (CACHE_SECONDS, or WARM_TTL_S for a warm's). Once lapsed it is still
# served (its key holds the hour, the topics and the open suggestions, so it
# is out of date only by the sessions read or removed since) while one
# rebuild runs in the background, and says so (``meta.refreshing``) so its
# reader asks again. The rebuild's slot is held for REBUILD_SLOT_S at most, and
# lapses in seconds should its process be killed (``analytics._held``).
KEPT_S = 3600
FRESH_STAMP = "fresh"
# The stamp is written just before its build, some 10 MB: for this long a
# stamp of another build than the one kept is of one still being stored. Past
# it that build never came (two finished at once and the other was stored
# last, or its process died), and the one kept has lapsed.
STORING_S = 10
# The stored build's shape: a server that reads another shape must not find
# this one under its key, nor this server that one.
BUILDS_PREFIX = "topics-map:v3"
# This week's units by topic and subtopic, kept with a build for a topic
# page's subtopics (``_focus``) and taken off every answer (``map_model``).
SUBTOPIC_COUNTS = "_subtopic_counts"
# This week's units by own topic and subtopic and paired topic
# (``_pair_counts``), kept with a build for a topic page's counted parts
# (``_focus``) and taken off every answer.
PAIR_COUNTS = "_pair_counts"
# Which build this is, as its fresh stamp names it, the exact end of its
# window (its key holds the hour alone), and when it was begun.
BUILD_ID = "_build"
BUILT_TO = "_built_to"
BUILT_AT = "_built_at"
PRIVATE_KEYS = frozenset({SUBTOPIC_COUNTS, PAIR_COUNTS, BUILD_ID, BUILT_TO, BUILT_AT})
REBUILD_STAMP = "rebuild"
REBUILD_SLOT_S = 300
# Background rebuilds at once in one process (``_start_rebuild``); a lapsed
# read past them is served the kept build and asks again on its next read.
REBUILD_THREADS = 2
# Per project and grouping: the keys of the builds kept for KEPT_S, by hour,
# so storing the build that replaces one drops it (``_supersede``). Two hours
# are kept: the hub's (its window ends on the next whole hour) and the one
# after it, which the warm builds ahead as the hour ends
# (``org_overview.hour_windows``) while the hub still reads this one.
NEWEST_BUILDS = "topics-map-newest"
KEPT_HOURS = 2
# A build of an hour further ahead than this is never one of the newest.
AHEAD_MAX = timedelta(hours=2)
# The built-in groupings the hub can map, then the map's own.
MAPPED_LENSES = ("want", "short", "feel")
MAP_ONLY_LENS = "did"
FULL_POINTS = 6000
# A topic page draws its topic and its nearest groups.
FOCUS_NEIGHBOURS = 3
KICK_SECONDS = 3600
SUMMARY_CHARS = 160
# A longer summary may run on to here to end with a sentence, one of at least
# SENTENCE_MIN. A full stop within a number or a name ends none.
SENTENCES_CHARS = 240
SENTENCE_MIN = 40
SENTENCE_END = re.compile(r"[.!?][\"'”’)]*(?=\s)|[。！？]")
EDGE_RMS = 1.6
RADIUS_RMS = 1.25
RADIUS_MIN, RADIUS_MAX = 0.6, 4.0
PART_RADIUS_MIN = 0.3
ATTR_PRESENCE = 0.5
ATTR_VALUES = (2, 50)
ATTR_KEYS_MAX = 8
STORY_MIN_DOTS = 30
STORY_MIN_GAP = 0.08
STORY_KEYS_MAX = 3
NEIGHBOURS = 3
LINKS_TOP = 3
PARTS_TOP = 3
NO_TOOL_SHARE = 0.6
WANT_MIN_SHARE = 0.01
# Fewer units than this are too few to call a request's rate bad (as the
# Topics list judges one, ``analytics.MIN_N``).
WANT_MIN_UNITS = 30
ASSIGN_MIN_SIM = {"hash-v1": 0.30, "*": 0.55}
POINT_FIELDS = (
    "unit_id",
    "fact_id",
    "topic_id",
    "sub_topic_id",
    "started_at",
    "fact__started_at",
    "fact__outcome",
    "fact__feeling",
    "fact__summary",
    "fact__attrs",
    "fact__no_tool",
    "fact__read_at",
)
OTHER_NAME = "other"
DID_FIELDS = (
    "fact__signals",
    "fact__silent_failure",
    "fact__failure_present",
)
SIGNALS = ("reasked", "corrected", "left_mid", "asked_human")


# ─── Small helpers ───────────────────────────────────────────────────────────
def unit_words(project, unit: str) -> dict:
    if unit == "traces":
        if getattr(project, "source", "") == "simulator":
            return {"one": "call", "many": "calls"}
        return {"one": "run", "many": "runs"}
    return {"one": "session", "many": "sessions"}


def sessions_per_point(total: int) -> int:
    """The smallest step that draws a week of ``total`` units in at most
    ``MAX_DOTS_WEEK`` dots."""
    for step in SPP_STEPS:
        if total / step <= MAX_DOTS_WEEK:
            return step
    return SPP_STEPS[-1]


def quota(size: int, spp: int, floor: int) -> int:
    if size <= 0:
        return 0
    return min(size, max(floor, round(size / spp)))


def plan_dots(
    this: dict[str, int], last: dict[str, int], max_points: int
) -> tuple[int, dict[str, int], dict[str, int]]:
    """(spp, dots this week per cluster, dots last week per cluster). The
    step rises until both weeks fit in ``max_points``."""
    spp = sessions_per_point(sum(this.values()))
    index = SPP_STEPS.index(spp)
    while True:
        q_this = {key: quota(size, spp, MIN_DOTS) for key, size in this.items()}
        q_last = {key: quota(size, spp, MIN_DOTS_LAST) for key, size in last.items()}
        drawn = sum(q_this.values()) + sum(q_last.values())
        if drawn <= max_points or index >= len(SPP_STEPS) - 1:
            return spp, q_this, q_last
        index += 1
        spp = SPP_STEPS[index]


def short_summary(text: str | None, chars: int = SUMMARY_CHARS) -> str:
    """A summary in ``chars`` (a dot's sentence by default), a long one ended
    at a word with "…". Text with no space near the end (Chinese, a link) is
    ended where the room is."""
    text = (text or "").strip()
    if len(text) <= chars:
        return text
    room = text[:chars]
    at_word = room.rsplit(None, 1)[0].rstrip(" ,·:;-")
    return f"{at_word if 2 * len(at_word) > chars else room}…"


def dot_summary(text: str | None) -> str:
    """What a dot's card says of its unit: the whole summary when it is short,
    else its sentences that end within ``SENTENCES_CHARS``, so that it does not
    stop in the middle of one; cut at a word (``short_summary``) where no
    sentence ends in time."""
    text = (text or "").strip()
    if len(text) <= SUMMARY_CHARS:
        return text
    ends = [
        found.end()
        for found in SENTENCE_END.finditer(text[: SENTENCES_CHARS + 1])
        if found.end() <= SENTENCES_CHARS
    ]
    if ends and ends[-1] >= SENTENCE_MIN:
        return text[: ends[-1]]
    return short_summary(text)


def _day(at: datetime) -> str:
    return f"{at:%b} {at.day}"


def day_names(day0: datetime) -> list[str]:
    """The map's 14 days (ISO dates). Each is the 24 hours from ``day0 + i``
    and is named by the calendar day (UTC) that holds most of it, the day
    its sessions started on: a day that runs from 20:00 is the next date's,
    one that runs from 10:00 its own. Half and half keeps the first."""
    middle = timedelta(hours=12) - timedelta(microseconds=1)
    return [(day0 + timedelta(days=i) + middle).date().isoformat() for i in range(DAYS)]


def _day_index(at, day0: datetime) -> int | None:
    if at is None:
        return None
    if isinstance(at, str):
        try:
            at = datetime.fromisoformat(at.replace("Z", "+00:00"))
        except ValueError:
            return None
    if timezone.is_naive(at):
        at = at.replace(tzinfo=UTC)
    return max(0, min(DAYS - 1, int((at - day0).total_seconds() // 86400)))


def _pct(value: float) -> int:
    return int(round(value * 100))


def _fmt(n) -> str:
    return f"{int(n):,}"


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _centre(points: list[dict]) -> list[float]:
    return [round(_mean([p[axis] for p in points]), 3) for axis in ("x", "y", "z")]


def _rms_xy(points: list[dict], centre: list[float]) -> float:
    if not points:
        return 0.0
    total = sum((p["x"] - centre[0]) ** 2 + (p["y"] - centre[1]) ** 2 for p in points)
    return math.sqrt(total / len(points))


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _resolver(topics: Mapping[str, object]):
    """A function from a topic id to the top-level live topic it counts
    under: merges are followed to their target, subtopics to their parent."""

    def resolve(topic_id: str | None) -> str | None:
        seen = set()
        current = topic_id
        while current and current not in seen:
            seen.add(current)
            topic = topics.get(current)
            if topic is None:
                return current
            target = getattr(topic, "merged_into_id", None) or getattr(
                topic, "parent_id", None
            )
            if not target:
                return current
            current = str(target)
        return current

    return resolve


def _catch_all(topic) -> bool:
    """The catch-all topic: top level and named "Other" (any case)."""
    name = str(getattr(topic, "name", "") or "").strip().casefold()
    return getattr(topic, "parent_id", None) is None and name == OTHER_NAME


def _folding(resolve, catch_all: set[str]):
    """``resolve``, with the catch-all topics (and what counts under them)
    read as Other."""

    def folded(topic_id: str | None) -> str | None:
        target = resolve(topic_id)
        return OTHER if target in catch_all else target

    return folded


def _recent(position: dict, read_at, layout) -> bool:
    """Drawn hollow: placed next to its neighbours and read after the layout
    ran, so the nightly run's own placements never are."""
    if not position.get("placed"):
        return False
    computed = getattr(layout, "computed_at", None)
    if read_at is None or computed is None:
        return True
    if isinstance(read_at, str):
        try:
            read_at = datetime.fromisoformat(read_at.replace("Z", "+00:00"))
        except ValueError:
            return True
    if timezone.is_naive(read_at):
        read_at = read_at.replace(tzinfo=UTC)
    if timezone.is_naive(computed):
        computed = computed.replace(tzinfo=UTC)
    return bool(read_at >= computed)


def _min_sim(embed_model: str) -> float:
    try:
        from ee.agenthub.topics.embed import ASSIGN_MIN_SIM as table
    except ImportError:
        table = ASSIGN_MIN_SIM
    return float(table.get(embed_model, table.get("*", ASSIGN_MIN_SIM["*"])))


def _unit_vector(values) -> list[float] | None:
    if not isinstance(values, list) or not values:
        return None
    try:
        floats = [float(v) for v in values]
    except (TypeError, ValueError):
        return None
    norm = math.sqrt(sum(v * v for v in floats))
    if norm <= 0:
        return None
    return [v / norm for v in floats]


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return -1.0
    return sum(x * y for x, y in zip(a, b, strict=True))


# ─── Layout and points ───────────────────────────────────────────────────────
def latest_layout(project, lens: str):
    from tracer.models.topics import TopicMapLayout

    return (
        TopicMapLayout.no_workspace_objects.filter(project=project, lens=lens)
        .order_by("-computed_at")
        .first()
    )


def points(project, lens: str, *, layout, window=None) -> list[dict]:
    """The layout's live points: ``{id, fact_id, unit_id, x, y, z, placed,
    topic_id}``, optionally only for units that started inside ``window``."""
    from tracer.models.topics import TopicAssignment, TopicMapPoint

    rows = TopicMapPoint.no_workspace_objects.filter(
        project=project, lens=lens, layout_version=layout.layout_version
    )
    if window is not None:
        rows = rows.filter(
            fact__started_at__gte=window[0], fact__started_at__lt=window[1]
        )
    topic_of = TopicAssignment.no_workspace_objects.filter(
        project=project, lens=lens, fact_id=OuterRef("fact_id")
    ).values("topic_id")[:1]
    point_rows = rows.annotate(topic=Subquery(topic_of)).values(
        "fact_id", "unit_id", "x", "y", "z", "placed", "topic"
    )
    # The catch-all topic's units fit no topic: they read as unsorted (no
    # topic), so a suggestion's island is found among them too.
    catch_all = _catch_all_ids(project, lens)
    return [
        {
            "id": str(row["unit_id"]),
            "fact_id": str(row["fact_id"]),
            "unit_id": str(row["unit_id"]),
            "x": float(row["x"]),
            "y": float(row["y"]),
            "z": float(row["z"]),
            "placed": bool(row["placed"]),
            "topic_id": (
                str(row["topic"])
                if row["topic"] and str(row["topic"]) not in catch_all
                else None
            ),
        }
        for row in point_rows
    ]


def _catch_all_ids(project, lens: str) -> set[str]:
    """The lens's catch-all topics (top level, named "Other"): one read."""
    from tracer.models.topics import Topic

    rows = Topic.no_workspace_objects.filter(
        project=project, lens=lens, parent__isnull=True, name__iexact=OTHER_NAME
    ).values_list("id", "name")
    return {str(pk) for pk, name in rows if name.strip().casefold() == OTHER_NAME}


def _positions(project, lens: str, layout_version: str, fact_ids: list) -> dict:
    from tracer.models.topics import TopicMapPoint

    if not fact_ids:
        return {}
    rows = (
        TopicMapPoint.no_workspace_objects.filter(
            project=project, lens=lens, layout_version=layout_version
        )
        .filter(_AnyFact(F("fact_id"), fact_ids))
        .values("fact_id", "x", "y", "z", "placed")
    )
    return {str(row["fact_id"]): row for row in rows}


# ─── The model ───────────────────────────────────────────────────────────────
def _cache_key(project, lens, layout_version, end) -> str:
    """The one build of a grouping for the hour ``end`` falls in. The read's
    start, focus topic, filters, point budget and Compare never change what
    is built: they are applied to the build (``_focus``, ``_matched``,
    ``_thin``)."""
    return ":".join(
        [
            BUILDS_PREFIX,
            str(project.id),
            lens,
            str(layout_version),
            end.strftime("%Y-%m-%dT%H"),
        ]
    )


def _build_key(project, lens, layout, end) -> str:
    """Where that build is kept as the grouping is now. A suggestion added,
    merged or ignored is no longer an island, and a renamed, hidden or merged
    topic reads as it is now: a read after an edit or a decision is never
    served the map from before it."""
    edits = _edits(project, lens)
    return f"{_cache_key(project, lens, layout.layout_version, end)}:{edits}"


def _edits(project, lens, *, held: bool = True) -> str:
    """The part of ``_build_key`` that says how the grouping is now: while a
    nightly run is under way, without what that adds (``night``), unless
    ``held`` is off."""
    suggestions = _open_suggestions(project, lens, held=held)
    return f"{suggestions}:{_topics_changed(project, lens)}"


def _topics_changed(project, lens: str) -> str:
    """A short fingerprint of the grouping's topics and of the edits made to
    it (how many, and the latest), two indexed aggregates, so a cached map
    never outlives a rename, hide, merge, move, undo or decided suggestion.
    Edits are only ever added, an undo too. The topics of a night under way
    are out of sight (``night``)."""
    from django.db.models import Max

    from tracer.models.topics import Topic, TopicEdit

    parts = []
    for model, field in ((Topic, "updated_at"), (TopicEdit, "at")):
        rows = model.no_workspace_objects.filter(project=project, lens=lens)
        if model is Topic:
            rows = night.in_sight(rows)
        found = rows.aggregate(n=Count("id"), at=Max(field))
        at = found.get("at")
        parts.append(f"{found.get('n') or 0}-{at.isoformat() if at else '-'}")
    return ":".join(parts)


def _outcome_labels(project, unit: str) -> dict[str, str]:
    """The outcome buckets in the project's words ("Returned" on runs), as
    the overview names them, for the map's colours and cards."""
    from tracer.services.topics.measures import outcome_words

    return outcome_words(project, unit)


def _meta(project, lens: str, unit: str, day0: datetime) -> dict:
    """The map's words and days, for the 14 days from ``day0``. A day's name
    is one date where its 24 hours can touch two, so ``starts_at`` says when
    the first begins: a range of days is worded by its own first and last
    date ("Dec 16 – Dec 23" for a week that ends today at noon)."""
    return {
        "lens": lens,
        "lens_label": LENS_LABEL.get(lens, lens),
        "unit": unit,
        "unit_label": unit_words(project, unit),
        "outcome_labels": _outcome_labels(project, unit),
        "sessions_per_point": 1,
        "min_dots": MIN_DOTS,
        "total": 0,
        "total_all": 0,
        # "all sessions +65%", where every unit together moved as well: said
        # beside a group's own change (``growth.all_words``).
        "all_change": None,
        "days": day_names(day0),
        "starts_at": day0.isoformat(),
        "window": {"this": [WEEK, DAYS - 1], "last": [0, WEEK - 1]},
        "releases": [],
        "highlights": [],
        "answer": None,
        "caption": DID_CAPTION if lens == "did" else None,
        "attr_keys": [],
        "story_key": None,
        # The story's attributes, first first, and the value each tells it
        # in ("prompt_version": "v2.4"): Colour by suggests them and marks
        # the value.
        "story_keys": [],
        "story_values": {},
        "filter_note": None,
        "matched": None,
        "state": "ok",
        "sorting_pct": None,
        "layout_queued": False,
        # Served from a build past its time while the next one is built:
        # asked again in a few seconds, it is there (``_hour_build``).
        "refreshing": False,
        # Why there is no map, when the read knows: "no_vectors" when no unit
        # in the 14 days carries an embedding for the lens.
        "reason": None,
    }


def _empty(meta: dict, layout=None) -> dict:
    return {
        "layout_version": getattr(layout, "layout_version", None),
        "refreshed_at": layout.computed_at.isoformat() if layout else None,
        "bounds": getattr(layout, "bounds", None) or None,
        "meta": meta,
        "points": [],
        "clusters": [],
    }


def _has_vectors(project, lens: str, unit: str, window) -> bool:
    """Whether any unit read in ``window`` carries an embedding for the
    lens: without one there is nothing to lay out."""
    from tracer.services.topics import store

    found: bool = (
        store.facts(project, unit=unit, window=window)
        .filter(embeddings__has_key=lens)
        .exists()
    )
    return found


def _queue_layout(project, lens: str) -> bool:
    """Asks for a first layout of a lens that has readings to draw, at most
    once an hour per project and lens. True while one is asked for."""
    key = f"topics-map-kick:{project.id}:{lens}"
    if not cache.add(key, 1, timeout=KICK_SECONDS):
        return True
    start_layout: Callable[..., str] | None
    try:
        from tfc.temporal.topics.starters import start_layout
    except ImportError:
        start_layout = None
    if start_layout is None:
        return False
    try:
        start_layout(str(project.id), str(project.organization_id), lens)
    except Exception:  # noqa: BLE001 - asking for a layout must never fail the read
        logger.exception("topics_map_layout_kick_failed", project_id=str(project.id))
        cache.delete(key)
        return False
    return True


def _sorting_pct(project) -> float | None:
    from tracer.services.topics import store

    try:
        sorting = (store.coverage(project) or {}).get("sorting")
    except Exception:  # noqa: BLE001 - a missing progress figure is shown as unknown
        logger.exception("topics_map_coverage_unavailable", project_id=str(project.id))
        return None
    if isinstance(sorting, dict) and sorting.get("pct") is not None:
        return float(sorting["pct"])
    return None


def _week_counts(
    project, lens, unit, window, this_start, resolve
) -> tuple[dict[str, dict], tuple[int, int], list[list], int]:
    """``(counts, all_units, subs, unfelt)``: exact per-cluster counts (this
    week, last week, this week's outcome buckets and units without a tool
    call), the units of ``unit`` this week and last week, held by the
    grouping or not, this week's units by ``[topic id, subtopic id, units]``
    (a topic page's subtopics, ``_focus``), and those of How users feel the
    counts leave out (``_felt``), 0 for any other grouping.

    One grouped read of the window's facts (as ``store.facts`` reads them),
    each joined to its assignment in the grouping when it has one (Where it
    falls short: one with a topic): the facts are read once for all of it,
    and the assignments from their covering index alone
    (``topic_asg_window_cover_idx``), with the units counted by fact. A
    unit counts when its fact is live and started in the window and so does
    its assignment; the dots are drawn from the same units
    (``store.with_fact_scope`` on the ranked read). It counts in this week
    when both started in it, as the paired counts take it (``_pair_counts``),
    so a group's size and its links are of the same units."""
    from django.db.models import FilteredRelation

    from tracer.services.topics import store

    held = Q(
        assignments__project_id=project.pk,
        assignments__lens=lens,
        assignments__deleted=False,
        assignments__started_at__gte=window[0],
        assignments__started_at__lt=window[1],
    )
    if lens == "short":
        held &= Q(assignments__topic__isnull=False)
    this = Q(held__started_at__gte=this_start, started_at__gte=this_start)
    last = Q(held__started_at__lt=this_start) | Q(started_at__lt=this_start)
    if lens == "feel":
        in_none = this & Q(held__topic_id__isnull=True) & ~Q(feeling__in=FELT)
        this &= _felt("held__topic_id", "feeling")
        last &= _felt("held__topic_id", "feeling")
    aggregates = {
        "this": Count("held__fact_id", filter=this),
        "last": Count("held__fact_id", filter=last),
        "no_tool": Count("held__fact_id", filter=this & Q(no_tool=True)),
        "units": Count("id", filter=Q(started_at__gte=this_start, unit=unit)),
        "units_last": Count("id", filter=Q(started_at__lt=this_start, unit=unit)),
    }
    if lens == "feel":
        aggregates["unfelt"] = Count("held__fact_id", filter=in_none)
    for bucket, outcomes in FACT_OUTCOMES.items():
        aggregates[f"o_{bucket}"] = Count(
            "held__fact_id", filter=this & Q(outcome__in=outcomes)
        )
        aggregates[f"l_{bucket}"] = Count(
            "held__fact_id", filter=last & Q(outcome__in=outcomes)
        )
    rows = (
        store.facts(project, window=window)
        .annotate(held=FilteredRelation("assignments", condition=held))
        .order_by()
        .values("held__topic_id", "held__sub_topic_id")
        .annotate(**aggregates)
    )
    counts: dict[str, dict] = {}
    total_all = total_last = unfelt = 0
    subs: list[list] = []
    for row in rows:
        total_all += row["units"]
        total_last += row["units_last"]
        unfelt += row.get("unfelt", 0)
        if not row["this"] and not row["last"]:
            # The facts the grouping doesn't hold count in the totals only.
            continue
        held_topic = row["held__topic_id"]
        topic_id = str(held_topic) if held_topic else None
        if topic_id and row["held__sub_topic_id"] and row["this"]:
            subs.append([topic_id, str(row["held__sub_topic_id"]), row["this"]])
        key = resolve(topic_id) if topic_id else OTHER
        entry = counts.setdefault(key, _no_counts())
        entry["this"] += row["this"]
        entry["last"] += row["last"]
        entry["no_tool"] += row["no_tool"]
        for bucket in BUCKETS:
            entry["mix"][bucket] += row[f"o_{bucket}"]
            entry["mix_last"][bucket] += row[f"l_{bucket}"]
    return counts, (total_all, total_last), subs, unfelt


def _felt(topic: str, feeling: str) -> Q:
    """Of How users feel, the units the map draws, by their fields' names: in
    a topic, or in none though the user's words showed a feeling. A user who
    showed none is in no topic because there is nothing to sort, so Other
    does not count them."""
    return Q(**{f"{topic}__isnull": False}) | Q(**{f"{feeling}__in": FELT})


def _short_counts(project, window) -> list[tuple]:
    """The units of ``window`` that fell short, by what the AI did and what
    was asked for (``LINK_LENS``): ``(did topic id, asked topic id, units, of
    them with no error logged)``, for ``_quiet_failures``. A topic id is None
    where the unit is in none."""
    from django.db.models import FilteredRelation

    from tracer.services.topics import store

    def sorted_in(lens: str) -> FilteredRelation:
        return FilteredRelation(
            "assignments",
            condition=Q(
                assignments__project_id=project.pk,
                assignments__lens=lens,
                assignments__deleted=False,
                assignments__started_at__gte=window[0],
                assignments__started_at__lt=window[1],
            ),
        )

    fell_short = Q(silent_failure=True) | Q(failure_present=True)
    rows = (
        store.facts(project, window=window)
        .filter(fell_short)
        .annotate(did=sorted_in("did"), asked=sorted_in(LINK_LENS["did"]))
        # Those in none of the groups too (Other).
        .filter(did__id__isnull=False)
        .order_by()
        .values_list("did__topic_id", "asked__topic_id")
        .annotate(short=Count("id"), silent=Count("id", filter=Q(silent_failure=True)))
    )
    return list(rows)


def _named_quiet(project) -> list[str]:
    """The behaviours that were given the region ``QUIET`` when they were
    named."""
    from tracer.models.topics import Topic

    return [
        str(pk)
        for pk in Topic.no_workspace_objects.filter(
            project=project, lens="did", origin_ref__region=QUIET
        ).values_list("pk", flat=True)
    ]


def _quiet_expected(project) -> bool:
    """Whether the map being built is likely to have a group that failed
    quietly: the last one had, or a behaviour was named so. Which groups did
    is known only from their dots, so this only says whether their failures
    are worth counting (``_short_counts``) beside the map's other counts."""
    try:
        seen = cache.get(f"{QUIET_SEEN}:{project.id}")
    except Exception:  # noqa: BLE001 - counted after the dots then
        logger.warning("topics_map_quiet_unreadable", exc_info=True)
        seen = None
    return bool(_named_quiet(project)) if seen is None else bool(seen)


def _note_quiet(project, had: bool) -> None:
    try:
        cache.set(f"{QUIET_SEEN}:{project.id}", had, QUIET_SEEN_S)
    except Exception:  # noqa: BLE001 - the next build looks at the names
        logger.warning("topics_map_quiet_unwritable", exc_info=True)


def _quiet_failures(project, clusters, short_counts, resolve) -> dict | None:
    """``{"n", "name", "share", "groups"}``: the week's units that failed with
    no error logged (a fact's ``silent_failure``, in the rows ``short_counts``
    gives: ``_short_counts``), in every group and in Other, the request most
    of them came with (``LINK_LENS``) with its share of them, and how many
    each group has; no name where most came with none of the topics. None
    without a group whose region says so, and nothing is counted then. A group
    gets that region from a part of its units, so its size counts the ones
    that went well too. One given it when it was named ("Said done while it
    said pending") is of that failure: every unit in it that fell short
    counts."""
    from tracer.models.topics import Topic

    groups = {
        c["id"] for c in clusters if c.get("region") == QUIET and c["kind"] != "other"
    }
    _note_quiet(project, bool(groups))
    if not groups:
        return None
    named_so = {resolve(pk) for pk in _named_quiet(project)}
    asked: Counter = Counter()
    of_group: Counter = Counter()
    for did_topic, asked_topic, short, silent in short_counts():
        group = resolve(str(did_topic)) if did_topic else OTHER
        n = short if group in named_so else silent
        if n:
            of_group[group] += n
            asked[str(asked_topic) if asked_topic else OTHER] += n
    found: dict[str, Any] = {
        "n": sum(asked.values()),
        "name": None,
        "share": 0.0,
        "groups": dict(of_group),
    }
    if not found["n"]:
        return found
    top, most = min(asked.items(), key=lambda pair: (-pair[1], pair[0]))
    name = (
        None
        if top == OTHER
        else Topic.no_workspace_objects.filter(pk=top)
        .values_list("name", flat=True)
        .first()
    )
    return {**found, "name": name, "share": round(most / found["n"], 4)}


def _no_counts() -> dict:
    return {
        "this": 0,
        "last": 0,
        "no_tool": 0,
        "mix": dict.fromkeys(BUCKETS, 0),
        "mix_last": dict.fromkeys(BUCKETS, 0),
    }


def largest_remainder(total: int, weights: Mapping[str, float]) -> dict[str, int]:
    """``total`` split over the keys in proportion to ``weights``, each
    share rounded so they add up to ``total`` exactly (largest remainder;
    ties go to the larger weight, then the key)."""
    whole = sum(max(0.0, float(w)) for w in weights.values())
    if total <= 0 or whole <= 0:
        return dict.fromkeys(weights, 0)
    exact = {k: total * max(0.0, float(w)) / whole for k, w in weights.items()}
    out = {k: int(math.floor(v)) for k, v in exact.items()}
    left = total - sum(out.values())
    order = sorted(exact, key=lambda k: (-(exact[k] - out[k]), -exact[k], str(k)))
    for k in order[:left]:
        out[k] += 1
    return out


def _sample(
    base,
    project,
    lens,
    layout_version,
    members,
    week,
    limit,
    fields,
    vector_lens=None,
    other_ids=(),
    mix=None,
):
    """Up to ``limit`` assignments of the cluster (``members`` topic ids, or
    None for Other: no topic, or one of ``other_ids``) in ``week`` that have a
    map position, in md5 order. The build draws every cluster at once
    (``_sample_all``); this one-cluster read is what it is held to.

    With ``mix`` (the cluster's exact outcome counts in ``week``) the dots
    are drawn per outcome, as many of each as its share of ``limit``, so the
    dots' outcomes times the units each stands for give the group's own
    shares (SPEC-v9-map §11.3); an outcome with too few mapped units leaves
    its dots to the others."""
    from tracer.models.topics import TopicMapPoint

    if limit <= 0:
        return []
    rows = base.filter(started_at__gte=week[0], started_at__lt=week[1])
    if members is None:
        other = Q(topic_id__isnull=True)
        if other_ids:
            other |= Q(topic_id__in=list(other_ids))
        rows = rows.filter(other)
    else:
        rows = rows.filter(topic_id__in=list(members))
    has_point = TopicMapPoint.no_workspace_objects.filter(
        project=project,
        lens=lens,
        layout_version=layout_version,
        fact_id=OuterRef("fact_id"),
    )
    rows = rows.filter(Exists(has_point)).annotate(order_hash=MD5("unit_id"))
    names = list(fields)
    if vector_lens:
        rows = rows.annotate(vector=KeyTransform(vector_lens, "fact__embeddings"))
        names.append("vector")
    quotas = largest_remainder(limit, mix) if mix and sum(mix.values()) else None
    if not quotas:
        return list(rows.order_by("order_hash", "unit_id").values(*names)[:limit])
    names.append("order_hash")
    # Each outcome's first units in md5 order, in one read: a rank within
    # the outcome, kept while it is under that outcome's quota.
    stratum = Case(
        *(
            When(fact__outcome__in=outcomes, then=Value(bucket))
            for bucket, outcomes in FACT_OUTCOMES.items()
        ),
        default=Value("unclear"),
        output_field=CharField(),
    )
    allowed = Case(
        *(When(stratum=bucket, then=Value(n)) for bucket, n in quotas.items() if n > 0),
        default=Value(0),
        output_field=IntegerField(),
    )
    ranked = rows.annotate(stratum=stratum).annotate(
        rank=Window(
            RowNumber(),
            partition_by=[F("stratum")],
            order_by=[F("order_hash").asc(), F("unit_id").asc()],
        ),
        allowed=allowed,
    )
    picked = list(
        ranked.filter(rank__lte=F("allowed"))
        .order_by("order_hash", "unit_id")
        .values(*names)
    )
    short = limit - len(picked)
    if short > 0:
        # Too few mapped units of some outcome: the rest of the cluster's
        # dots, in md5 order, fill its place.
        have = {row["unit_id"] for row in picked}
        more = rows.exclude(unit_id__in=list(have)) if have else rows
        picked.extend(more.order_by("order_hash", "unit_id").values(*names)[:short])
        picked.sort(key=lambda row: (row["order_hash"], row["unit_id"]))
    return picked


def _outcome_stratum():
    """A unit's outcome bucket as ``_sample`` draws dots per outcome."""
    return Case(
        *(
            When(fact__outcome__in=outcomes, then=Value(bucket))
            for bucket, outcomes in FACT_OUTCOMES.items()
        ),
        default=Value("unclear"),
        output_field=CharField(),
    )


def _sample_all(
    base,
    project,
    lens,
    layout_version,
    plan,
    members,
    this_start,
    fields,
    other_ids=(),
) -> dict[tuple[str, str], list[dict]]:
    """``{(cluster id, week): rows}``: for each ``(cluster id, week, limit,
    mix)`` of ``plan`` the rows ``_sample`` gives that cluster (``members``
    of a topic, or Other) in that week ("this" from ``this_start``, else
    "last"), in two reads instead of one per cluster and week.

    The first read ranks each cluster's mapped units per week and outcome
    in md5 order and keeps those ranked within the cluster's limit: they
    hold every unit ``_sample`` can pick, its outcome quotas and the fill
    after them alike (a unit among the first ``limit`` of its cluster is
    among the first ``limit`` of its outcome). The picks are made here as
    ``_sample`` makes them, and the second read fetches their fields."""
    from tracer.models.topics import TopicMapPoint

    wanted = [(key, week, limit, mix) for key, week, limit, mix in plan if limit > 0]
    if not wanted:
        return {}
    keys = {key for key, *_ in wanted}
    whens = []
    parts = []
    if OTHER in keys:
        other = Q(topic_id__isnull=True)
        if other_ids:
            other |= Q(topic_id__in=list(other_ids))
        whens.append(When(other, then=Value(OTHER)))
        parts.append(other)
    for key in sorted(keys - {OTHER}):
        ids = list(members.get(key) or [])
        if ids:
            whens.append(When(topic_id__in=ids, then=Value(key)))
            parts.append(Q(topic_id__in=ids))
    if not whens:
        return {}
    scope = parts[0]
    for part in parts[1:]:
        scope |= part
    has_point = TopicMapPoint.no_workspace_objects.filter(
        project=project,
        lens=lens,
        layout_version=layout_version,
        fact_id=OuterRef("fact_id"),
    )
    rows = (
        base.filter(scope)
        .filter(Exists(has_point))
        .annotate(
            order_hash=MD5("unit_id"),
            cluster=Case(*whens, default=Value(None), output_field=CharField()),
            # This week's units as ``_week_counts`` counts them.
            week=Case(
                When(
                    started_at__gte=this_start,
                    fact__started_at__gte=this_start,
                    then=Value("this"),
                ),
                default=Value("last"),
                output_field=CharField(),
            ),
            stratum=_outcome_stratum(),
        )
    )
    limit_of = Case(
        *(
            When(Q(cluster=key, week=week), then=Value(limit))
            for key, week, limit, _ in wanted
        ),
        default=Value(0),
        output_field=IntegerField(),
    )
    ranked = rows.annotate(
        rank=Window(
            RowNumber(),
            partition_by=[F("cluster"), F("week"), F("stratum")],
            order_by=[F("order_hash").asc(), F("unit_id").asc()],
        ),
        within=limit_of,
    )
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    kept = (
        ranked.filter(rank__lte=F("within"))
        .order_by("order_hash", "unit_id")
        .values(
            "fact_id", "unit_id", "order_hash", "cluster", "week", "stratum", "rank"
        )
    )
    for row in kept:
        grouped[(row["cluster"], row["week"])].append(row)

    picks: dict[tuple[str, str], list[dict]] = {}
    for key, week, limit, mix in wanted:
        ranks = grouped.get((key, week), [])
        quotas = largest_remainder(limit, mix) if mix and sum(mix.values()) else None
        if not quotas:
            picks[(key, week)] = ranks[:limit]
            continue
        picked = [row for row in ranks if row["rank"] <= quotas.get(row["stratum"], 0)]
        short = limit - len(picked)
        if short > 0:
            # As _sample: the rest of the cluster's units in md5 order fill
            # an outcome short of mapped units.
            have = {row["unit_id"] for row in picked}
            picked.extend([row for row in ranks if row["unit_id"] not in have][:short])
            picked.sort(key=lambda row: (row["order_hash"], row["unit_id"]))
        picks[(key, week)] = picked

    fact_ids = [row["fact_id"] for picked in picks.values() for row in picked]
    if not fact_ids:
        return {pair: [] for pair in picks}
    names = list(fields)
    read = names if "fact_id" in names else ["fact_id", *names]
    found = {
        row["fact_id"]: row
        for row in base.filter(_AnyFact(F("fact_id"), fact_ids)).values(*read)
    }
    return {
        pair: [
            {name: found[row["fact_id"]][name] for name in names}
            for row in picked
            if row["fact_id"] in found
        ]
        for pair, picked in picks.items()
    }


class _AnyFact(Lookup):
    """``<column> = ANY(...)`` over fact ids, as one parameter (the ids
    newline-joined and split on the server), not one per id: a build's
    thousands of ids are not each bound and parsed into the statement."""

    lookup_name = "topics_map_any_fact"
    prepare_rhs = False

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        ids = "\n".join(str(fact_id) for fact_id in self.rhs)
        return f"{lhs} = ANY(string_to_array(%s, %s)::uuid[])", (*lhs_params, ids, "\n")


def _vectors(base, lens: str, fact_ids: list) -> dict:
    """{fact id: its vector for the lens} of the given assignments."""
    if not fact_ids:
        return {}
    rows = (
        base.filter(_AnyFact(F("fact_id"), fact_ids))
        .annotate(vector=KeyTransform(lens, "fact__embeddings"))
        .values("fact_id", "vector")
    )
    return {row["fact_id"]: row["vector"] for row in rows}


def _open_items(project, lens: str, *, held: bool = True):
    """The lens's open suggestions; while a nightly run is under way, those
    there were when it began (``night``), unless ``held`` is off."""
    from tracer.models.topics import TopicReviewItem

    rows = TopicReviewItem.no_workspace_objects.filter(
        project=project, lens=lens, state="open"
    )
    return night.from_before(project, rows) if held else rows


def _open_suggestions(project, lens: str, *, held: bool = True) -> str:
    """A short fingerprint of the lens's open suggestions (one indexed
    read), so the cached map changes when one is decided."""
    if lens != "want":
        return "-"
    ids = _open_items(project, lens, held=held).values_list("id", flat=True)
    joined = "\n".join(sorted(str(pk) for pk in ids))
    return hashlib.sha256(joined.encode()).hexdigest()[:12]


def _emerging_items(project, lens, config) -> list[dict]:
    """Open suggestions of the lens whose centroid was built with the
    embedding model the lens uses now."""
    embed_model = getattr(config, "embed_model", "") or ""
    if lens != "want" or not embed_model:
        return []
    items = []
    rows = _open_items(project, lens).order_by("-sessions", "created_at")
    for item in rows:
        if (getattr(item, "embed_model", "") or "") != embed_model:
            continue
        vector = _unit_vector(getattr(item, "centroid", None))
        if vector is None:
            continue
        sessions = int(item.sessions or 0)
        items.append(
            {
                "item": item,
                "id": f"sug:{item.id}",
                "vector": vector,
                "open": True,
                # Its units this week, all of them still in Other.
                "size": sessions,
                "carve": sessions,
            }
        )
    return items


def _sorting(topic) -> bool:
    progress = getattr(topic, "sort_progress", None) or {}
    return bool(progress.get("started_at")) and not progress.get("finished_at")


def _removed(topic) -> bool:
    ref = getattr(topic, "origin_ref", None)
    return isinstance(ref, dict) and bool(ref.get("removed"))


def _added(topic) -> bool:
    """A topic a person just added (by hand, from a suggestion or a split)
    that is still having the last 30 days sorted into it."""
    origin = str(getattr(topic, "origin", "") or "")
    status = str(getattr(topic, "status", "") or "")
    return _sorting(topic) and (status == "candidate" or origin in ("review", "user"))


def _regrouping(tops, open_statuses) -> float | None:
    """How far a grouping sorted again as a whole has got (0–1), or None
    when it isn't: most of its open topics are sorting and none was just
    added. A topic or two sorting in leaves the rest of the map drawn."""
    live = [
        t
        for t in tops
        if str(t.status) in open_statuses and not _catch_all(t) and not _added(t)
    ]
    sorting = [t for t in live if _sorting(t)]
    if not live or 2 * len(sorting) <= len(live):
        return None
    done = total = 0
    for topic in sorting:
        progress = getattr(topic, "sort_progress", None) or {}
        if isinstance(progress.get("total"), int | float) and progress["total"] > 0:
            total += progress["total"]
            done += min(progress.get("done") or 0, progress["total"])
    return round(done / total, 4) if total else 0.0


def _added_items(project, lens, config, tops, counts) -> list[dict]:
    """Suggestions just added as topics, while the last 30 days are still
    sorted into them: each draws where its island was (carved out of Other
    by the suggestion's centre), at the suggestion's size, as an "added"
    group, instead of an empty topic and its units in Other."""
    from tracer.models.topics import TopicReviewItem

    embed_model = getattr(config, "embed_model", "") or ""
    if lens != "want" or not embed_model:
        return []
    review_of = {}
    for topic in tops:
        ref = topic.origin_ref if isinstance(topic.origin_ref, dict) else {}
        if _added(topic) and ref.get("review_id"):
            review_of[str(ref["review_id"])] = topic
    if not review_of:
        return []
    items = []
    rows = TopicReviewItem.no_workspace_objects.filter(
        project=project, lens=lens, id__in=list(review_of)
    )
    for item in sorted(rows, key=lambda i: (-(i.sessions or 0), str(i.id))):
        topic = review_of[str(item.id)]
        if (getattr(item, "embed_model", "") or "") != embed_model:
            continue
        vector = _unit_vector(getattr(item, "centroid", None))
        if vector is None:
            continue
        own = counts.get(str(topic.id), {}).get("this", 0)
        sessions = int(item.sessions or 0)
        items.append(
            {
                "item": item,
                "id": str(topic.id),
                "vector": vector,
                "open": False,
                "size": max(own, sessions),
                # Units already sorted in have left Other.
                "carve": max(0, sessions - own),
            }
        )
    return items


def _carve_other(rows: list[dict], islands: list[dict], quotas: dict, min_sim: float):
    """Splits Other's candidate rows between the islands (nearest centroid
    within ``min_sim``) and Other, each up to its quota."""
    taken: dict[str, list[dict]] = {OTHER: []}
    for island in islands:
        taken[island["id"]] = []
    for row in rows:
        vector = _unit_vector(row.get("vector"))
        home = OTHER
        if vector is not None:
            best, best_sim = None, min_sim
            for island in islands:
                sim = _cosine(vector, island["vector"])
                if sim >= best_sim:
                    best, best_sim = island["id"], sim
            if best is not None:
                home = best
        if len(taken[home]) < quotas.get(home, 0):
            taken[home].append(row)
        if all(len(taken[key]) >= quotas.get(key, 0) for key in taken):
            break
    return taken


def _attr_keys(this_points: list[dict]) -> list[str]:
    n = len(this_points)
    if not n:
        return []
    presence: Counter = Counter()
    values: dict[str, set] = defaultdict(set)
    for point in this_points:
        for key, value in (point.get("attrs") or {}).items():
            if value is None or isinstance(value, dict | list):
                continue
            presence[key] += 1
            if len(values[key]) <= ATTR_VALUES[1]:
                values[key].add(str(value))
    low, high = ATTR_VALUES
    # Keys whose stored values are never read back (skill file-read evidence
    # and its containers) are never picked.
    keys = [
        key
        for key, count in presence.items()
        if count >= ATTR_PRESENCE * n
        and low <= len(values[key]) <= high
        and key != "user_id"
        and not key.endswith("_id")
        and not reserved_value_key(key)
    ]
    keys.sort(key=lambda key: (-presence[key], key))
    return keys[:ATTR_KEYS_MAX]


def _story_key(this_points: list[dict], keys: list[str]) -> str | None:
    """The attribute with the widest gap in bad outcomes between one of its
    values (at least 30 dots) and the rest."""
    ranked = _gap_keys(this_points, keys)
    return ranked[0] if ranked else None


def _gap_keys(this_points: list[dict], keys: list[str]) -> list[str]:
    """The attributes with a value clearly worse than the rest (bad outcomes
    at least STORY_MIN_GAP above the other values', on at least 30 dots),
    widest gap first: Colour by's suggestions after the failing parts'."""
    gaps: dict[str, float] = {}
    for key in keys:
        gap = _widest_gap(this_points, key)
        if gap > STORY_MIN_GAP:
            gaps[key] = gap
    return sorted(gaps, key=lambda key: (-gaps[key], key))


def _widest_gap(this_points: list[dict], key: str) -> float:
    """How much more often one value of ``key`` (at least 30 dots) ends
    badly than the rest of the dots do; 0 when none does."""
    groups: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for point in this_points:
        value = (point.get("attrs") or {}).get(key)
        if value is None:
            continue
        group = groups[str(value)]
        group[1] += 1
        group[0] += point["outcome"] in BAD
    bad_total = sum(group[0] for group in groups.values())
    n_total = sum(group[1] for group in groups.values())
    best_gap = 0.0
    for bad, n in groups.values():
        rest = n_total - n
        if n < STORY_MIN_DOTS or rest <= 0:
            continue
        best_gap = max(best_gap, bad / n - (bad_total - bad) / rest)
    return best_gap


def _neighbours(clusters: list[dict]) -> None:
    # Other's dots are diffuse: its centre says nothing about who is near.
    drawn = [
        c
        for c in clusters
        if c["dots"] > 0 and not c["flags"]["merged"] and c["kind"] != "other"
    ]
    for cluster in drawn:
        cx, cy = cluster["centroid"][0], cluster["centroid"][1]
        others = sorted(
            (
                (other["centroid"][0] - cx) ** 2 + (other["centroid"][1] - cy) ** 2,
                other["id"],
            )
            for other in drawn
            if other["id"] != cluster["id"]
        )
        cluster["neighbors"] = [cid for _, cid in others[:NEIGHBOURS]]


def _near_pairs(clusters: list[dict]) -> list[tuple[str, str]]:
    """Pairs of drawn groups whose halos sit close: centres closer than
    ``NEAR_RADII`` times their radii together."""
    drawn = [
        c
        for c in clusters
        if c.get("centroid")
        and c.get("dots")
        and c.get("kind") != "other"
        and not c["flags"].get("merged")
    ]
    pairs = []
    for i, a in enumerate(drawn):
        for b in drawn[i + 1 :]:
            gap = math.hypot(
                a["centroid"][0] - b["centroid"][0], a["centroid"][1] - b["centroid"][1]
            )
            reach = NEAR_RADII * ((a.get("radius") or 0) + (b.get("radius") or 0))
            if gap < reach:
                pairs.append((a["id"], b["id"]))
    return pairs


def color_indexes(clusters: list[dict]) -> None:
    """Greedy by size: each cluster takes a categorical colour that none of
    its near clusters (its neighbours, the clusters that list it as a
    neighbour, and those whose halos sit close) already has, nor one that
    looks like it (``LOOK_ALIKE``), the one used least so far, so every
    colour gets used and two groups side by side never read as one.
    Suggestions get 1, Other gets 8, a merged cluster its target's
    colour."""
    by_id = {c["id"]: c for c in clusters}
    near: dict[str, set] = defaultdict(set)
    for cluster in clusters:
        for other in cluster.get("neighbors") or []:
            near[cluster["id"]].add(other)
            near[other].add(cluster["id"])
    for a, b in _near_pairs(clusters):
        near[a].add(b)
        near[b].add(a)
    for cluster in clusters:
        if cluster["kind"] == "other":
            cluster["color_index"] = OTHER_COLOR
        elif cluster["kind"] in ("emerging", "added"):
            # Violet is kept for what is new: a suggestion, and a topic just
            # added that is still sorting in.
            cluster["color_index"] = EMERGING_COLOR
    order = sorted(
        (c for c in clusters if c["color_index"] is None and not c["flags"]["merged"]),
        key=lambda c: (-c["size"], c["id"]),
    )
    taken: Counter = Counter()
    for cluster in order:
        used = Counter(
            by_id[other]["color_index"]
            for other in near[cluster["id"]]
            if other in by_id and by_id[other]["color_index"] is not None
        )
        # A colour that looks like one used near counts as used too.
        alike = Counter(used)
        for index, n in used.items():
            for twin in LOOK_ALIKE.get(index, ()):
                alike[twin] += n
        free = [index for index in CAT_SEQ if index not in alike]
        pool = free or [index for index in CAT_SEQ if index not in used]
        cluster["color_index"] = min(
            pool or list(CAT_SEQ),
            key=lambda index: (alike[index], taken[index], CAT_SEQ.index(index)),
        )
        taken[cluster["color_index"]] += 1
    for cluster in clusters:
        if cluster["flags"]["merged"]:
            target = by_id.get(cluster.get("merged_into") or "")
            cluster["color_index"] = target["color_index"] if target else OTHER_COLOR


# A group's stand-out value (mapdata.js topAttrsOf, its "more" rows): at
# least 1.3× as common as in the rest of the grouping's week with z ≥ 3
# on dot counts, or near-exclusive (95% here, z ≥ 2); on 15% of the group
# or more, 8 points over the rest, and on 6 dots or more.
STANDOUT_LIFT = 1.3
STANDOUT_Z = 3.0
STANDOUT_EXCLUSIVE = 0.95
STANDOUT_EXCLUSIVE_Z = 2.0
STANDOUT_SHARE = 0.15
STANDOUT_GAP = 0.08
STANDOUT_DOTS = 6
STANDOUT_LIFT_CAP = 6.0


def _standouts(
    this_points: list[dict], keys: list[str], *, sessions: bool = True
) -> dict[str, dict]:
    """cluster_id → the attribute value that stands out most in the group
    against the whole week's dots, ``{key, v, v_label, share}``, for
    the groups that have one (mapdata.js topAttrsOf "more" rows, best score
    (min(lift, 6) - 1) × share first). ``v_label`` says the property with its
    value (``map_lobes.said_value``); a value it has no words for is passed
    over. ``sessions``: a dot is a session, whose turn number is its last
    turn's. One pass over the dots."""
    try:
        from tracer.services.topics.map_explain import value_key
        from tracer.services.topics.map_lobes import said_value
    except ImportError:
        return {}
    raw_of: dict[tuple[str, str], Any] = {}
    weight_all = 0.0
    weight_of: Counter = Counter()
    dots_of: Counter = Counter()
    value_all: Counter = Counter()
    value_of: dict[str, Counter] = defaultdict(Counter)
    dots_with: dict[str, Counter] = defaultdict(Counter)
    for point in this_points:
        cid = point["cluster_id"]
        w = float(point.get("sessions") or 1.0)
        weight_all += w
        # These Counters hold float weights (sessions per dot); typeshed types
        # a Counter's values as int.
        weight_of[cid] += w  # type: ignore[assignment]
        dots_of[cid] += 1
        attrs = point.get("attrs") or {}
        for key in keys:
            value = attrs.get(key)
            if value is None or isinstance(value, dict | list):
                continue
            pair = (key, value_key(value))
            raw_of.setdefault(pair, value)
            value_all[pair] += w  # type: ignore[assignment]
            value_of[cid][pair] += w  # type: ignore[assignment]
            dots_with[cid][pair] += 1
    out: dict[str, dict] = {}
    for cid, here_w in weight_of.items():
        if here_w <= 0:
            continue
        n = dots_of[cid]
        best, best_score = None, 0.0
        for pair, w in value_of[cid].items():
            share = w / here_w
            # Against the whole week's dots, the group's own too, as
            # mapdata.js:842 passes the lens's aggregate as the rest.
            rest = value_all[pair] / weight_all if weight_all > 0 else 0.0
            lift = share / rest if rest > 0 else (9.9 if share > 0 else 1.0)
            z = (
                (share - rest) / math.sqrt(rest * (1 - rest) / n)
                if 0 < rest < 1
                else 0.0
            )
            exclusive = (
                share >= STANDOUT_EXCLUSIVE
                and share - rest >= STANDOUT_GAP
                and z >= STANDOUT_EXCLUSIVE_Z
            )
            if not (
                ((lift >= STANDOUT_LIFT and z >= STANDOUT_Z) or exclusive)
                and share >= STANDOUT_SHARE
                and share - rest >= STANDOUT_GAP
                and dots_with[cid][pair] >= STANDOUT_DOTS
            ):
                continue
            score = (min(lift, STANDOUT_LIFT_CAP) - 1) * share
            if best is not None and score <= best_score:
                continue
            # Turns numbered from 0 say one less than how many there were.
            key = pair[0]
            from_one = sessions and (key, "0") not in value_all
            words = said_value(key, raw_of[pair], counts_turns=from_one)
            if words:
                best, best_score = (pair, words, share), score
        if best is not None:
            (key, value), words, share = best
            out[cid] = {
                "key": key,
                "v": value,
                "v_label": words,
                "share": round(share, 4),
            }
    return out


def _lead_words(lobes: list[dict]) -> str | None:
    """ "95% in Spanish": the value nearly all of a group carries
    (``map_lobes``' whole part), with its property; None where it has no such
    part, or no plain words for it. A part named after a topic of the paired
    grouping is that topic's name."""
    whole = next((lobe for lobe in lobes if lobe.get("whole")), None)
    lead = ((whole or {}).get("top_attrs") or [{}])[0]
    if not whole or not whole.get("whole_share") or not lead.get("v_label"):
        return None
    words = lead["v_label"]
    if lead.get("key") not in LENS_LABEL:
        from tracer.services.topics.map_lobes import said_value

        words = said_value(lead.get("key"), lead.get("v"))
    return f"{_pct(whole['whole_share'])}% {words}" if words else None


def answer(
    lens: str,
    clusters: list[dict],
    unit_label: dict,
    standouts: Mapping[str, dict] | None = None,
    quiet: Mapping[str, Any] | None = None,
    all_change: str | None = None,
) -> dict | None:
    """The one line above the map, and the part of it that is bad.
    ``standouts`` (cluster_id → its stand-out value) lead the short lens's
    share, as mapdata.js answerOf's ``lc.topAttrs`` "more" row does.
    ``quiet`` counts the units that failed quietly (``_quiet_failures``).
    ``all_change``: what every unit did meanwhile, beside a group's growth."""
    many = unit_label["many"]
    live = [c for c in clusters if c["size"] > 0 and not c["flags"]["merged"]]
    if not live:
        return None
    largest = max(live, key=lambda c: (c["size"], c["id"]))
    named = [c for c in live if c["kind"] not in ("other", "emerging")]
    more = ""
    if lens == "want":
        candidates = [
            c
            for c in named
            if c["share"] >= WANT_MIN_SHARE and c["size"] >= WANT_MIN_UNITS
        ]
        suggested = sum(1 for c in clusters if c["kind"] == "emerging")
        more = f" · {suggested} suggested" if suggested else ""
        if candidates:
            worst = max(
                candidates,
                key=lambda c: (c["outcome_mix"]["unresolved"] / c["size"], c["size"]),
            )
            bad = f"{_pct(worst['outcome_mix']['unresolved'] / worst['size'])}% unresolved"
            text = f"{worst['name']} · {bad}{more}"
            return {"text": text, "bad": bad, "cluster_id": worst["id"]}
    elif lens == "short":
        failing = [c for c in named if c.get("lobes")]
        pick = (
            max(failing, key=lambda c: c["size"])
            if failing
            else (max(named, key=lambda c: c["size"]) if named else largest)
        )
        # The share says what it is a share of (mapdata.js answerOf): the
        # value that stands out in the group, else the value nearly all of
        # it carries, else the request it mostly came from ("Repeated the
        # same answer · 23% Return an item").
        standout = (standouts or {}).get(pick["id"]) or {}
        lead = _lead_words(pick.get("lobes") or [])
        if standout.get("v_label") and standout.get("share"):
            bad = f"{_pct(standout['share'])}% {standout['v_label']}"
        elif lead:
            bad = lead
        elif pick["links"]:
            link = pick["links"][0]
            bad = f"{_pct(link['share'])}% {link['name']}"
        else:
            bad = f"{_fmt(pick['size'])} {many}"
        text = f"{pick['name']} · {bad}"
        if pick["flags"].get("grew"):
            text += f" · {round(pick['size'] / pick['prev_size'], 1)}x last week"
            if all_change:
                text += f" · {all_change}"
        return {"text": text, "bad": bad, "cluster_id": pick["id"]}
    elif lens == "feel":
        # The answer is about the frustrated (mapdata.js answerOf), the
        # biggest feeling only where none is.
        frustrated = next(
            (c for c in named if str(c["name"]).strip().lower() == "frustrated"),
            None,
        )
        pick = frustrated or largest
        if frustrated is None and named:
            pick = max(named, key=lambda c: c["size"])
        bad = f"{_pct(pick['share'])}%"
        text = f"{pick['name']} {bad}"
        if pick["links"]:
            text += f" · mostly {pick['links'][0]['name']}"
        return {"text": text, "bad": bad, "cluster_id": pick["id"]}
    elif lens == "did":
        failed = [c for c in named if c.get("region") == QUIET]
        if failed and quiet and quiet["n"]:
            top = max(failed, key=lambda c: c["size"])
            bad = _fmt(quiet["n"])
            text = f"Failed quietly · {bad} {many}"
            if quiet.get("name"):
                text += f" · {_pct(quiet['share'])}% {quiet['name']}"
            return {"text": text, "bad": bad, "cluster_id": top["id"]}
    pick = max(named, key=lambda c: c["size"]) if named else largest
    return {
        "text": f"{pick['name']} · {_fmt(pick['size'])} {many}{more}",
        "bad": None,
        "cluster_id": pick["id"],
    }


@pg_memory.parallel_fallback()
def map_model(
    project,
    lens: str,
    *,
    window,
    unit_ids: set[str] | None,
    topic_id: str | None,
    max_points: int,
    compare: bool,
) -> dict:
    """The E33 result for one lens."""
    from tracer.models.topics import TopicConfig

    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    unit = getattr(config, "unit", "") or "sessions"
    start, end = window
    day0 = end - timedelta(days=DAYS)
    this_start = end - timedelta(days=WEEK)
    meta = _meta(project, lens, unit, day0)

    layout = latest_layout(project, lens)
    if layout is None:
        meta["state"] = "no_layout"
        if _has_vectors(project, lens, unit, (day0, end)):
            meta["layout_queued"] = _queue_layout(project, lens)
        else:
            # No layout can be drawn, and none is asked for.
            meta["reason"] = "no_vectors"
        return _empty(meta)

    result = _hour_build(project, config, lens, unit, layout, meta, end)
    if result["meta"]["state"] != "ok":
        return result
    # A topic page draws its dots as the hub's map does (one dot stands for
    # as many units on both); a smaller read (a tile) gets fewer dots.
    if max_points < FULL_POINTS and not topic_id:
        result = _thin(result, max_points)
    if topic_id:
        result = _focus(project, lens, result, str(topic_id), this_start, end)
    if unit_ids is not None:
        result = _matched(project, lens, result, unit_ids, (this_start, end))
    return {key: value for key, value in result.items() if key not in PRIVATE_KEYS}


def _hour_build(
    project,
    config,
    lens,
    unit,
    layout,
    meta,
    end,
    *,
    warm: bool = False,
    rebuild: bool = False,
) -> dict:
    """The grouping's one build for the hour ``end`` falls in (14 days to
    ``end``), kept so every read in the hour draws from it. A warm keeps it
    past the next warm (WARM_TTL_S), and builds it again unless its own last
    build rests on the same newest read and is younger than WARM_REBUILD_S
    (``_warm_kept``). Once the build has lapsed, a read is served the last
    one of the same key (``KEPT_S``) while one rebuild runs in the
    background (``_revalidate``); ``rebuild`` is that rebuild. A build an
    edit, a decision or a new layout overtook while it ran is not kept: its
    key is never read again, and the one that replaced it stays. While a
    nightly run is under way the build that is kept is the map as it is, also
    for a warm; once it is over, that build is the last one until the next is
    made (``night``)."""
    key = _build_key(project, lens, layout, end)
    stands = night.standing(project)
    if not rebuild:
        held = _held_build(stands, key, end)
        if held is not None:
            return held
    read: str | None = None
    if warm:
        # Read before the build: sessions read meanwhile leave a stamp
        # older than the build, so the next warm builds again.
        read = _newest_read(project)
        kept = None if read is None else _warm_kept(key, read, stands.since)
        if kept is not None:
            return kept
    result: dict | None = None if warm or rebuild else cache.get(key)
    # Whether the last build is not shown for a session removed since.
    removed = False
    if result is not None:
        fresh, storing = _freshness(key, result)
        # Sessions a nightly run moved between topics are in no part of the
        # key: a build from before its end has lapsed by that.
        if fresh and _built_at(result) >= stands.since:
            return result
        removed = stands.shows_removed(_built_at(result))
        if (
            result.get(BUILT_TO) == end.isoformat()
            and not removed
            and (storing or _may_rebuild())
        ):
            # Lapsed. The same key holds the same hour, topics and
            # suggestions, so only units read or removed since are wrong in
            # it: served as it is while one rebuild runs, or while the build
            # that replaces it is being stored. Not with a unit removed for
            # longer than any page shows it.
            if not storing:
                _revalidate(project, config, lens, unit, layout, end, key)
            return {**result, "meta": {**result["meta"], "refreshing": True}}
        # Lapsed, and of a window that ended earlier or later in the hour, or
        # with no thread allowed to build the next: this read's own is built
        # here, as once the build was gone.
        result = None
    elif not (warm or rebuild):
        older = _from_before_the_night(project, lens, layout, end)
        if older is not None and stands.shows_removed(_built_at(older)):
            older, removed = None, True
        if older is not None and _may_rebuild():
            _revalidate(project, config, lens, unit, layout, end, key)
            return {**older, "meta": {**older["meta"], "refreshing": True}}
    if removed:
        return _build_in_turn(
            project, config, lens, unit, layout, meta, end, key, stands
        )
    if result is None:
        began = time.time()
        result = _build(
            project,
            config,
            lens,
            unit,
            layout,
            meta,
            end - timedelta(days=DAYS),
            end - timedelta(days=WEEK),
            end,
            None,
            None,
            FULL_POINTS,
        )
        # A grouping still sorting is asked for again every few seconds: only
        # a drawable map is kept, and one with a topic still sorting in only
        # briefly, so its sorted dots follow soon after.
        if result["meta"]["state"] == "ok":
            newest = latest_layout(project, lens)
            if newest is None or _build_key(project, lens, newest, end) != key:
                logger.info(
                    "topics_map_build_overtaken",
                    project_id=str(project.id),
                    lens=lens,
                )
                return result
            sorting = any(c["flags"].get("sorting") for c in result["clusters"])
            ttl = 60 if sorting else (WARM_TTL_S if warm else CACHE_SECONDS)
            result[BUILD_ID] = uuid.uuid4().hex
            result[BUILT_TO] = end.isoformat()
            result[BUILT_AT] = began
            # Kept for KEPT_S, fresh for ttl (its stamp): one copy serves
            # both. The stamp goes first, so no read finds the build without
            # it and rebuilds what was just built.
            _mark_fresh(key, ttl, result[BUILD_ID])
            cache.set(key, result, timeout=60 if sorting else KEPT_S)
            if not _supersede(project, lens, key, end):
                _keep_only(key, ttl)
            if warm and not sorting:
                _note_warm_build(key, read)
        else:
            # Not drawable now: the last build is not served in its place.
            _drop_build(key)
    return result


def _build_in_turn(
    project, config, lens, unit, layout, meta, end, key: str, stands: night.Standing
) -> dict:
    """The build of ``key`` for a read that may not be shown the last one, for
    a session removed since: one such read builds it, in the slot of a rebuild
    in the background (``_revalidate``), and the others wait for that build, as
    those of a page do (``analytics.serve_last``). Where it failed, or was
    begun before the removal too, they take turns; where it left no map to
    draw, or takes too long, each builds its own."""
    from tracer.services.topics import analytics

    slot = f"{key}:{REBUILD_STAMP}"
    deadline = time.monotonic() + analytics.REBUILD_LOCK_S
    while True:
        token, mine = analytics._take(slot, analytics.LOCK_LIFE_S)
        if mine is not False or time.monotonic() >= deadline:
            break
        analytics._await_release(slot, deadline)
        made = _kept_build(key)
        if made is None:
            break
        at = _built_at(made)
        if at >= stands.since and not stands.shows_removed(at):
            return made
    with analytics._held(slot, token, REBUILD_SLOT_S) if mine else nullcontext():
        return _hour_build(project, config, lens, unit, layout, meta, end, rebuild=True)


def _built_at(result: dict) -> float:
    """When what ``result`` was built from was read (``time.time()``)."""
    return float(result.get(BUILT_AT) or 0.0)


def _held_build(stands: night.Standing, key: str, end) -> dict | None:
    """The build kept under ``key`` while a nightly run holds it as it is
    (``night.Standing.holds``), kept on until that is over; None without one,
    and for a map with a topic still sorting in, which follows that as ever."""
    if not stands.left:
        return None
    found = _whole(_kept_build(key), end)
    if found is None or any(c["flags"].get("sorting") for c in found["clusters"]):
        return None
    if not stands.holds(found.get(BUILT_AT)):
        return None
    try:
        cache.touch(key, max(stands.left, KEPT_S))
    except Exception:  # noqa: BLE001 - it lapses, and is built again
        logger.warning("topics_map_build_unheld", exc_info=True)
    if stands.ending:
        # The next is on its way, as on every page (``analytics.serve_last``).
        return {**found, "meta": {**found["meta"], "refreshing": True}}
    return found


def _from_before_the_night(project, lens: str, layout, end) -> dict | None:
    """The build of the map from before the nightly run changed it last; None
    where a person did since, or none is kept."""
    edits = night.shown_map(project, lens, _edits(project, lens))
    if edits is None:
        return None
    key = f"{_cache_key(project, lens, layout.layout_version, end)}:{edits}"
    return _whole(_kept_build(key), end)


def _kept_build(key: str) -> dict | None:
    try:
        found = cache.get(key)
    except Exception:  # noqa: BLE001 - it is built again
        logger.warning("topics_map_build_unreadable", exc_info=True)
        return None
    return found if isinstance(found, dict) else None


def _whole(found: dict | None, end) -> dict | None:
    """``found`` when it is of the window that ends at ``end``."""
    if found is None or found.get(BUILT_TO) != end.isoformat():
        return None
    return found


def _freshness(key: str, result: dict) -> tuple[bool, bool]:
    """``(fresh, storing)`` of the build kept under ``key``: whether it is
    within its time (CACHE_SECONDS, or WARM_TTL_S for a warm's), its stamp
    naming it, else whether the stamp names one that is being stored now, for
    STORING_S after the stamp was written. A cache that can't tell counts the
    build it gave as fresh."""
    try:
        stamp = cache.get(f"{key}:{FRESH_STAMP}")
    except Exception:  # noqa: BLE001 - the build is served as it is
        logger.warning("topics_map_fresh_stamp_unreadable", exc_info=True)
        return True, False
    if not isinstance(stamp, dict):
        return False, False
    if stamp.get("build") == result.get(BUILD_ID):
        return True, False
    return False, timezone.now().timestamp() - stamp["at"] < STORING_S


def _mark_fresh(key: str, ttl: int, build_id: str) -> None:
    stamp = {"build": build_id, "at": timezone.now().timestamp()}
    try:
        cache.set(f"{key}:{FRESH_STAMP}", stamp, timeout=ttl)
    except Exception:  # noqa: BLE001 - the next read only builds again
        logger.warning("topics_map_fresh_stamp_unwritable", exc_info=True)


def _drop_build(key: str) -> None:
    try:
        cache.delete_many([key, f"{key}:{FRESH_STAMP}", f"{key}:{WARM_STAMP}"])
    except Exception:  # noqa: BLE001 - it lapses on its own
        logger.warning("topics_map_build_undropped", exc_info=True)


def _supersede(project, lens: str, key: str, end) -> bool:
    """Notes ``key`` as the build kept of its hour, one of the grouping's
    KEPT_HOURS newest, and drops the ones it replaces: the build of the same
    hour before an edit, a decided suggestion or a new layout (another key),
    and those of the hours before the newest. So the builds kept for KEPT_S
    stay at most KEPT_HOURS per project and grouping, not one per hour and
    edit. False for a build of any other hour: an earlier one (a read of a
    past window), or one still to come (AHEAD_MAX), which must not stand in
    the way of the hub's own. It replaces nothing and is kept only while it
    is fresh (``_keep_only``). Two builds stored at once may leave one
    undropped; it lapses on its own."""
    if end > timezone.now() + AHEAD_MAX:
        return False
    newest = f"{NEWEST_BUILDS}:{project.id}:{lens}"
    hour = end.strftime("%Y-%m-%dT%H")
    try:
        kept = cache.get(newest)
        kept = dict(kept) if isinstance(kept, dict) else {}
        hours = sorted({*kept, hour}, reverse=True)
        if hour not in hours[:KEPT_HOURS]:
            return False
        replaced = [kept[old] for old in hours[KEPT_HOURS:]]
        if kept.get(hour) not in (None, key):
            replaced.append(kept[hour])
        kept[hour] = key
        cache.set(
            newest, {held: kept[held] for held in hours[:KEPT_HOURS]}, timeout=KEPT_S
        )
        for old in replaced:
            _drop_build(old)
    except Exception:  # noqa: BLE001 - the builds it replaces lapse on their own
        logger.warning("topics_map_superseded_undropped", exc_info=True)
    return True


def _keep_only(key: str, ttl: int) -> None:
    """Keeps the build of ``key`` for ``ttl`` seconds only."""
    try:
        cache.touch(key, ttl)
    except Exception:  # noqa: BLE001 - it lapses after KEPT_S instead
        logger.warning("topics_map_build_unshortened", exc_info=True)


def _revalidate(project, config, lens, unit, layout, end, key: str) -> None:
    """Builds ``key`` again in the background, once at a time across
    processes (its slot); a read meanwhile is served the last build. One that
    failed is not tried again for a minute (``analytics.tried_lately``).
    Where the slot can't be asked for (the cache is down), the next read asks
    again."""
    from tracer.services.topics import analytics

    if analytics.tried_lately(key):
        return
    slot = f"{key}:{REBUILD_STAMP}"
    token, mine = analytics._take(slot, analytics.LOCK_LIFE_S)
    if not mine:
        return

    def rebuild() -> None:
        with analytics._held(slot, token, REBUILD_SLOT_S):
            try:
                with pg_memory.parallel_fallback():
                    meta = _meta(project, lens, unit, end - timedelta(days=DAYS))
                    _hour_build(
                        project, config, lens, unit, layout, meta, end, rebuild=True
                    )
            except Exception:  # noqa: BLE001 - the last build is served meanwhile
                analytics.note_tried(key)
                logger.warning(
                    "topics_map_rebuild_failed",
                    project_id=str(project.id),
                    lens=lens,
                    exc_info=True,
                )

    if not _start_rebuild(rebuild):
        analytics._let_go(slot, token)


def _may_rebuild() -> bool:
    """Whether this process may read on a thread of its own at all
    (``analytics.reader_limit``, TOPICS_READER_CONNECTIONS)."""
    from tracer.services.topics import analytics

    return bool(analytics.reader_limit() > 0)


def _start_rebuild(work: Callable[[], None]) -> bool:
    """Runs ``work`` on a thread of its own, with one of the process's reader
    connections (``analytics.reader_limit``), at most REBUILD_THREADS at once
    in this process; False when none of either is free or no thread could be
    started (the caller serves the kept build, and its next read asks
    again)."""
    from tracer.services.topics import analytics

    if not _rebuilds.acquire(blocking=False):
        logger.info("topics_map_rebuild_deferred", short_of="rebuilds")
        return False
    readers = analytics._readers()
    if not readers.take(1):
        _rebuilds.release()
        logger.info("topics_map_rebuild_deferred", short_of="readers")
        return False

    def run(context) -> None:
        from django.db import connections

        try:
            context.run(work)
        finally:
            try:
                connections.close_all()
            finally:
                readers.give(1)
                _rebuilds.release()

    thread = threading.Thread(
        target=run,
        args=(contextvars.copy_context(),),
        name="topics-map-rebuild",
        daemon=True,
    )
    try:
        thread.start()
    except RuntimeError:  # no thread to be had: the next read asks again
        logger.warning("topics_map_rebuild_thread_unstarted", exc_info=True)
        readers.give(1)
        _rebuilds.release()
        return False
    return True


# The background rebuilds running in this process (``_start_rebuild``).
_rebuilds = threading.BoundedSemaphore(REBUILD_THREADS)


def _newest_read(project) -> str | None:
    """When the project's newest session was read, as the stamp a warm
    build rests on ("-" before the first; None when it can't be read, and
    the warm builds again)."""
    from tracer.services.topics import analytics

    try:
        at = analytics._latest_read(project)
    except Exception:  # noqa: BLE001 - the warm builds again
        logger.warning("topics_map_warm_read_unreadable", exc_info=True)
        return None
    return at.isoformat() if isinstance(at, datetime) else "-"


def _note_warm_build(key: str, read: str | None) -> None:
    if read is None:
        return
    try:
        cache.set(
            f"{key}:{WARM_STAMP}",
            {"read": read, "at": timezone.now().isoformat()},
            timeout=WARM_TTL_S,
        )
    except Exception:  # noqa: BLE001 - the next warm only builds again
        logger.warning("topics_map_warm_stamp_unwritable", exc_info=True)


def _warm_kept(key: str, read: str, since: float) -> dict | None:
    """The build a warm keeps as it is, for WARM_TTL_S more: its own last
    build of the key, on the same newest read, younger than WARM_REBUILD_S,
    not from before ``since`` (``night.Standing``) and still named by its fresh
    stamp. None means build again (any doubt, a cache outage included)."""
    stamp_key = f"{key}:{WARM_STAMP}"
    try:
        stamp = cache.get(stamp_key)
        if not isinstance(stamp, dict) or stamp.get("read") != read:
            return None
        built = datetime.fromisoformat(str(stamp.get("at")))
        if (timezone.now() - built).total_seconds() >= WARM_REBUILD_S:
            return None
        result = cache.get(key)
        if not isinstance(result, dict) or not _freshness(key, result)[0]:
            return None
        if _built_at(result) < since:
            return None
        if not cache.touch(f"{key}:{FRESH_STAMP}", WARM_TTL_S):
            return None
        cache.touch(stamp_key, WARM_TTL_S)
    except Exception:  # noqa: BLE001 - the warm builds again
        logger.warning("topics_map_warm_stamp_unreadable", exc_info=True)
        return None
    return result


def warmed_lenses(project, config) -> list[str]:
    """The groupings the map draws for the project: its mapped built-in
    lenses, then What the AI did, each with a layout."""
    lenses = [
        str(item.get("id") if isinstance(item, dict) else item)
        for item in (getattr(config, "lenses", None) or MAPPED_LENSES)
    ]
    mapped = [lens for lens in lenses if lens in MAPPED_LENSES] + [MAP_ONLY_LENS]
    return [lens for lens in dict.fromkeys(mapped) if latest_layout(project, lens)]


@pg_memory.parallel_fallback()
def warm_project(project, config, end: datetime) -> int:
    """Builds every grouping's map for the hour ``end`` falls in (the hub's
    window ends on the next whole hour) ahead of its first read, so
    switching the map to any grouping never waits for a build (the sweep's
    warm, about every 5 minutes, for a project whose Topics landing was read
    lately). Returns how many were kept."""
    unit = getattr(config, "unit", "") or "sessions"
    kept = 0
    for lens in warmed_lenses(project, config):
        layout = latest_layout(project, lens)
        if layout is None:
            continue
        meta = _meta(project, lens, unit, end - timedelta(days=DAYS))
        try:
            built = _hour_build(
                project, config, lens, unit, layout, meta, end, warm=True
            )
        except Exception:  # noqa: BLE001 - that grouping is read on request
            logger.warning(
                "topics_map_warm_failed",
                project_id=str(project.id),
                lens=lens,
                exc_info=True,
            )
            continue
        kept += int(built["meta"]["state"] == "ok")
    return kept


# ─── The units a dot stands for ──────────────────────────────────────────────
# A move from the map places at most this many units.
MAX_MOVED_UNITS = 5000
# Units matched to their nearest dot this many at a time.
NEAREST_CHUNK = 1024


def _cluster_members(project, lens: str) -> tuple[dict[str, list[str]], list[str]]:
    """``(members, other_ids)`` as ``_build`` groups the lens's topics: each
    drawn group's id with the ids of the topics that count under it (its
    subtopics and the topics merged into it), and the topics that count
    under Other (a catch-all topic, a removed one, and what folds into
    them)."""
    from tracer.models.topics import Topic, TopicStatus

    every = list(Topic.no_workspace_objects.filter(project=project, lens=lens))
    base_resolve = _resolver({str(t.id): t for t in every})
    shown = {
        str(s) for s in (TopicStatus.ACTIVE, TopicStatus.CANDIDATE, TopicStatus.HIDDEN)
    }
    tops = [t for t in every if t.parent_id is None and str(t.status) in shown]
    catch_all = {str(t.id) for t in tops if _catch_all(t) or _removed(t)}
    resolve = _folding(base_resolve, catch_all)
    members = {str(t.id): [str(t.id)] for t in tops if str(t.id) not in catch_all}
    for t in every:
        target = resolve(str(t.id))
        if target in members and str(t.id) != target:
            members[target].append(str(t.id))
    other_ids = sorted(str(t.id) for t in every if base_resolve(str(t.id)) in catch_all)
    return members, other_ids


def _nearest(dots: list[dict], rows: list) -> list[tuple[str, str]]:
    """``(unit_id, dot id)`` for each ``(unit_id, x, y, z)`` row: the dot
    nearest it on the map."""
    import numpy as np

    if not dots or not rows:
        return []
    centres = np.array([[d["x"], d["y"], d["z"]] for d in dots], dtype=float)
    ids = [str(d["id"]) for d in dots]
    squared = (centres**2).sum(axis=1)
    out: list[tuple[str, str]] = []
    for start in range(0, len(rows), NEAREST_CHUNK):
        chunk = rows[start : start + NEAREST_CHUNK]
        where = np.array([[r[1], r[2], r[3]] for r in chunk], dtype=float)
        # |u - d|² less |u|², the same for every dot of a row.
        distance = squared[None, :] - 2.0 * where @ centres.T
        best = distance.argmin(axis=1)
        out.extend((str(r[0]), ids[int(i)]) for r, i in zip(chunk, best, strict=True))
    return out


def represented_units(
    project, lens: str, dot_ids, *, end: datetime, limit: int = MAX_MOVED_UNITS
) -> list[str]:
    """The units the map's dots ``dot_ids`` stand for, the dots' own first,
    at most ``limit``.

    The dots are read on the grouping's build for the hour ``end`` falls in,
    the map they were picked on. A dot stands for the units of its group and
    week whose place on the map is nearer it than any other dot of that
    group and week, and for an even share (by a stable hash) of the units
    of that group and week the layout did not place (not for Other, whose
    unplaced units the islands are carved from), so every unit of a topic
    there is stood for by exactly one dot. A dot of a suggestion's island
    or of a grouping with no map drawn stands for its own unit only. The groups
    read are the picked dots' own, one week each, so the read is bounded by
    those groups' units."""
    from tracer.models.topics import TopicConfig, TopicMapPoint
    from tracer.services.topics import store

    picked = list(dict.fromkeys(str(u) for u in dot_ids))
    chosen = set(picked)
    config = TopicConfig.no_workspace_objects.filter(project=project).first()
    layout = latest_layout(project, lens)
    if config is None or layout is None or not chosen:
        return picked[:limit]
    unit = getattr(config, "unit", "") or "sessions"
    meta = _meta(project, lens, unit, end - timedelta(days=DAYS))
    build = _hour_build(project, config, lens, unit, layout, meta, end)
    if build["meta"]["state"] != "ok":
        return picked[:limit]
    groups: dict[tuple[str, bool], list[dict]] = defaultdict(list)
    for point in build["points"]:
        if point.get("day") is not None:
            groups[(str(point["cluster_id"]), point["day"] >= WEEK)].append(point)
    members, other_ids = _cluster_members(project, lens)
    this_start = end - timedelta(days=WEEK)
    weeks = {True: (this_start, end), False: (end - timedelta(days=DAYS), this_start)}
    found = list(picked)
    seen = set(picked)
    for (key, this_week), dots in groups.items():
        if len(found) >= limit:
            break
        if not any(dot["id"] in chosen for dot in dots):
            continue
        rows = store.assignments(project, lens, window=weeks[this_week])
        if key == OTHER and lens != "short":
            other = Q(topic_id__isnull=True)
            if other_ids:
                other |= Q(topic_id__in=other_ids)
            rows = rows.filter(other)
            if lens == "feel":
                rows = rows.filter(_felt("topic_id", "fact__feeling"))
        elif key in members:
            rows = rows.filter(topic_id__in=members[key])
        else:
            # A suggestion's island is carved out of Other by likeness, not
            # by place: its dots stand for their own units.
            continue
        placed = list(
            TopicMapPoint.no_workspace_objects.filter(
                project=project,
                lens=lens,
                layout_version=layout.layout_version,
                fact_id__in=rows.values("fact_id"),
            ).values_list("unit_id", "x", "y", "z")
        )
        for unit_id, dot_id in _nearest(dots, placed):
            if dot_id in chosen and unit_id not in seen:
                seen.add(unit_id)
                found.append(unit_id)
        # The layout places a sample of the units (about 1 in 28 of a large
        # group's week): the rest have no place to be nearest a dot. They
        # are shared out among the group's dots by a stable hash, so each
        # dot stands for about as many units as the dot scale says, and a
        # selection moves what it shows. Other keeps its placed units only:
        # the suggestions' islands are carved out of its unplaced units, so
        # a share of those would move sessions its dots never counted.
        if key == OTHER:
            continue
        order = sorted(str(dot["id"]) for dot in dots)
        here = {str(row[0]) for row in placed} | set(order)
        for raw in rows.values_list("unit_id", flat=True).iterator():
            if len(found) >= limit:
                break
            unit_id = str(raw)
            if unit_id in here or unit_id in seen:
                continue
            if order[_share(unit_id, len(order))] in chosen:
                seen.add(unit_id)
                found.append(unit_id)
    return found[:limit]


def _share(unit_id: str, n: int) -> int:
    """The index, among ``n`` dots, of the dot an unplaced unit is shared
    out to: the same on every read."""
    digest = hashlib.sha256(unit_id.encode()).digest()
    return int.from_bytes(digest[:8], "big") % n


def _thin(model: dict, max_points: int) -> dict:
    """The build drawn in at most ``max_points`` dots: each group keeps the
    first of its dots (the same md5 order every read samples in), as many
    as a build of that size would give it, each standing for its share of
    the group. Sizes, outcome mixes, centres and parts stay exact."""
    clusters = model["clusters"]
    this = {c["id"]: c["size"] for c in clusters if not c["flags"].get("merged")}
    last = {c["id"]: c["prev_size"] for c in clusters if not c["flags"].get("merged")}
    spp, q_this, q_last = plan_dots(this, last, max_points)
    if sum(q_this.values()) + sum(q_last.values()) > max_points:
        q_this, q_last = _cap_quotas(q_this, q_last, max_points)
        # Capped past the last step, a dot stands for more than it says.
        shown = sum(q_this.values())
        if shown and sum(this.values()) > spp * shown:
            spp = -(-sum(this.values()) // shown)
    kept: list[dict] = []
    taken: Counter = Counter()
    for point in model["points"]:
        week = "this" if point["day"] >= WEEK else "last"
        quotas = q_this if week == "this" else q_last
        key = (point["cluster_id"], week)
        if taken[key] >= quotas.get(point["cluster_id"], 0):
            continue
        taken[key] += 1
        kept.append(point)
    points = []
    for point in kept:
        week = "this" if point["day"] >= WEEK else "last"
        sizes = this if week == "this" else last
        dots = taken[(point["cluster_id"], week)] or 1
        points.append(
            {**point, "sessions": round(sizes.get(point["cluster_id"], 0) / dots, 1)}
        )
    return {
        **model,
        "meta": {**model["meta"], "sessions_per_point": spp},
        "points": points,
        "clusters": [
            {**c, "dots": taken[(c["id"], "this")]} if c["dots"] else c
            for c in clusters
        ],
    }


def _cap_quotas(
    q_this: dict[str, int], q_last: dict[str, int], max_points: int
) -> tuple[dict[str, int], dict[str, int]]:
    """Quotas that fit in ``max_points`` even past the last dot size, where
    every group's floor alone can add up to more (a tile asks for 100 dots
    of a map with 30 groups). This week keeps one dot per group it has any
    in; last week's dots go first. Within that, each group keeps its share."""
    drawn = sum(q_this.values()) + sum(q_last.values())
    if drawn <= max_points:
        return q_this, q_last
    keep_this = sum(1 for n in q_this.values() if n > 0)
    room = max(max_points, keep_this)
    this_total = sum(q_this.values())
    # One dot per group first, then the rest of the room by each group's
    # share of the dots past its first.
    extra = min(this_total, room) - keep_this
    spare = this_total - keep_this
    capped_this = {
        key: (1 + ((n - 1) * extra // spare if spare else 0) if n > 0 else 0)
        for key, n in q_this.items()
    }
    last_room = max(0, room - sum(capped_this.values()))
    last_total = sum(q_last.values())
    capped_last = {
        key: (n * last_room // last_total if last_total else 0)
        for key, n in q_last.items()
    }
    return capped_this, capped_last


def _focus(project, lens, model: dict, topic_id: str, this_start, end) -> dict:
    """A topic page's map: the build's own dots (one dot stands for as many
    units as on the hub's map), with the topic's subtopics, drawing the topic
    and its nearest groups only."""
    from tracer.models.topics import Topic
    from tracer.services.topics import store

    clusters = [dict(c) for c in model["clusters"]]
    focus = next((c for c in clusters if c["id"] == topic_id), None)
    if focus is None:
        return model
    every = list(Topic.no_workspace_objects.filter(project=project, lens=lens))
    by_id = {str(t.id): t for t in every}
    resolve = _resolver(by_id)
    members: dict[str, list[str]] = {topic_id: [topic_id]}
    for t in every:
        if str(t.id) != topic_id and resolve(str(t.id)) == topic_id:
            members[topic_id].append(str(t.id))
    base = store.assignments(
        project, lens, window=(this_start, end), include_other=True
    )
    _subtopics(
        base,
        by_id,
        clusters,
        members,
        topic_id,
        this_start,
        end,
        counted=model.get(SUBTOPIC_COUNTS),
    )
    if focus["kind"] != "topic":
        # A topic's parts were counted with the build, on the same week; any
        # other kind's are counted here from the paired counts it kept.
        _counted_parts(
            project,
            lens,
            focus,
            topic_id,
            (this_start, end),
            pairs=model.get(PAIR_COUNTS),
        )
    keep = {topic_id, *(focus.get("neighbors") or [])[:FOCUS_NEIGHBOURS]}
    return {
        **model,
        "clusters": [
            c for c in clusters if c["id"] in keep or c.get("merged_into") in keep
        ],
        "points": [p for p in model["points"] if p["cluster_id"] in keep],
    }


def _flag_since_layout(clusters, by_id, layout) -> None:
    """``flags.since_layout``: a topic made after the nightly layout ran.
    Its units keep the places the layout gave them as other groups', spread
    among their neighbours, until the next nightly run draws it together."""
    computed = getattr(layout, "computed_at", None)
    if computed is not None and timezone.is_naive(computed):
        computed = computed.replace(tzinfo=UTC)
    for cluster in clusters:
        topic = by_id.get(str(cluster.get("topic_id") or ""))
        made = getattr(topic, "created_at", None) if topic is not None else None
        if made is not None and timezone.is_naive(made):
            made = made.replace(tzinfo=UTC)
        cluster["flags"]["since_layout"] = bool(
            computed is not None and made is not None and made > computed
        )


def _counted_parts(
    project, lens, focus: dict, topic_id: str, window, pairs=None
) -> None:
    """A topic page's failing parts named after a topic of the paired
    grouping carry the count the page's Breakdown gives that pair: the
    topic's units of the week that the paired topic also holds, counted
    rather than added up from the dots' weights. At most MAX_LOBES counts.
    ``pairs`` is the build's paired counts (``PAIR_COUNTS``)."""
    _count_parts(project, lens, [(focus, topic_id)], window, pairs=pairs)


def _count_parts(project, lens, groups, window, pairs=None) -> None:
    """``_counted_parts`` for each ``(cluster, topic id)`` of ``groups`` at
    once, from the week's paired counts (``_pair_counts``): ``pairs``
    (``{"lenses": [...], "rows": [...]}``, as the build keeps them), and one
    read for any paired grouping they don't hold."""
    from tracer.services.topics import store

    parts = []
    wanted: dict[str, set[str]] = defaultdict(set)
    for focus, topic_id in groups:
        lobes = list(focus.get("lobes") or [])
        linked = [
            lobe for lobe in lobes if (lobe.get("rule") or {}).get("source") == "link"
        ]
        if not linked:
            continue
        parts.append((focus, topic_id, lobes, linked))
        for lobe in linked:
            rule = lobe["rule"]
            wanted[str(rule.get("key"))].add(str(rule.get("v")))
    if not parts:
        return
    # Each topic's units as store.assignments(topic_ids=[topic]) reads them:
    # as topic or subtopic, with every topic merged into it.
    merges = store.merge_map(project, lens)
    ids_of: dict[str, set[str]] = {}
    for _, topic_id, _, _ in parts:
        ids = {str(topic_id)}
        for merged, target in merges.items():
            if target in ids:
                ids.add(merged)
        ids_of[topic_id] = ids
    rows = list((pairs or {}).get("rows") or [])
    held = set((pairs or {}).get("lenses") or ())
    missing = sorted(key for key in wanted if key not in held)
    if missing:
        rows += _pair_counts(project, lens, window, missing)
    found: Counter = Counter()
    for own_topic, own_sub, paired_lens, paired_topic, n in rows:
        # A part counts the topic's units (no Other) its paired topic holds.
        if own_topic is None or paired_lens not in wanted:
            continue
        if paired_topic not in wanted[paired_lens]:
            continue
        for topic_id, ids in ids_of.items():
            if own_topic in ids or (own_sub and own_sub in ids):
                found[(topic_id, paired_lens, paired_topic)] += n
    for focus, topic_id, lobes, linked in parts:
        counted = {}
        for lobe in linked:
            rule = lobe["rule"]
            pair = (topic_id, str(rule.get("key")), str(rule.get("v")))
            counted[lobe.get("id")] = found.get(pair, 0)
        # New dicts: the build these came from may be the hour's kept one.
        # The part's outcome mix is scaled to the counted size, so its "N%
        # failed" is taken on the same sessions as its count.
        for index, lobe in enumerate(lobes):
            if lobe.get("id") not in counted:
                continue
            size = counted[lobe.get("id")]
            part = {**lobe, "size": size}
            mix = lobe.get("outcome_mix")
            if isinstance(mix, dict) and sum(mix.values()):
                part["outcome_mix"] = largest_remainder(size, mix)
            lobes[index] = part
        focus["lobes"] = lobes


def _matched(project, lens, model: dict, unit_ids, week) -> dict:
    """The build with the hub's filters drawn on it: dots that don't match
    fade (``matches``), and ``meta.matched`` counts the week's matching
    units. The layout and every group stay as they are."""
    from tracer.services.topics import store

    wanted = {str(u) for u in unit_ids}
    base = store.assignments(
        project, lens, window=week, unit_ids=unit_ids, include_other=True
    )
    if lens == "short":
        base = base.filter(topic_id__isnull=False)
    elif lens == "feel":
        base = store.with_fact_scope(base, project, week).filter(
            _felt("topic_id", "fact__feeling")
        )
    matched = base.count() if wanted else 0
    return {
        **model,
        "meta": {**model["meta"], "matched": matched},
        "points": [{**p, "matches": p["id"] in wanted} for p in model["points"]],
    }


def _build(
    project,
    config,
    lens,
    unit,
    layout,
    meta,
    day0,
    this_start,
    end,
    unit_ids,
    topic_id,
    max_points,
):
    from tracer.models.topics import Topic, TopicStatus
    from tracer.services.topics import analytics, store

    every = list(Topic.no_workspace_objects.filter(project=project, lens=lens))
    by_id = {str(t.id): t for t in every}
    base_resolve = _resolver(by_id)
    shown = {
        str(s) for s in (TopicStatus.ACTIVE, TopicStatus.CANDIDATE, TopicStatus.HIDDEN)
    }
    open_ = {str(s) for s in (TopicStatus.ACTIVE, TopicStatus.CANDIDATE)}
    tops = [t for t in every if t.parent_id is None and str(t.status) in shown]
    # A topic added and then undone while it was still sorting in was never
    # filled: it is not drawn, and what counts under it draws as Other.
    removed = {str(t.id) for t in tops if _removed(t)}
    tops = [t for t in tops if str(t.id) not in removed]
    if not any(str(t.status) in open_ for t in tops):
        meta["state"] = "sorting"
        meta["sorting_pct"] = _sorting_pct(project)
        return _empty(meta, layout)
    regrouping = _regrouping(tops, open_)
    if regrouping is not None:
        # The whole grouping is being sorted again: its topics have lost their
        # units for now, so the map waits instead of drawing them all as Other.
        meta["state"] = "sorting"
        meta["sorting_pct"] = regrouping
        return _empty(meta, layout)
    catch_all = {str(t.id) for t in tops if _catch_all(t)} | removed
    resolve = _folding(base_resolve, catch_all)
    tops = [t for t in tops if str(t.id) not in catch_all]
    # Every topic that counts under a catch-all one draws as Other.
    other_ids = sorted(str(t.id) for t in every if base_resolve(str(t.id)) in catch_all)
    merged = [
        t
        for t in every
        if t.parent_id is None
        and str(t.status) == str(TopicStatus.MERGED)
        and t.merged_into_id
        and resolve(str(t.id)) != OTHER
    ]
    members: dict[str, list[str]] = {str(t.id): [str(t.id)] for t in tops}
    for t in every:
        target = resolve(str(t.id))
        if target in members and str(t.id) != target:
            members[target].append(str(t.id))

    base = store.assignments(project, lens, window=(day0, end), include_other=True)
    if lens == "short":
        base = base.filter(topic_id__isnull=False)
    elif lens == "feel":
        base = base.filter(_felt("topic_id", "fact__feeling"))
    # The week counts and the paired counts are read beside each other.
    paired_lenses = _paired_lenses(lens)
    got: dict[str, Any] = {}

    def read_counts() -> None:
        got["counts"] = _week_counts(
            project, lens, unit, (day0, end), this_start, resolve
        )

    def read_pairs() -> None:
        got["pairs"] = _pair_counts(project, lens, (this_start, end), paired_lenses)

    def read_fell_short() -> None:
        # From the hour counts, as the Topics list: a few hundred rows.
        got["fell_short"] = analytics.fell_short(project, unit, (this_start, end))

    def read_quiet() -> None:
        got["quiet"] = _short_counts(project, (this_start, end))

    def short_counts() -> list[tuple]:
        if "quiet" not in got:
            read_quiet()
        rows: list[tuple] = got["quiet"]
        return rows

    reads = {"counts": read_counts, "pairs": read_pairs}
    if lens == "short":
        reads["fell_short"] = read_fell_short
    elif lens == "did" and _quiet_expected(project):
        # Beside the counts: read after the dots, which say whether a group
        # failed quietly at all, it was most of the time added.
        reads["quiet"] = read_quiet
    analytics.prefetch(list(reads.values()))
    for part, read_part in reads.items():
        if part not in got:
            read_part()
    counts, (total_all, total_last), subs, unfelt = got["counts"]
    pair_rows = got["pairs"]
    for t in tops:
        counts.setdefault(str(t.id), _no_counts())
    if lens != "short":
        counts.setdefault(OTHER, _no_counts())
    counts = {k: v for k, v in counts.items() if k == OTHER or k in members}

    # Open suggestions are islands carved out of Other; so is a suggestion
    # just added as a topic, until the last 30 days are sorted into it.
    islands = _emerging_items(project, lens, config)
    islands += _added_items(project, lens, config, tops, counts)
    sizes_this = {k: v["this"] for k, v in counts.items()}
    sizes_last = {k: v["last"] for k, v in counts.items()}
    if islands:
        carved_out = sum(island["carve"] for island in islands)
        sizes_this[OTHER] = max(0, sizes_this.get(OTHER, 0) - carved_out)
        for island in islands:
            sizes_this[island["id"]] = island["size"]
    total = sum(v["this"] for v in counts.values())
    spp, q_this, q_last = plan_dots(sizes_this, sizes_last, max_points)

    fields = POINT_FIELDS + (DID_FIELDS if lens == "did" else ())
    sampled: list[tuple[str, str, dict]] = []  # (cluster id, week, row)
    # A suggestion just added holds the units it was found in (they move in
    # when it is added): those are its dots first, and only the rest of its
    # quota is carved out of Other until the sort run fills it.
    own_dots: Counter = Counter()
    plan = [
        (
            key,
            week,
            quotas.get(key, 0),
            counts[key]["mix" if week == "this" else "mix_last"],
        )
        for key in counts
        if not (key == OTHER and islands)
        for week, quotas in (("this", q_this), ("last", q_last))
    ]
    if islands:
        # Other's last week is drawn as any group's. This week's is carved
        # into the islands below, from its first units in md5 order: as many
        # as the islands and Other could ask for, read with the rest.
        plan.append(
            (
                OTHER,
                "last",
                q_last.get(OTHER, 0),
                counts.get(OTHER, _no_counts())["mix_last"],
            )
        )
        most = q_this.get(OTHER, 0) + sum(
            q_this.get(island["id"], 0) for island in islands
        )
        plan.append((OTHER, "this", 2 * most, None))
    # Dots are drawn from the units the counts count: of a live fact that
    # started in the window (``_week_counts``), on the fact the ranked read
    # already joins for its outcome.
    drawn = _sample_all(
        store.with_fact_scope(base, project, (day0, end)),
        project,
        lens,
        layout.layout_version,
        plan,
        members,
        this_start,
        fields,
        other_ids=other_ids,
    )
    for key, week, _, _ in plan:
        if key == OTHER and islands:
            continue
        rows = drawn.get((key, week), [])
        sampled.extend((key, week, row) for row in rows)
        if week == "this":
            own_dots[key] = len(rows)
    if islands:
        island_quota = {
            island["id"]: max(0, q_this.get(island["id"], 0) - own_dots[island["id"]])
            for island in islands
        }
        island_quota[OTHER] = q_this.get(OTHER, 0)
        # As _sample(vector_lens=lens) gives them: Other's first units this
        # week in md5 order, each with its vector for the lens.
        candidates = drawn.get((OTHER, "this"), [])[: 2 * sum(island_quota.values())]
        vectors = _vectors(base, lens, [row["fact_id"] for row in candidates])
        candidates = [
            {**row, "vector": vectors.get(row["fact_id"])} for row in candidates
        ]
        carved = _carve_other(
            candidates, islands, island_quota, _min_sim(config.embed_model)
        )
        for key, rows in carved.items():
            sampled.extend((key, "this", row) for row in rows)
        sampled.extend((OTHER, "last", row) for row in drawn.get((OTHER, "last"), []))

    fact_ids = [str(row["fact_id"]) for _, _, row in sampled]
    where = _positions(project, lens, layout.layout_version, fact_ids)
    links = _point_links(project, lens, [str(row["unit_id"]) for _, _, row in sampled])
    dots_of = Counter(
        (key, week) for key, week, row in sampled if str(row["fact_id"]) in where
    )
    pts: list[dict] = []
    private: dict[str, dict] = {}
    for key, week, row in sampled:
        position = where.get(str(row["fact_id"]))
        if position is None:
            continue
        size = sizes_this.get(key, 0) if week == "this" else sizes_last.get(key, 0)
        dots = dots_of[(key, week)] or 1
        unit_id = str(row["unit_id"])
        own_topic = None if key == OTHER or key.startswith("sug:") else key
        # One in no topic may name the one it waits for (``night.spot``).
        sub = row.get("sub_topic_id") if own_topic else None
        sub = str(sub) if sub else None
        if sub and getattr(by_id.get(sub), "parent_id", None) is not None:
            if str(by_id[sub].parent_id) not in members.get(own_topic or "", []):
                sub = None
        # The earlier of its two starts, so its day is in the week it counts
        # in (``_week_counts``).
        started = min(row["started_at"], row["fact__started_at"])
        point = {
            "id": unit_id,
            "x": round(float(position["x"]), 3),
            "y": round(float(position["y"]), 3),
            "z": round(float(position["z"]), 3),
            "cluster_id": key,
            "topic_id": own_topic,
            "outcome": OUTCOME_BUCKET.get(row.get("fact__outcome") or "", "unclear"),
            "feeling": row.get("fact__feeling") or "",
            "day": _day_index(started, day0),
            # Its own date: the day it falls in runs from the read's hour,
            # so it can hold the end of the date before.
            "date": _date_of(started),
            "placed": _recent(position, row.get("fact__read_at"), layout),
            # Without skill file-read evidence (nonspan_attributes).
            "attrs": dict(nonspan_attributes(row.get("fact__attrs") or {})),
            "summary": dot_summary(row.get("fact__summary")),
            "sessions": round(size / dots, 1),
            "lobe_id": None,
            "sub_topic_id": sub,
            "edge": False,
            "matches": unit_ids is None or unit_id in unit_ids,
            "links": {**links.get(unit_id, {}), lens: key},
        }
        if lens == "short" and point["links"].get("short") == OTHER:
            point["links"]["short"] = None
        pts.append(point)
        if lens == "did" and week == "this":
            _collect_did(private, key, row)

    this_points = [p for p in pts if p["day"] >= WEEK]
    keys = _attr_keys(this_points)
    meta["attr_keys"] = keys
    gap_keys = _gap_keys(this_points, keys)
    meta["story_key"] = gap_keys[0] if gap_keys else None
    for point in pts:
        point["attrs"] = {k: v for k, v in point["attrs"].items() if k in keys}

    clusters = _clusters(
        project,
        lens,
        tops,
        merged,
        by_id,
        resolve,
        counts,
        islands,
        pts,
        sizes_this,
        sizes_last,
        # A feeling's share is of every unit, those that showed none too.
        total + unfelt,
        first_seen.read(project, lens, [t.id for t in (*tops, *merged)]),
        day0,
        meta["days"],
    )
    all_change = _flag_growth(clusters, total_all, total_last)
    if islands:
        _island_mixes(clusters, pts, islands)
    _flag_since_layout(clusters, by_id, layout)
    _neighbours(clusters)
    color_indexes(clusters)
    totals = {key: entry["this"] for key, entry in counts.items()}
    _cluster_links(lens, clusters, pair_rows, totals, resolve)
    if lens == "feel":
        _feel_parts(project, clusters, pts)
    if topic_id:
        _subtopics(base, by_id, clusters, members, str(topic_id), this_start, end)

    _hook_lobes(project, lens, clusters, pts, days=meta["days"])
    # A failing part named after a topic of the paired grouping carries its
    # counted size on the hub as on the topic page (and its Breakdown), not
    # its dots' weights added up, from the paired counts read with the
    # week's (a topic page of another kind counts its own from them,
    # ``_focus``).
    pairs = {"lenses": list(paired_lenses), "rows": pair_rows}
    lobed = [
        (cluster, str(cluster["id"]))
        for cluster in clusters
        if cluster["kind"] == "topic" and cluster.get("lobes")
    ]
    _count_parts(project, lens, lobed, (this_start, end), pairs=pairs)
    if lens == "did":
        _hook_regions(clusters, private)
    meta["releases"] = _releases(project, day0, end)
    meta["story_keys"], meta["story_values"] = _stories(clusters, gap_keys)
    meta["story_key"] = meta["story_keys"][0] if meta["story_keys"] else None

    meta.update(
        sessions_per_point=spp,
        total=total,
        total_all=total_all,
        unit_label=unit_words(project, unit),
    )
    meta["all_change"] = (
        growth.all_words(all_change, meta["unit_label"]["many"]) or None
    )
    if lens == "short":
        # The map draws the ones a topic holds; its line counts them all.
        wrong = max(total, got["fell_short"])
        meta["caption"] = (
            f"Only {meta['unit_label']['many']} where something went wrong · "
            f"{_fmt(wrong)} of {_fmt(total_all)}"
        )
        if wrong > total:
            meta["caption"] += f" · {_fmt(wrong - total)} in no topic, not drawn"
    elif unfelt:
        meta["caption"] = (
            f"{_fmt(unfelt)} of {_fmt(total_all)} {meta['unit_label']['many']} "
            "showed no feeling, not drawn"
        )
    if unit_ids is not None:
        meta["matched"] = base.filter(
            started_at__gte=this_start, unit_id__in=list(unit_ids)
        ).count()
    standouts = (
        _standouts(this_points, keys, sessions=unit == "sessions")
        if lens == "short"
        else None
    )
    quiet = (
        _quiet_failures(project, clusters, short_counts, resolve)
        if lens == "did"
        else None
    )
    if quiet:
        # Beside its share unresolved: many a quiet failure ended partly, so a
        # group can be painted for them with few unresolved.
        for cluster in clusters:
            cluster["quiet"] = quiet["groups"].get(cluster["id"], 0)
    meta["answer"] = answer(
        lens, clusters, meta["unit_label"], standouts, quiet, meta["all_change"]
    )

    if pts:
        bounds: dict | None = {
            "min": [min(p[a] for p in pts) for a in ("x", "y", "z")],
            "max": [max(p[a] for p in pts) for a in ("x", "y", "z")],
        }
    else:
        bounds = getattr(layout, "bounds", None) or None
    model = {
        "layout_version": layout.layout_version,
        "refreshed_at": layout.computed_at.isoformat() if layout.computed_at else None,
        "bounds": bounds,
        "meta": meta,
        "points": pts,
        "clusters": clusters,
    }
    meta["highlights"] = _hook_highlights(model)
    # Kept with the build for a topic page's subtopics and parts; never sent.
    model[SUBTOPIC_COUNTS] = subs
    model[PAIR_COUNTS] = pairs
    return model


def _point_links(project, lens: str, unit_ids: list[str]) -> dict[str, dict]:
    from tracer.models.topics import TopicAssignment
    from tracer.services.topics import store

    if not unit_ids:
        return {}
    others = [other for other in MAPPED if other != lens]
    # The other groupings' assignments of the units in one read, as
    # store.assignments(unit_ids=...) reads each grouping's.
    rows = (
        store.of_units(
            TopicAssignment.no_workspace_objects.filter(
                project_id=project.pk, lens__in=others
            ),
            set(unit_ids),
        )
        .order_by()
        # The topic as text: the ids are only ever compared and sent.
        .annotate(topic_text=Cast("topic_id", output_field=CharField()))
        .values_list("lens", "unit_id", "topic_text")
    )
    held: dict[tuple[str, str], Any] = {}
    for other, unit_id, topic in rows:
        held[(str(unit_id), other)] = topic
    links: dict[str, dict] = defaultdict(dict)
    for unit_id in dict.fromkeys(str(u) for u in unit_ids):
        for other in others:
            if (unit_id, other) not in held:
                continue
            topic = held[(unit_id, other)]
            links[unit_id][other] = (
                str(topic) if topic else (None if other == "short" else OTHER)
            )
    return links


def _collect_did(private: dict, key: str, row: dict) -> None:
    entry = private.setdefault(
        key,
        {"n": 0, "silent": 0, "failure": 0, "no_tool": 0, **dict.fromkeys(SIGNALS, 0)},
    )
    entry["n"] += 1
    entry["silent"] += bool(row.get("fact__silent_failure"))
    entry["failure"] += bool(row.get("fact__failure_present"))
    entry["no_tool"] += bool(row.get("fact__no_tool"))
    signals = row.get("fact__signals") or {}
    for name in SIGNALS:
        entry[name] += bool(signals.get(name)) if isinstance(signals, dict) else 0


def _aware(at):
    if isinstance(at, datetime) and timezone.is_naive(at):
        return at.replace(tzinfo=UTC)
    return at


def since_label(at, day0: datetime, days: list[str] | None) -> str | None:
    """The day a group started: the calendar date (UTC) it was first seen
    on, as its topic page and its Per day bars name it. The map's 14 days
    run from the hour its read ends on, so the day a dot falls in can hold
    two dates; "since" never takes the neighbouring one."""
    at = _aware(at)
    if not isinstance(at, datetime):
        return None
    return _day(at.astimezone(UTC))


def _date_of(at) -> str | None:
    """A unit's own start date (UTC, ISO), the name its dot's card shows."""
    if isinstance(at, str):
        try:
            at = datetime.fromisoformat(at.replace("Z", "+00:00"))
        except ValueError:
            return None
    at = _aware(at)
    if not isinstance(at, datetime):
        return None
    return at.astimezone(UTC).date().isoformat()


def _cluster(cid, kind, topic, name, size, prev, total, mix, no_tool, seen, day0, days):
    """``seen``: when the lens's topics were first seen (``first_seen.Seen``)."""
    week = (day0 + timedelta(days=DAYS - WEEK), day0 + timedelta(days=DAYS))
    whole = seen.tells_growth({"start": day0, "end": week[0]})
    sorting = _sorting(topic) if topic else False
    status = getattr(topic, "status", "") if topic else ""
    new = bool(topic) and seen.new(topic.id, week)
    ref = getattr(topic, "origin_ref", None) if topic else None
    ref = ref if isinstance(ref, dict) else {}
    # A short name given when the group was named ("Said done, was pending"),
    # else its name in full, as every grouping's labels and links have it.
    shortened = str(ref.get("short_name") or "").strip() or name
    since = since_label(seen.of(topic.id), day0, days) if new else None
    return {
        "id": cid,
        "kind": kind,
        "topic_id": str(topic.id) if topic else None,
        "name": name,
        "short_name": shortened,
        "centroid": [0.0, 0.0, 0.0],
        "radius": RADIUS_MIN,
        "size": int(size),
        "prev_size": int(prev),
        "share": round(size / total, 4) if total else 0.0,
        "dots": 0,
        "outcome_mix": dict(mix),
        "flags": {
            "new": new,
            "no_tool": bool(size and no_tool >= NO_TOOL_SHARE * size),
            # Told once every group is counted (``_flag_growth``).
            "grew": False,
            # ``prev_size`` is of a part of last week: more is no growth.
            "part_before": not whole,
            "handoff_expected": bool(getattr(topic, "expected_handoff", False)),
            "hidden": status == "hidden",
            "merged": status == "merged",
            "sorting": sorting,
        },
        "since": since,
        "emerging": None,
        "lobes": [],
        "neighbors": [],
        "region": None,
        "links": [],
        "merged_into": None,
        "color_index": None,
    }


def _flag_growth(clusters: list[dict], units: int, before: int) -> float | None:
    """Marks the groups that grew, by the rule of the Topics list's Grew chip
    (``growth``): against the units outside it, of all ``units`` this week and
    ``before`` last week. Other is no topic, so it is not marked. Returns what
    every unit did between the two, None where they held, or where the
    grouping holds only a part of last week."""
    whole = all(not c["flags"]["part_before"] for c in clusters)
    for cluster in clusters:
        if cluster["kind"] == "other":
            continue
        found = growth.kind(
            cluster["size"], cluster["prev_size"], units, before, whole=whole
        )
        cluster["flags"]["grew"] = found == growth.GROWN
    return growth.all_change(units, before) if whole else None


def _clusters(
    project,
    lens,
    tops,
    merged,
    by_id,
    resolve,
    counts,
    islands,
    pts,
    sizes_this,
    sizes_last,
    total,
    seen,
    day0,
    days=None,
):
    kind = KIND_OF_LENS.get(lens, "topic")
    empty_mix = dict.fromkeys(BUCKETS, 0)
    island_of = {island["id"]: island for island in islands}
    clusters = []
    for topic in sorted(
        tops, key=lambda t: (-counts.get(str(t.id), {}).get("this", 0), str(t.id))
    ):
        entry = counts.get(str(topic.id))
        if entry is None:
            continue
        island = island_of.get(str(topic.id))
        cluster = _cluster(
            str(topic.id),
            "added" if _added(topic) else kind,
            topic,
            topic.name,
            island["size"] if island else entry["this"],
            entry["last"],
            total,
            empty_mix if island else entry["mix"],
            entry["no_tool"],
            seen,
            day0,
            days,
        )
        if island:
            # A suggestion just added: drawn where its island was, at its size,
            # until the last 30 days are sorted into it. It is a topic now
            # (it opens its topic page), so it carries no suggestion.
            cluster["flags"]["new"] = True
            cluster["since"] = _island_since(island["item"], day0, days)
        ref = topic.origin_ref if isinstance(topic.origin_ref, dict) else {}
        if lens == "did" and ref.get("region"):
            # The region the behaviour was given when it was named.
            cluster["_region"] = str(ref["region"])
        clusters.append(cluster)
    for island in islands:
        if not island["open"]:
            continue
        item = island["item"]
        cluster = _cluster(
            island["id"],
            "emerging",
            None,
            item.proposed_name,
            sizes_this.get(island["id"], 0),
            0,
            total,
            empty_mix,
            0,
            seen,
            day0,
            days,
        )
        cluster["emerging"] = _emerging(item, day0, days)
        cluster["since"] = _island_since(item, day0, days)
        cluster["flags"]["new"] = True
        clusters.append(cluster)
    if OTHER in counts:
        entry = counts[OTHER]
        clusters.append(
            _cluster(
                OTHER,
                "other",
                None,
                "Other",
                sizes_this.get(OTHER, entry["this"]),
                sizes_last.get(OTHER, entry["last"]),
                total,
                entry["mix"],
                entry["no_tool"],
                seen,
                day0,
                days,
            )
        )
    by_cluster: dict[str, list[dict]] = defaultdict(list)
    for point in pts:
        by_cluster[point["cluster_id"]].append(point)
    for cluster in clusters:
        own = by_cluster.get(cluster["id"], [])
        this_week = [p for p in own if p["day"] >= WEEK]
        cluster["dots"] = len(this_week)
        basis = this_week or own
        if basis:
            centre = _centre(basis)
            cluster["centroid"] = centre
            rms = _rms_xy(basis, centre)
            cluster["radius"] = round(
                _clamp(RADIUS_RMS * rms, RADIUS_MIN, RADIUS_MAX), 3
            )
            limit = EDGE_RMS * rms
            for point in own:
                gap = math.hypot(point["x"] - centre[0], point["y"] - centre[1])
                point["edge"] = bool(rms and gap > limit)
    _island_radii(clusters, set(island_of))
    by_id_cluster = {c["id"]: c for c in clusters}
    for topic in merged:
        target = resolve(str(topic.id))
        cluster = _cluster(
            str(topic.id),
            kind,
            topic,
            topic.name,
            0,
            0,
            total,
            empty_mix,
            0,
            seen,
            day0,
            days,
        )
        cluster["flags"]["merged"] = True
        cluster["merged_into"] = target if target in by_id_cluster else None
        if cluster["merged_into"]:
            cluster["centroid"] = list(by_id_cluster[target]["centroid"])
        clusters.append(cluster)
    return clusters


def _seen_day(item, day0, days: list[str] | None) -> str | None:
    """The date (ISO, UTC) a suggestion was first seen on: its own calendar
    date, as its Per day counts (one a calendar day) and the topic page name
    it, whatever hour the map's read ends on; without a first-seen time, the
    day of its first Per day count."""
    first_seen = _aware(getattr(item, "first_seen", None))
    if isinstance(first_seen, datetime):
        return first_seen.astimezone(UTC).date().isoformat()
    daily = _padded_daily(item, days)
    first = next((i for i, n in enumerate(daily) if n > 0), None)
    return days[first] if first is not None and days else None


def _padded_daily(item, days: list[str] | None = None) -> list[int]:
    """A suggestion's Per day counts (one a UTC calendar day, oldest first)
    on the map's ``days``, each on its own date. The counts end on the day
    the item was made (the demo seed's) or the day before its last nightly
    run (``daily_counts``, which saves it again): the one that puts the
    first count on the first-seen date, else the nightly run's. Lined up
    with the map's last 14 days instead, they slid a day on from the day
    after they were written ("since Dec 15" over a first bar on Dec 16).
    Without a write time or ``days``, the last 14 counts as they are."""
    daily = [int(v) for v in (item.daily or []) if isinstance(v, int | float)][-DAYS:]
    padded = [0] * (DAYS - len(daily)) + daily
    written = _aware(getattr(item, "updated_at", None))
    if not days or not isinstance(written, datetime):
        return padded
    last = written.astimezone(UTC).date() - timedelta(days=1)
    first = next((i for i, n in enumerate(padded) if n > 0), None)
    seen = _aware(getattr(item, "first_seen", None))
    made = _aware(getattr(item, "created_at", None)) or written
    if first is not None and isinstance(seen, datetime) and isinstance(made, datetime):
        # A decision or reopen saves the item again, so the seed's end is
        # its creation day, not its last save.
        end = made.astimezone(UTC).date()
        if end - timedelta(days=DAYS - 1 - first) == seen.astimezone(UTC).date():
            last = end
    by_day = {
        (last - timedelta(days=DAYS - 1 - i)).isoformat(): n
        for i, n in enumerate(padded)
    }
    lined = [by_day.get(day, 0) for day in days]
    # Written long before the map's days (or the write time moved on with a
    # later save): none of its counts lands on them, so they stay as they are.
    return lined if any(lined) or not any(padded) else padded


def _emerging(item, day0, days) -> dict:
    """A suggestion's island facts: its review item, sessions this week, its
    14 days of counts lined up with the map's days, the day it was first
    seen, and the topic it would merge into."""
    return {
        "review_id": str(item.id),
        "first_seen": _seen_day(item, day0, days),
        "sessions": int(item.sessions or 0),
        "daily": _padded_daily(item, days),
        "merge_into": _merge_into(item),
    }


def _merge_into(item) -> dict | None:
    """The topic a suggestion would merge into, by Review's rule
    (``views.topics.review._merge_suggestion``): the one stored, or what that
    was merged into since, while it is an open topic of the lens. None for any
    other, as nobody can choose it: one a person hid, or one that a nightly run
    under way has made (``night``)."""
    from tracer.services.topics import store

    suggested = getattr(item, "merge_suggestion", None)
    target = store.resolve_topic(suggested) if suggested is not None else None
    if (
        target is None
        or target.deleted
        or target.lens != item.lens
        or target.project_id != item.project_id
        or target.status not in night.OPEN_STATUSES
    ):
        return None
    return {"topic_id": str(target.id), "name": target.name}


def _island_since(item, day0, days) -> str | None:
    """An island's "since": the map's day it was first seen on (the day its
    first dots fall on)."""
    seen = _seen_day(item, day0, days)
    return _day(datetime.fromisoformat(seen)) if seen else None


def _island_radii(clusters: list[dict], island_ids: set[str]) -> None:
    """Islands are drawn as big as their share, on the same scale as the
    groups around them (radius ∝ √share), not as big as their few dots
    spread. All islands share one scale: when the smallest falls under the
    floor, every island is raised by the same factor, so they stay in the
    order of their sizes rather than all meeting at the floor."""
    if not island_ids:
        return
    scales = sorted(
        c["radius"] / math.sqrt(c["share"])
        for c in clusters
        if c["id"] not in island_ids
        and c["kind"] in ("topic", "behaviour", "feeling")
        and c["dots"]
        and c["share"] > 0
    )
    if not scales:
        return
    scale = scales[len(scales) // 2]
    radii = {
        c["id"]: scale * math.sqrt(c["share"])
        for c in clusters
        if c["id"] in island_ids and c["share"] > 0
    }
    if not radii:
        return
    lift = max(1.0, PART_RADIUS_MIN / min(radii.values()))
    for cluster in clusters:
        if cluster["id"] in radii:
            radius = radii[cluster["id"]] * lift
            cluster["radius"] = round(_clamp(radius, PART_RADIUS_MIN, RADIUS_MAX), 3)


def _island_mixes(clusters: list[dict], pts: list[dict], islands: list[dict]):
    """How the islands ended, from their dots, at their size; and Other's
    own outcome mix, without the units carved out of it into the islands
    (the exact counts covered both)."""
    outcomes: dict[str, Counter] = defaultdict(Counter)
    for point in pts:
        if point["day"] >= WEEK:
            outcomes[point["cluster_id"]][point["outcome"]] += 1
    by_id = {c["id"]: c for c in clusters}
    carved = dict.fromkeys(BUCKETS, 0)
    for island in islands:
        cluster = by_id.get(island["id"])
        if cluster is None:
            continue
        seen = {b: outcomes[island["id"]].get(b, 0) for b in BUCKETS}
        cluster["outcome_mix"] = largest_remainder(cluster["size"], seen)
        for bucket, n in largest_remainder(island["carve"], seen).items():
            carved[bucket] += n
    other = by_id.get(OTHER)
    if other is None:
        return
    own = {b: max(0, other["outcome_mix"].get(b, 0) - carved[b]) for b in BUCKETS}
    if sum(own.values()) != other["size"]:
        own = largest_remainder(other["size"], own)
    other["outcome_mix"] = own


def _stories(
    clusters: list[dict], fallback: str | list[str] | None
) -> tuple[list[str], dict]:
    """The attributes the map's story is told in, first first: the value
    that runs through each failing part ("Prompt v2.4" on Refund status's),
    the part with the most failing units first, then the attributes whose
    values fail most differently across the dots (``fallback``, widest gap
    first), up to three. ``(keys, {key: value})`` for Colour by's
    suggestions and the dot card."""
    found: list[tuple[float, str, str, object]] = []
    for cluster in clusters:
        handoff = bool(cluster["flags"].get("handoff_expected"))
        for lobe in cluster.get("lobes") or []:
            mix = lobe.get("outcome_mix") or {}
            failing = (mix.get("unresolved") or 0) + (
                0 if handoff else (mix.get("escalated") or 0)
            )
            rows = [
                row
                for row in lobe.get("top_attrs") or []
                if isinstance(row, dict) and row.get("key") not in MAPPED
            ]
            if not rows:
                continue
            row = min(
                rows,
                key=lambda r: (-(r.get("share") or 0), -(r.get("lift") or 0)),
            )
            found.append((-failing, str(lobe.get("id")), str(row["key"]), row["v"]))
    keys: list[str] = []
    values: dict[str, object] = {}
    for _, _, key, value in sorted(found, key=lambda f: (f[0], f[1])):
        if key not in values:
            keys.append(key)
            values[key] = value
    # Then every attribute with a clearly worse value, widest gap first.
    more = [fallback] if isinstance(fallback, str) else list(fallback or [])
    for key in more:
        if key and key not in values and key not in keys:
            keys.append(key)
    return keys[:STORY_KEYS_MAX], values


def _paired_lenses(lens: str) -> tuple[str, ...]:
    """The groupings a lens's links and linked parts pair with: its paired
    one (LINK_LENS), then the ones it also links to (EXTRA_LINK_LENS)."""
    other_lens = LINK_LENS.get(lens)
    if not other_lens:
        return ()
    return (other_lens, *EXTRA_LINK_LENS.get(lens, ()))


def _pair_counts(project, lens: str, window, paired_lenses) -> list[list]:
    """This week's units of the grouping (``window``) by ``[own topic id,
    own subtopic id, paired lens, paired topic id, units]``, exact, for the
    groups' links (``_links_to``) and linked parts (``_count_parts``); ids
    are None for no topic. A unit with no assignment in a paired grouping
    has no row for it.

    One grouped statement: the grouping's assignments of the week, of the
    units the week counts count (a live fact started in it too,
    ``store.with_fact_scope``), joined on the unit's fact to the paired
    groupings' of the same week (a unit's assignments all carry its fact's
    start, ``store.upsert_fact`` moves them with it). Every side is read
    from an index alone (the assignments'
    ``topic_asg_window_cover_idx``, the facts' narrow window index), never
    the rows; a unit holds at most one live assignment per grouping. Where
    it falls short counts only units with a shortfall."""
    from django.db import connections

    from tracer.models.topics import TopicAssignment
    from tracer.services.topics import store

    if not paired_lenses:
        return []
    own = store.with_fact_scope(
        store.assignments(project, lens, window=window, include_other=True),
        project,
        window,
    )
    if lens == "short":
        own = own.filter(topic_id__isnull=False)
    elif lens == "feel":
        own = own.filter(_felt("topic_id", "fact__feeling"))
    own = own.order_by().values(
        o_fact=F("fact_id"), o_topic=F("topic_id"), o_sub=F("sub_topic_id")
    )
    own_sql, own_params = store.sql_of(own)
    paired = (
        TopicAssignment.no_workspace_objects.filter(
            project_id=project.pk,
            lens__in=list(paired_lenses),
            started_at__gte=window[0],
            started_at__lt=window[1],
        )
        .order_by()
        .values(p_fact=F("fact_id"), p_lens=F("lens"), p_topic=F("topic_id"))
    )
    paired_sql, paired_params = store.sql_of(paired)
    with connections[own.db].cursor() as cursor:
        cursor.execute(
            'SELECT m."o_topic", m."o_sub", p."p_lens", p."p_topic", COUNT(*) '
            f"FROM ({own_sql}) AS m "
            f'JOIN ({paired_sql}) AS p ON p."p_fact" = m."o_fact" '
            "GROUP BY 1, 2, 3, 4",
            (*own_params, *paired_params),
        )
        found = cursor.fetchall()
    return [
        [
            str(own_topic) if own_topic else None,
            str(own_sub) if own_sub else None,
            paired_lens,
            str(paired_topic) if paired_topic else None,
            int(n),
        ]
        for own_topic, own_sub, paired_lens, paired_topic, n in found
    ]


def _cluster_links(lens, clusters, pair_rows, totals, resolve) -> None:
    """Each cluster's top 3 groups in the paired lens, by share of its units
    this week (exact, ``_pair_counts``). What users want also pairs with
    What the AI did (its links follow, marked ``lens: "did"``), counted the
    same way as What the AI did's own links back, so both directions
    agree. ``totals`` holds each cluster's units this week."""
    pairs = _paired_lenses(lens)
    if not pairs:
        return
    for cluster in clusters:
        cluster["links"] = []
    for paired_lens in pairs:
        links = _links_to(pair_rows, totals, resolve, paired_lens)
        for cluster in clusters:
            if cluster["size"]:
                cluster["links"].extend(links.get(cluster["id"], []))


def _links_to(pair_rows, totals, resolve, other_lens) -> dict:
    """{cluster id: its top links in ``other_lens``}, from the week's paired
    counts (``_pair_counts``): each unit's own topic, resolved to the group
    it counts under, against its topic in the other grouping. The units with
    no assignment there (a cluster's ``totals`` less its paired ones), or
    with no topic, are Other there, except in Where it falls short, where a
    unit with no shortfall has no link."""
    from tracer.models.topics import Topic

    table: dict[str, Counter] = defaultdict(Counter)
    matched: Counter = Counter()
    for own_topic, _, paired_lens, paired_topic, n in pair_rows:
        if paired_lens != other_lens:
            continue
        own = resolve(own_topic) if own_topic else OTHER
        matched[own] += n
        if paired_topic is None:
            if other_lens == "short":
                continue
            paired_topic = OTHER
        table[own][paired_topic] += n
    if other_lens != "short":
        for own, total in totals.items():
            unpaired = total - matched[own]
            if unpaired > 0:
                table[own][OTHER] += unpaired
    ids = {tid for counter in table.values() for tid in counter if tid != OTHER}
    names = {
        str(k): v
        for k, v in Topic.no_workspace_objects.filter(id__in=list(ids)).values_list(
            "id", "name"
        )
    }
    found: dict[str, list[dict]] = {}
    for own, counter in table.items():
        whole = sum(counter.values()) or 1
        top = sorted(counter.items(), key=lambda pair: (-pair[1], pair[0]))
        found[own] = [
            {
                "lens": other_lens,
                "cluster_id": target,
                "name": names.get(target, "Other"),
                "share": round(n / whole, 4),
            }
            for target, n in top[:LINKS_TOP]
        ]
    return found


def _feel_parts(project, clusters, pts) -> None:
    from tracer.models.topics import Topic

    by_cluster: dict[str, list[dict]] = defaultdict(list)
    for point in pts:
        if point["day"] >= WEEK:
            by_cluster[point["cluster_id"]].append(point)
    wanted: dict[str, list[tuple[str, list[dict]]]] = {}
    ids: set[str] = set()
    for cluster in clusters:
        groups: dict[str, list[dict]] = defaultdict(list)
        for point in by_cluster.get(cluster["id"], []):
            want = (point.get("links") or {}).get("want")
            if want and want != OTHER:
                groups[want].append(point)
        top = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:PARTS_TOP]
        wanted[cluster["id"]] = top
        ids.update(tid for tid, _ in top)
    names = {
        str(k): v
        for k, v in Topic.no_workspace_objects.filter(id__in=list(ids)).values_list(
            "id", "name"
        )
    }
    for cluster in clusters:
        parts = []
        dots = cluster["dots"] or 1
        for tid, members in wanted.get(cluster["id"], []):
            centre = _centre(members)
            parts.append(
                {
                    "id": f"{cluster['id']}:want:{tid}",
                    "topic_id": tid,
                    "name": names.get(tid, "Other"),
                    "centroid": centre,
                    "radius": round(
                        _clamp(
                            RADIUS_RMS * _rms_xy(members, centre),
                            PART_RADIUS_MIN,
                            RADIUS_MAX,
                        ),
                        3,
                    ),
                    "dots": len(members),
                    "share": round(len(members) / dots, 4),
                }
            )
        cluster["parts"] = parts


def _subtopics(
    base, by_id, clusters, members, topic_id, this_start, end, counted=None
) -> None:
    """The topic's subtopics with this week's units each: from the build's
    own counts (``counted``, ``[topic id, subtopic id, units]``), or read."""
    focus = next((c for c in clusters if c["id"] == topic_id), None)
    if focus is None:
        return
    ids = members.get(topic_id, [topic_id])
    rows: Any
    if counted is not None:
        held = set(ids)
        per_sub: Counter = Counter()
        for topic, sub, n in counted:
            if topic in held:
                per_sub[sub] += n
        rows = [{"sub_topic_id": sub, "n": n} for sub, n in per_sub.items()]
    else:
        rows = (
            base.filter(
                started_at__gte=this_start,
                started_at__lt=end,
                topic_id__in=ids,
                sub_topic_id__isnull=False,
            )
            .order_by()
            .values("sub_topic_id")
            .annotate(n=Count("id"))
        )
    subtopics = []
    for row in rows:
        sub = by_id.get(str(row["sub_topic_id"]))
        if sub is None:
            continue
        subtopics.append({"id": str(sub.id), "name": sub.name, "sessions": row["n"]})
    focus["subtopics"] = sorted(subtopics, key=lambda s: (-s["sessions"], s["name"]))


def _hook_lobes(project, lens, clusters, pts, days=None) -> None:
    lobes_for: Callable[..., dict[str, list[dict]]] | None
    try:
        from tracer.services.topics.map_lobes import lobes_for
    except ImportError:
        lobes_for = None
    if lobes_for is None:
        return
    by_cluster: dict[str, list[dict]] = defaultdict(list)
    # The week before: only to date each part from the day it began.
    before: dict[str, list[dict]] = defaultdict(list)
    for point in pts:
        if point["day"] >= WEEK:
            by_cluster[point["cluster_id"]].append(point)
        else:
            before[point["cluster_id"]].append(point)
    targets = {
        c["id"]: by_cluster.get(c["id"], [])
        for c in clusters
        if c["kind"] in ("topic", "behaviour", "feeling") and c["dots"]
    }
    # Groups where a hand-over is the expected end: an escalation there is
    # the group working, not a failing part.
    handoff = {
        c["id"]
        for c in clusters
        if c["id"] in targets and c["flags"].get("handoff_expected")
    }
    extra: dict[str, Any] = {"handoff": handoff} if handoff else {}
    earlier = {cid: before[cid] for cid in targets if before.get(cid)}
    if earlier:
        extra["earlier"] = earlier
    try:
        found = lobes_for(project, lens, targets, days=days, **extra) or {}
    except Exception:  # noqa: BLE001 - failing parts are optional; the map still draws
        logger.exception("topics_map_lobes_failed", project_id=str(project.id))
        return
    by_point = {p["id"]: p for p in pts}
    for cluster in clusters:
        lobes = list(found.get(cluster["id"]) or [])
        for lobe in lobes:
            for unit_id in lobe.pop("unit_ids", None) or []:
                point = by_point.get(str(unit_id))
                if point is not None:
                    point["lobe_id"] = lobe.get("id")
        cluster["lobes"] = lobes


def _hook_regions(clusters, private) -> None:
    for cluster in clusters:
        entry = private.get(cluster["id"])
        if not entry:
            continue
        n = entry["n"] or 1
        cluster["_signals"] = {name: round(entry[name] / n, 4) for name in SIGNALS}
        cluster["_silent_share"] = round(entry["silent"] / n, 4)
        cluster["_failure_share"] = round(entry["failure"] / n, 4)
        cluster["_no_tool_share"] = round(entry["no_tool"] / n, 4)
    regions_for: Callable[[list[dict]], dict[str, str]] | None
    try:
        from tracer.services.topics.map_lobes import regions_for
    except ImportError:
        regions_for = None
    try:
        regions = (regions_for(clusters) or {}) if regions_for is not None else {}
    except Exception:  # noqa: BLE001 - regions are optional; the legend just omits them
        logger.exception("topics_map_regions_failed")
        regions = {}
    for cluster in clusters:
        region = regions.get(cluster["id"])
        cluster["region"] = region if cluster["kind"] != "other" else None
        for private_key in (
            "_signals",
            "_silent_share",
            "_failure_share",
            "_no_tool_share",
            "_region",
        ):
            cluster.pop(private_key, None)


def _releases(project, day0, end) -> list[dict]:
    markers_in: Callable[..., list[dict]] | None
    try:
        from tracer.services.topics.release_attribution import markers_in
    except ImportError:
        markers_in = None
    if markers_in is None:
        return []
    try:
        markers = markers_in(project, (day0, end)) or []
    except Exception:  # noqa: BLE001 - release markers are optional on the map
        logger.exception("topics_map_releases_failed", project_id=str(project.id))
        return []
    out = []
    for marker in markers:
        at = marker.get("at")
        out.append(
            {
                "id": str(marker.get("id")),
                "name": str(marker.get("name") or ""),
                "at": at.isoformat() if isinstance(at, datetime) else str(at or ""),
                "day": _day_index(at, day0),
            }
        )
    return out


def _hook_highlights(model: dict) -> list[dict]:
    highlights: Callable[[dict], list[dict]] | None
    try:
        from tracer.services.topics.map_lobes import highlights
    except ImportError:
        highlights = None
    if highlights is None:
        return []
    try:
        return list(highlights(model) or [])[:3]
    except Exception:  # noqa: BLE001 - "Show me" links are optional
        logger.exception("topics_map_highlights_failed")
        return []
