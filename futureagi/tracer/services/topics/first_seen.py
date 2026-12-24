"""When a topic was first seen, and whether it is new.

``Topic.first_seen_at`` is written with the topic: the moment Topics found it,
a person added it or a suggestion was accepted. Its sessions can be weeks
older: turning Topics on sorts the last 30 days, and an added topic takes the
sessions it fits. A topic was first seen when its first session started, so
that is what every page reads, here; the stored moment stands for a topic no
session is in, and for one whose first sessions have been removed since.

A topic is new when it was first seen within the window *and* the lens holds
enough of the time before the window for its absence there to mean something
(``Seen.new``): a project whose sessions begin with the window has nothing to
call new. For the same reason a topic grew only against a period before that
the lens holds (``Seen.tells_growth``); fewer sessions than in a part of it are
fewer all the same.

One statement reads any number of topics: one probe of the (project, lens,
topic, started_at) index each, one for the lens's first session, and one for
each topic merged into them. Sub-topics have no such index, so theirs comes
from the hour counts, to the hour.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db.models import F, Min, OuterRef, Subquery
from django.db.models.functions import Least

# How much of the time before the window the lens has to hold for a topic to be
# called new: as long as the window, and for one of a week or more the most of a
# week. Not all of it: sessions kept or sorted by whole days start partway into
# the week before a window that ends partway through a day.
BEFORE = timedelta(days=6)
# How much of the period before the lens has to hold for more sessions than in
# it to be growth. Against seven eighths a topic as busy as ever reads a seventh
# up, less than a card, a chip or the map calls out (``changes.VOLUME_CHANGE``
# is the least of them).
WHOLE = 7 / 8


@dataclass(frozen=True)
class Seen:
    """When each topic of a lens was first seen (by id), and the lens's first
    session."""

    at: dict[str, datetime] = field(default_factory=dict)
    history: datetime | None = None

    def of(self, topic_id) -> datetime | None:
        return self.at.get(str(topic_id))

    def comparable(self, window) -> bool:
        """Whether the lens holds enough of the time before the window."""
        start, end = window
        return self.history is not None and self.history <= start - min(
            end - start, BEFORE
        )

    def new(self, topic_id, window) -> bool:
        at = self.of(topic_id)
        return at is not None and at >= window[0] and self.comparable(window)

    def tells_growth(self, compared: dict) -> bool:
        """Whether more sessions than in the compare window (``start`` and
        ``end``) are growth: the lens holds all of it but an eighth. In a
        project's first weeks it holds less, and every topic has more sessions
        than in a part. A window whose counts are set against the days it holds
        (``days_with_data``, ``analytics._held_scale``) takes most of a week
        of them."""
        start, end = compared.get("start"), compared.get("end")
        if start is None or end is None or self.history is None:
            return False
        held: timedelta = end - max(start, self.history)
        days = compared.get("days_with_data")
        span: timedelta = timedelta(days=days) if days else end - start
        return held >= WHOLE * span and (not days or held >= BEFORE)


def _first_session(project_id: str, **where):
    from tracer.models.topics import TopicAssignment

    rows = TopicAssignment.no_workspace_objects.filter(project_id=project_id, **where)
    return Subquery(rows.order_by("started_at").values("started_at")[:1])


def annotated(topics, project_id: str):
    """The Topic queryset with ``seen_at``, when each of its top-level topics
    was first seen: its own first session, or that of a topic merged into it,
    or the stored moment when that is earlier or there is none."""
    from tracer.models.topics import Topic, TopicStatus

    own = _first_session(project_id, lens=OuterRef("lens"), topic_id=OuterRef("pk"))
    merged = (
        Topic.no_workspace_objects.filter(
            merged_into_id=OuterRef("pk"), status=TopicStatus.MERGED
        )
        .annotate(taken_at=Least(F("first_seen_at"), own))
        .order_by(F("taken_at").asc(nulls_last=True))
        .values("taken_at")[:1]
    )
    # LEAST passes over a NULL.
    return topics.annotate(seen_at=Least(F("first_seen_at"), own, Subquery(merged)))


def _sub_topics(project_id: str, lens: str, ids: list[str]) -> dict[str, datetime]:
    from tracer.models.topics import TopicHourCount

    rows = (
        TopicHourCount.objects.filter(
            project_id=project_id, lens=lens, sub_topic_id__in=ids
        )
        .order_by()
        .values("sub_topic_id")
        .annotate(first=Min("hour"))
    )
    return {str(row["sub_topic_id"]): row["first"] for row in rows}


def read(project, lens: str, topic_ids: Iterable) -> Seen:
    """``Seen`` of these topics and sub-topics of the lens."""
    from tracer.models.topics import Topic

    pid = str(getattr(project, "pk", project))
    ids = [str(topic_id) for topic_id in topic_ids]
    if not ids:
        return Seen()
    rows = (
        annotated(Topic.no_workspace_objects.filter(id__in=ids), pid)
        .annotate(history_at=_first_session(pid, lens=lens))
        .order_by()
        .values_list("id", "parent_id", "seen_at", "history_at")
    )
    at: dict[str, datetime] = {}
    history = None
    subs = []
    for topic_id, parent_id, seen_at, history_at in rows:
        history = history_at
        if seen_at is not None:
            at[str(topic_id)] = seen_at
        if parent_id is not None:
            subs.append(str(topic_id))
    if subs:
        for topic_id, first in _sub_topics(pid, lens, subs).items():
            at[topic_id] = min(first, at.get(topic_id, first))
    return Seen(at=at, history=history)
