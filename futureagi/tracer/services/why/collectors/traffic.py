"""Kinds of requests lane: topics of what users ask for that are new in the
window, and topics already asked whose share of the sessions shifted in it,
as Topics sorted them.

A "want" topic first seen inside the window is a new kind of request. It is
a change in who comes and what they ask, not in the agent, so it is read as
the traffic lane's change and never compared as a rollout: it fits by timing
only. Topics found the day Topics was switched on were already there, so
they are not new. A topic asked before whose share of the day's sessions
stepped (``share_shifts``) is a change in the mix of requests, read the same
way. Postgres only: the topics' own rows and one grouped read of the
sessions' assignments by topic and day; no span is read.

The lane is connected once the project's Topics is on.
"""

from datetime import UTC, timedelta

from django.core.cache import cache
from django.db.models import Count
from django.db.models.functions import TruncDay
from django.utils.dateparse import parse_datetime

from tracer.services.topics import first_seen
from tracer.services.why import lanes

FROM_TOPICS = "from Topics"
# The lens whose topics are the kinds of requests users make.
REQUESTS_LENS = "want"
LIVE_STATUSES = ("active", "candidate")
# Topics first seen this close to when Topics was switched on were found by
# the first sort, not by new traffic.
FIRST_SORT = timedelta(days=1)
# What a new kind of request reads as in a change's words.
NEW_REQUEST = "new kind of request"

DAY = timedelta(days=1)
# A topic's share shifted on a day when the days from it (at least
# SHIFT_HOLD_DAYS, at most SHIFT_AFTER_DAYS) read its share at least
# SHIFT_POINTS points and SHIFT_RATIO times away from the SHIFT_BASE_DAYS
# before it, each side holding at least SHIFT_MIN_SESSIONS sessions.
SHIFT_BASE_DAYS = 7
SHIFT_AFTER_DAYS = 3
SHIFT_HOLD_DAYS = 2
SHIFT_POINTS = 5.0
SHIFT_RATIO = 1.5
SHIFT_MIN_SESSIONS = 30
# At most this many shifts, the largest first: the lane names the moves
# worth reading, not every wobble.
SHIFT_MAX = 5
# The sessions' day counts by topic are kept this long, by project and
# window, as the changes summary keeps its whole events read: a share shift
# holds for days, and the grouped read is the lane's slowest part (every
# session of the window and the week before it).
SHIFT_COUNTS_CACHE_S = 300


def _shift(days, counts, totals, first, end) -> tuple | None:
    """``(day, before, after)`` for the day in ``[first, end)`` a topic's
    share stepped most, in percent, or None. ``counts`` and ``totals`` map a
    UTC day to the topic's sessions and all sessions."""
    found = None
    for day in days:
        if day < first or day + SHIFT_HOLD_DAYS * DAY > end:
            continue
        base = [d for d in days if day - SHIFT_BASE_DAYS * DAY <= d < day]
        after = [d for d in days if day <= d < min(end, day + SHIFT_AFTER_DAYS * DAY)]
        base_n = sum(totals[d] for d in base)
        after_n = sum(totals[d] for d in after)
        if base_n < SHIFT_MIN_SESSIONS or after_n < SHIFT_MIN_SESSIONS:
            continue
        was = 100.0 * sum(counts.get(d, 0) for d in base) / base_n
        now = 100.0 * sum(counts.get(d, 0) for d in after) / after_n
        low, high = sorted((was, now))
        if high - low < SHIFT_POINTS or high < SHIFT_RATIO * low:
            continue
        if found is None or high - low > abs(found[2] - found[1]):
            found = (day, was, now)
    return found


def _day_counts(project, first, end) -> list[tuple]:
    """``[(day, topic_id or None, sessions)]``: the "want" lens's sessions
    from ``SHIFT_BASE_DAYS`` before ``first`` to ``end``, grouped by UTC day
    and topic in one read, kept SHIFT_COUNTS_CACHE_S by project and window."""
    from tracer.models.topics import TopicAssignment

    since = first - SHIFT_BASE_DAYS * DAY
    key = f"why-traffic-days:v1:{project.pk}:{since.isoformat()}:{end.isoformat()}"
    kept = cache.get(key)
    if isinstance(kept, list):
        return kept
    rows = (
        TopicAssignment.no_workspace_objects.filter(
            project_id=project.pk,
            lens=REQUESTS_LENS,
            started_at__gte=since,
            started_at__lt=end,
            deleted=False,
        )
        .annotate(day=TruncDay("started_at", tzinfo=UTC))
        .values("day", "topic_id")
        .annotate(n=Count("id"))
        .order_by()
    )
    counts = [
        (
            lanes.utc(row["day"]),
            None if row["topic_id"] is None else str(row["topic_id"]),
            int(row["n"]),
        )
        for row in rows
    ]
    cache.set(key, counts, SHIFT_COUNTS_CACHE_S)
    return counts


def share_shifts(project, since, end, skip: set[str]) -> list[dict]:
    """A traffic event for each top-level "want" topic not in ``skip`` (the
    new ones) whose share of the sessions stepped on a day in ``[since,
    end)``: the largest ``SHIFT_MAX``, each at the UTC midnight it stepped,
    named "Refund status share 8% → 15%" with ``diff`` ``{topic_id, lens,
    name, new: False, before, after}`` (percent). One grouped read of the
    sessions' assignments by topic and day, from ``SHIFT_BASE_DAYS`` before
    ``since`` (``_day_counts``, kept a few minutes); sessions in no topic
    count in the day's total. Topic names and states are read fresh."""
    from tracer.models.topics import Topic

    since, end = lanes.utc(since), lanes.utc(end)
    first = since.replace(hour=0, minute=0, second=0, microsecond=0)
    if since > first:
        first += DAY
    totals: dict = {}
    by_topic: dict = {}
    for day, topic_id, n in _day_counts(project, first, end):
        totals[day] = totals.get(day, 0) + n
        if topic_id is not None:
            by_topic.setdefault(topic_id, {})[day] = n
    if not by_topic:
        return []
    days = sorted(totals)
    names = dict(
        Topic.no_workspace_objects.filter(
            id__in=list(by_topic),
            project_id=project.pk,
            lens=REQUESTS_LENS,
            parent__isnull=True,
            status__in=LIVE_STATUSES,
            deleted=False,
        ).values_list("id", "name")
    )
    found = []
    for topic_id, name in names.items():
        key = str(topic_id)
        if key in skip:
            continue
        moved = _shift(days, by_topic[key], totals, first, end)
        if moved is not None:
            found.append((key, name, *moved))
    found.sort(key=lambda row: -abs(row[4] - row[3]))
    events = []
    for key, name, day, was, now in found[:SHIFT_MAX]:
        label = f"{name} share {was:.0f}% → {now:.0f}%"
        events.append(
            {
                **lanes.event(
                    "traffic", f"share:{key}", day, label, FROM_TOPICS, ref=key
                ),
                "diff": {
                    "topic_id": key,
                    "lens": REQUESTS_LENS,
                    "name": name,
                    "new": False,
                    "before": round(was, 1),
                    "after": round(now, 1),
                },
            }
        )
    return events


def _config(project):
    from tracer.models.topics import TopicConfig

    if getattr(project, "pk", None) is None:
        return None
    return (
        TopicConfig.no_workspace_objects.filter(project_id=project.pk)
        .only(
            "id", "enabled", "status", "enabled_at", "backfill_progress", "created_at"
        )
        .first()
    )


def _first_sort(config):
    """When the project's first sort ended or, until it has, when it began."""
    began = (config.backfill_progress or {}).get("started_at")
    return config.enabled_at or parse_datetime(str(began or "")) or config.created_at


def _on(config) -> bool:
    return bool(config and config.enabled and config.status != "off")


def collect(project, start, end, run) -> tuple[str, list[dict]]:
    """The lane's origin ("" while Topics is off for the project) and its
    events: each top-level "want" topic, live or a candidate, first seen in
    ``[start, end)`` and later than the first sort, then the topics asked
    before whose share stepped after the first sort (``share_shifts``). An
    event carries the topic's id as ``ref`` and ``{topic_id, lens, name,
    new}`` as its ``diff``, so the page can open the topic. More than
    ``lanes.MAX_NEW_KEYS`` new topics raise ``lanes.TooManyKeys``. ``run``
    is unused: topics are in Postgres."""
    from tracer.models.topics import Topic

    config = _config(project)
    if not _on(config):
        return "", []
    since = start
    first_sort = _first_sort(config)
    if first_sort is not None:
        since = max(start, lanes.utc(first_sort) + FIRST_SORT)
    if since >= end:
        return FROM_TOPICS, []
    # First seen when its first session started, which is never after the topic
    # was stored: a topic added today whose sessions go back weeks came with
    # no new traffic.
    stored = Topic.no_workspace_objects.filter(
        project_id=project.pk,
        lens=REQUESTS_LENS,
        parent__isnull=True,
        status__in=LIVE_STATUSES,
        first_seen_at__gte=since,
        deleted=False,
    )
    rows = list(
        first_seen.annotated(stored, str(project.pk))
        .filter(seen_at__gte=since, seen_at__lt=end)
        .order_by("seen_at", "id")
        .values("id", "name", "seen_at")[: lanes.MAX_NEW_KEYS + 1]
    )
    if len(rows) > lanes.MAX_NEW_KEYS:
        raise lanes.TooManyKeys(f"more than {lanes.MAX_NEW_KEYS} new topics")
    found = []
    for row in rows:
        topic_id = str(row["id"])
        found.append(
            {
                **lanes.event(
                    "traffic",
                    topic_id,
                    row["seen_at"],
                    row["name"],
                    FROM_TOPICS,
                    ref=topic_id,
                    ramp=None,
                ),
                "diff": {
                    "topic_id": topic_id,
                    "lens": REQUESTS_LENS,
                    "name": row["name"],
                    "new": True,
                },
            }
        )
    shifts = share_shifts(project, since, end, {event["ref"] for event in found})
    if shifts:
        found = sorted([*found, *shifts], key=lambda event: lanes.utc(event["at"]))
    return FROM_TOPICS, found
