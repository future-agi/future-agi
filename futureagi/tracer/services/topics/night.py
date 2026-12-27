"""A project's nightly run, as its pages see it.

The night (``tfc.temporal.topics.refit``) refits the groupings, adds the
topics they lack and looks for possible new ones, for a few minutes up to half
an hour and more. Every step that adds a topic changes what the kept pages rest
on. Told of each, a large project's pages were built again after every step,
each for the people who had it open, from sessions still being moved.

So while the night is under way the pages stay as they were, and what it found
appears together when it ends. The workflow sets a mark (``begin``) and takes
it away (``end``). The mark lapses by itself after LASTS_S, so a night that
died holds no page longer than that.

While the mark stands:

- the newest read and the taxonomy versions a copy is kept under are the ones
  the night began with (``mark_of``), and what the night moved is told at its
  end (``note_moved``): a copy made before it is found all through it;
- a copy that is found is kept until the mark goes (``keep_on``), and no other
  is built in its place (``analytics.serve_last``, ``analytics.shared_read``).
  Every copy says when it was read, and how long it was held changes nothing of
  that: once the mark is gone, one that outlived its own time is gone too
  (``left_over``);
- a topic the night makes is out of sight (OUT_OF_SIGHT): hidden and removed,
  whose sessions every read counts as Other. A page nobody had kept is built
  then, and shows the topics the others show.

What a person does (a rename, a merge, a new grouping, the settings) moves the
stamps as it ever does, and everybody sees it at once. Removing a session
moves none: it is noted (``note_removed``), and nothing read before is held any
more. It goes when it would have on any other day, and is shown to nobody for
longer than ``freshness`` allows (``Standing``).

These are the pages of one project. All projects is of many, whose settings,
first sorts and new sessions go on: it is built as ever, and only the row of a
project in its night stays as it was, as the reads it is made of are kept
(``org_overview``).

``end`` puts the night's topics in sight in one write. The pages from before it
answer until the ones after it are built, as after a new batch of reads
(``shown``). Topics of a night that never got there are found by the sweep
(``left_behind``).
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
from django.core.cache import cache
from django.db.models import Max, Q

from tracer.services.topics import freshness

logger = structlog.get_logger(__name__)

MARK_PREFIX = "topics-night:v1"
# The most a night holds the pages, whatever becomes of it.
LASTS_S = 45 * 60
# What the pages were kept under before the last night that changed them ended
# (``shown``): for as long as their stamps may stay the same.
ENDED_PREFIX = "topics-night-ended:v1"
ENDED_KEPT_S = 30 * 24 * 3600
# On ``Topic.origin_ref`` of a topic made by a night that has not ended.
KEY = "night"
OUT_OF_SIGHT = {"removed": True, KEY: True}
OPEN_STATUSES = ("active", "candidate")
# Beside a copy's own key: that a night kept it on (``keep_on``).
KEPT_ON = "kept-on"
# When sessions of a project were removed lately (``note_removed``), for as
# long as a page from before may still be shown; those less than
# REMOVED_EVERY_S apart are noted as one.
REMOVED_PREFIX = "topics-removed:v1"
REMOVED_KEPT_S = 2 * LASTS_S
REMOVED_EVERY_S = 60


def _pid(project) -> str:
    return str(getattr(project, "pk", project))


def _mark_key(project) -> str:
    return f"{MARK_PREFIX}:{_pid(project)}"


def _ended_key(project) -> str:
    return f"{ENDED_PREFIX}:{_pid(project)}"


def _removed_key(project) -> str:
    return f"{REMOVED_PREFIX}:{_pid(project)}"


def _cache_call(method: str, *args) -> Any:
    try:
        return getattr(cache, method)(*args)
    except Exception:  # noqa: BLE001 - without the cache no page is kept either
        logger.warning("topics_night_cache_unavailable", method=method, exc_info=True)
        return None


# ─── The mark ────────────────────────────────────────────────────────────────
def begin(project) -> None:
    """Marks the project's night as under way. One that stands already (the
    step is tried again) stays as it is."""
    from tracer.models.topics import TopicTaxonomyVersion
    from tracer.services.topics import analytics

    versions = (
        TopicTaxonomyVersion.all_objects.filter(project=project)
        .order_by()
        .values_list("lens")
        .annotate(latest=Max("version"))
    )
    now = time.time()
    read = analytics._latest_read(project)
    # Plain values only, here and in what the end leaves (``end``): the cache
    # signs anything else, and the workers write what every server reads.
    mark: dict[str, Any] = {
        "began": now,
        "until": now + LASTS_S,
        "read": None if read is None else read.isoformat(),
        "versions": dict(versions),
        "moved": False,
        "handoffs": [],
    }
    _cache_call("add", _mark_key(project), mark, LASTS_S)


def mark_of(project) -> dict | None:
    """The mark of the project's night: when it ``began``, the newest ``read``
    (``latest_read``) and the taxonomy ``versions`` then, and what it has to
    tell at its end. None when no night is under way."""
    return _marks([project]).get(_pid(project))


def _marks(projects) -> dict[str, dict]:
    """{project id: mark} of those of the projects whose night is under way."""
    keys = {_mark_key(project): _pid(project) for project in projects}
    found = _cache_call("get_many", list(keys)) or {}
    now = time.time()
    return {
        keys[key]: mark
        for key, mark in found.items()
        if isinstance(mark, dict) and mark["until"] > now
    }


def latest_read(mark: dict) -> datetime | None:
    """The project's newest read when the night began."""
    return None if mark["read"] is None else datetime.fromisoformat(mark["read"])


def _amend(project, mark: dict, **told) -> None:
    left = int(mark["until"] - time.time())
    if left > 0:
        _cache_call("set", _mark_key(project), {**mark, **told}, left)


def note_moved(project) -> None:
    """``analytics.note_moved`` for what the night itself moved: said at its
    end while the mark stands, at once without one."""
    from tracer.services.topics import analytics

    mark = mark_of(project)
    if mark is None:
        analytics.note_moved(project)
    elif not mark["moved"]:
        _amend(project, mark, moved=True)


def note_handoff(project, topic_id) -> bool:
    """Leaves marking the topic as an expected hand-over to the night's end;
    False without a night, when the caller does it now."""
    mark = mark_of(project)
    if mark is None:
        return False
    _amend(project, mark, handoffs=[*mark["handoffs"], str(topic_id)])
    return True


# ─── What the pages keep ─────────────────────────────────────────────────────
@dataclass(frozen=True)
class Standing:
    """How a project's pages stand to its nightly runs at one moment
    (``standing``). ``left``: for how many more seconds one holds them, 0 for
    none. ``since``: a page built before that is behind (``last_end``).
    ``removed``: when sessions of the project were removed lately."""

    left: int = 0
    since: float = 0.0
    removed: tuple[float, ...] = ()

    def removal_after(self, read_at: float | None) -> float | None:
        """When a session was first removed that what was read at ``read_at``
        may still show (None: when that was is not known)."""
        for at in self.removed:
            if read_at is None or read_at < at + REMOVED_EVERY_S:
                return max(at, read_at or 0.0)
        return None

    def holds(self, read_at: float | None) -> bool:
        """Whether a night holds what was read at ``read_at`` as it is. Not
        once a session was removed since: that goes as on any other day."""
        return self.left > 0 and self.removal_after(read_at) is None

    def shows(self, read_at: float) -> bool:
        """Whether a page read at ``read_at`` may be shown while the next is
        built: for MAX_AGE_S, and longer by a night's length while one holds
        the page and just after its end; but no longer than MAX_AGE_S after a
        session was removed that may be in it."""
        now = time.time()
        if now - read_at <= freshness.MAX_AGE_S:
            return True
        removal = self.removal_after(read_at)
        if removal is not None and now - removal > freshness.MAX_AGE_S:
            return False
        held = self.left > 0 or now - self.since < freshness.MAX_AGE_S
        return held and now - read_at <= LASTS_S + freshness.MAX_AGE_S


def standing(project) -> Standing:
    if project is None:
        return Standing()
    keys = [_mark_key(project), _ended_key(project), _removed_key(project)]
    found = _cache_call("get_many", keys) or {}
    mark, ended, removed = (found.get(key) for key in keys)
    return Standing(
        left=max(0, int(mark["until"] - time.time())) if isinstance(mark, dict) else 0,
        since=float(ended["at"]) if isinstance(ended, dict) else 0.0,
        removed=tuple(removed or ()),
    )


def holds(project) -> int:
    """For how many more seconds the project's night holds its pages; 0 for
    no night."""
    return standing(project).left


def note_removed(project) -> None:
    """Sessions of the project were removed: a page or a copy from before is
    not held as it is any more (``Standing``). Said once the removal can be
    read."""
    from django.db import transaction

    def say() -> None:
        now = time.time()
        found = _cache_call("get", _removed_key(project)) or []
        times = [at for at in found if now - at < REMOVED_KEPT_S]
        if not times or now - times[-1] >= REMOVED_EVERY_S:
            _cache_call("set", _removed_key(project), [*times, now], REMOVED_KEPT_S)

    transaction.on_commit(say)


def keep_on(key: str, stands: Standing, read_at: float | None) -> bool:
    """Whether a night holds the copy under ``key``, of what was read at
    ``read_at``, as it is. It is then kept until the night may end at the
    latest, and it is noted that it was, for ``left_over``."""
    if not stands.holds(read_at):
        return False
    _cache_call("touch", key, stands.left)
    _cache_call("set", f"{key}:{KEPT_ON}", True, stands.left)
    return True


def left_over(key: str, read_at: float | None, seconds: float) -> bool:
    """Whether the copy found under ``key``, which no night holds, is there
    only because one kept it on (``keep_on``): of what was read at ``read_at``
    (None when it does not say), and kept for ``seconds`` by itself. It is
    then taken away, to be read again as it would have been by now. How long
    a night might have gone on is no reason to find it: a page built on it was
    too old to be kept, and was built again at every read until it went."""
    if read_at is not None and time.time() - read_at <= seconds:
        return False
    if not _cache_call("get", f"{key}:{KEPT_ON}"):
        return False
    _cache_call("delete_many", [key, f"{key}:{KEPT_ON}"])
    return True


def last_end(projects) -> float:
    """When a night of any of the ``projects`` last ended that had something
    to show (``time.time()``; 0 for never): a page built before that is
    behind."""
    found = _cache_call("get_many", [_ended_key(project) for project in projects])
    ends = (one["at"] for one in (found or {}).values() if isinstance(one, dict))
    return float(max(ends, default=0.0))


def shown(project, lens: str, version: int, topics: str) -> tuple[int, str]:
    """The taxonomy version and ``analytics.topics_stamp`` a page's last build
    is kept under: these, unless they are what the last night left behind.
    Then the ones from before its end, so that the pages it held are found and
    shown while the next are built. Anything a person did since makes others,
    of which there is no last build."""
    kept = _left(project, "lenses").get(lens)
    if kept is not None and kept["after"] == topics:
        before_version, before_topics = kept["shown"]
        return before_version, before_topics
    return version, topics


def _left(project, part: str) -> dict:
    """What the end of the project's last night left behind of ``part``."""
    ended = _cache_call("get", _ended_key(project))
    return ended[part] if isinstance(ended, dict) else {}


def shown_moved(project, said: str | None) -> str | None:
    """``shown`` for what ``analytics.note_moved`` said last of the project."""
    moved = _left(project, "moved")
    if said is not None and moved.get("after") == said:
        before: str | None = moved["shown"]
        return before
    return said


def shown_map(project, lens: str, edits: str) -> str | None:
    """``shown`` for the map (``map_read._edits``); None where it is not what
    the last night left behind."""
    kept = _left(project, "maps").get(lens) or {}
    before: str | None = kept.get("shown") if kept.get("after") == edits else None
    return before


# ─── Its topics ──────────────────────────────────────────────────────────────
def in_sight(topics):
    """Those of ``topics`` (a queryset) that the pages show, or could: not the
    ones of a night under way."""
    return topics.exclude(origin_ref__has_key=KEY)


def from_before(project, items):
    """Those of the project's suggestions ``items`` (a queryset) that a night
    under way did not make."""
    mark = mark_of(project)
    if mark is None:
        return items
    return items.filter(created_at__lt=datetime.fromtimestamp(mark["began"], UTC))


def is_tonights(topic) -> bool:
    """Whether a night that has not ended made the topic."""
    ref = getattr(topic, "origin_ref", None)
    return isinstance(ref, dict) and bool(ref.get(KEY))


def sorted_into(topic: str = "") -> Q:
    """The topics sessions are sorted into: the open ones, and those of a
    night under way. ``topic`` is the way to them ("topic__")."""
    return Q(**{f"{topic}status__in": OPEN_STATUSES}) | Q(
        **{f"{topic}origin_ref__has_key": KEY}
    )


def is_sorted_into(topic) -> bool:
    """``sorted_into`` for one topic."""
    return not topic.deleted and (topic.status in OPEN_STATUSES or is_tonights(topic))


def left_behind(project_ids) -> list[str]:
    """Those of the projects with topics out of sight though no night is under
    way: it died, or went on for longer than its mark."""
    from tracer.models.topics import Topic

    found = (
        Topic.no_workspace_objects.filter(
            project_id__in=list(project_ids), origin_ref__has_key=KEY
        )
        .order_by()
        .values_list("project_id", flat=True)
        .distinct()
    )
    return [str(pid) for pid in found if mark_of(pid) is None]


# ─── The end ─────────────────────────────────────────────────────────────────
def _lenses(project) -> list[str]:
    from tracer.models.topics import Topic, TopicTaxonomyVersion

    found = {"want", "short", "feel", "did"}
    for model in (Topic, TopicTaxonomyVersion):
        rows = model.no_workspace_objects.filter(project=project).order_by()
        found.update(rows.values_list("lens", flat=True).distinct())
    return sorted(found)


def end(project) -> int:
    """Ends the project's night: its topics come into sight in one write, the
    reads that keep copies are told what it moved, and the mark goes. Returns
    how many topics came. A night that changed nothing leaves every page as it
    is. Once is enough: a second time, or without a mark (it lapsed, or the
    night died), only topics still out of sight are left to do."""
    from django.db import transaction
    from django.utils import timezone

    from tracer.models.topics import Topic, TopicConfig, TopicStatus
    from tracer.services.topics import analytics, map_read, store

    mark = mark_of(project)
    made = Topic.no_workspace_objects.filter(project=project, origin_ref__has_key=KEY)
    with transaction.atomic():
        store.lock_project(project)
        lenses = _lenses(project)
        changed = made.exists() or (
            mark is not None
            and (
                mark["moved"]
                or bool(mark["handoffs"])
                or any(
                    analytics._newest_version(project, lens)
                    != mark["versions"].get(lens, 0)
                    for lens in lenses
                )
            )
        )
        if not changed:
            _cache_call("delete", _mark_key(project))
            return 0
        kept = {lens: list(_kept_under(project, lens)) for lens in lenses}
        maps = {lens: map_read._edits(project, lens) for lens in lenses}
        now = timezone.now()
        count: int = made.update(
            status=TopicStatus.ACTIVE, origin_ref={}, updated_at=now
        )
        if mark is not None and mark["handoffs"]:
            Topic.no_workspace_objects.filter(
                project=project, id__in=mark["handoffs"]
            ).update(expected_handoff=True, updated_at=now)
        TopicConfig.no_workspace_objects.filter(project=project).update(updated_at=now)
        said = uuid.uuid4().hex
        before = analytics.moved_stamp([project], shown=True)
        ended = {
            "at": time.time(),
            "lenses": {
                lens: {
                    "after": analytics.topics_stamp(project, lens),
                    "shown": kept[lens],
                }
                for lens in lenses
            },
            "maps": {
                lens: {
                    "after": map_read._edits(project, lens, held=False),
                    "shown": maps[lens],
                }
                for lens in lenses
            },
            "moved": {"after": said, "shown": before},
        }

        def tell() -> None:
            _cache_call("set", _ended_key(project), ended, ENDED_KEPT_S)
            analytics.say_moved(project, said)
            _cache_call("delete", _mark_key(project))

        # Once the topics can be read: a page built before that is of before.
        transaction.on_commit(tell)
    logger.info("topics_night_ended", project_id=_pid(project), topics=count)
    return count


def _kept_under(project, lens: str) -> tuple[int, str]:
    """What the lens's pages are kept under now, the night still on."""
    from tracer.services.topics import analytics

    version = analytics._taxonomy_version(project, lens)
    return shown(project, lens, version, analytics.topics_stamp(project, lens))
