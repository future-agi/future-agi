"""A project's nightly run, as its pages see it.

The night (``tfc.temporal.topics.refit``) refits the groupings, adds the
topics they lack and looks for possible new ones, for a few minutes up to half
an hour and more. Every step that adds a topic changes what the kept pages rest
on. Told of each, a large project's pages were built again after every step,
each for the people who had it open, from sessions still being moved.

So while the night is under way the pages stay as they were, and what it found
appears together when it ends. Its first step that writes sets a mark
(``running``), and the last one takes it away (``end``). Every step says again
and again that the night is under way, for as long as it runs: SIGN_S after the
last word of it (the worker is gone, or the next step waits for its turn) the
pages are held no more. A night that goes on for longer than LASTS_S lets go of
them once each time that has passed: every page is built anew then, behind the
one before it, and held from there on. Followed all the time, new sessions had
the pages built every minute, from hours the night had just changed.

Until the night is ended:

- the taxonomy versions a copy is kept under are the ones the night began with
  (``mark_of``), and what it moved is told at its end (``note_moved``): a page's
  last build is found all through it, also once nothing holds it;
- a topic the night makes is out of sight (OUT_OF_SIGHT), and a session it
  sorts waits (``place``): its row names no topic, which is Other for every
  read there is, whatever it counts, names or links, and where it goes is noted
  as its subtopic. So no read has to know of the night: one that shows a
  subtopic comes to it by its topic. A page nobody had kept is built then, and
  shows the topics the others show, with their counts but for the sessions read
  since the night began. What sorts sessions does know of it: a session that
  waits is sorted (``unsorted``), and one read meanwhile waits too
  (``store.assign``).

And while it holds the pages (``Standing``):

- the newest read a copy is kept under is the one the night began with, or let
  go of the pages with last (``newest_read``);
- a copy that is found is kept until the night lets go of it at the latest
  (``keep_on``), and no other is built in its place (``analytics.serve_last``,
  ``analytics.shared_read``). Every copy says when it was read, and how long it
  was held changes nothing of that: once nothing holds it, one that outlived
  its own time is gone too (``left_over``).

What a person does (a rename, a merge, a new grouping, the settings) moves the
stamps as it ever does, and everybody sees it at once. Removing a session
moves none: it is noted (``note_removed``), and nothing read before is held any
more. It goes when it would have on any other day, and is shown to nobody for
longer than ``freshness`` allows (``Standing``).

These are the pages of one project. All projects is of many, whose settings,
first sorts and new sessions go on: it is built as ever, and only the row of a
project in its night stays as it was, as the reads it is made of are kept
(``org_overview``).

The last step puts the night's topics in sight in one write, then moves the
sessions that wait to the topics they go to, some thousands at a time
(``settle``). The pages say meanwhile that the next ones are on their way
(ENDING), as one built then has some of them. Then ``end`` tells them. The pages
from before it answer until the ones after it are built, as after a new batch of
reads (``shown``). A night that never got there is ended by the sweep, or by the
next step or run that comes (``left_behind``).
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
from django.core.cache import cache
from django.db.models import Max, Q

from tracer.services.topics import freshness

logger = structlog.get_logger(__name__)

MARK_PREFIX = "topics-night:v2"
# The most a night holds a page as it is: one that goes on for longer lets go of
# them all once every so long, and holds the ones built then (``Standing``).
LASTS_S = 45 * 60
# That the night is under way: said every RENEW_S by the step that runs, and
# good for SIGN_S. The mark stands for MARKED_S after the last word of it.
# ENDING is said by the last step while it moves the sessions that wait
# (``settle``): the pages it holds are about to be behind, and say so.
RUNNING = "running"
ENDING = "ending"
SIGN_PREFIX = "topics-night-sign:v1"
SIGN_S = 5 * 60
RENEW_S = 60
MARKED_S = 2 * 3600
# The newest read there was when it let go of the pages (``newest_read``).
TURN_PREFIX = "topics-night-turn:v1"
# That the night moved sessions, until its end tells it (``note_moved``).
MOVED_PREFIX = "topics-night-moved:v1"
MOVED_KEPT_S = 24 * 3600
# When the last night was over, for as long as a page it held may be shown.
OVER_PREFIX = "topics-night-over:v1"
# What the pages were kept under before the last night that changed them ended
# (``shown``): for as long as their stamps may stay the same.
ENDED_PREFIX = "topics-night-ended:v1"
ENDED_KEPT_S = 30 * 24 * 3600
# On ``Topic.origin_ref`` of a topic made by a night that has not ended, and,
# of one that only stands for a topic there was, for the sessions that wait to
# go there, which one ("topic id:subtopic id", ``place``). REMOVED goes when it
# comes in sight, KEY at the end. How many sessions are moved at once.
KEY = "night"
REMOVED = "removed"
OUT_OF_SIGHT = {REMOVED: True, KEY: True}
INTO = "into"
SETTLED_AT_ONCE = 5000
# How long the sweep waits for a project, or a row in it, that another holds.
SWEEP_WAITS = "5s"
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


def _sign_key(project) -> str:
    return f"{SIGN_PREFIX}:{_pid(project)}"


def _moved_key(project) -> str:
    return f"{MOVED_PREFIX}:{_pid(project)}"


def _over_key(project) -> str:
    return f"{OVER_PREFIX}:{_pid(project)}"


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
@contextmanager
def running(project, seconds: float | None = None) -> Iterator[None]:
    """A step of the night, while it runs: the night has begun, and is said to
    be under way every RENEW_S until the step is done, or until the ``seconds``
    it may take are over."""
    begin(project)
    with going_on(project, seconds=seconds):
        yield


@contextmanager
def going_on(
    project, how: str = RUNNING, seconds: float | None = None
) -> Iterator[None]:
    """Says every RENEW_S that the night is under way, from a thread of its
    own, which goes with the process: nobody says it for a worker that is
    gone. Nor for a step that hangs: ``seconds`` after it began nothing waits
    for it any more."""
    over = threading.Event()
    until = None if seconds is None else time.monotonic() + seconds

    def say() -> None:
        while not over.wait(RENEW_S):
            if until is not None and time.monotonic() >= until:
                return
            _say_going_on(project, how)

    threading.Thread(target=say, name="topics-night", daemon=True).start()
    try:
        yield
    finally:
        over.set()


@contextmanager
def ending(project, seconds: float | None = None) -> Iterator[None]:
    """The last step of the night, while it runs (``running``): ENDING when it
    has something to show."""
    how = ENDING if _found_any(project) else RUNNING
    _say_going_on(project, how)
    with going_on(project, how, seconds):
        yield


def _found_any(project) -> bool:
    from tracer.models.topics import Topic

    made = Topic.no_workspace_objects.filter(project=project, origin_ref__has_key=KEY)
    return bool(_cache_call("get", _moved_key(project))) or bool(made.exists())


def _say_going_on(project, how: str = RUNNING) -> None:
    """Of a night whose mark stands: one that was ended meanwhile stays so."""
    if _cache_call("touch", _mark_key(project), MARKED_S):
        _cache_call("set", _sign_key(project), how, SIGN_S)


def begin(project) -> None:
    """A step of the project's night begins. The first one marks the night; for
    those after it, and one that is tried again, the mark stays as it is."""
    from tracer.models.topics import TopicTaxonomyVersion
    from tracer.services.topics import analytics

    # First: a mark without it is one that a night left behind.
    _cache_call("set", _sign_key(project), RUNNING, SIGN_S)
    if mark_of(project) is not None:
        _say_going_on(project)
        return
    versions = (
        TopicTaxonomyVersion.all_objects.filter(project=project)
        .order_by()
        .values_list("lens")
        .annotate(latest=Max("version"))
    )
    read = analytics._latest_read(project)
    # Plain values only, here and in what the end leaves (``end``): the cache
    # signs anything else, and the workers write what every server reads. It is
    # never changed: written again, it could stand after the night was ended.
    mark = {
        "began": time.time(),
        "read": None if read is None else read.isoformat(),
        "versions": dict(versions),
    }
    _cache_call("add", _mark_key(project), mark, MARKED_S)


def mark_of(project) -> dict | None:
    """The mark of the project's night until that is ended, whether it is still
    under way or was left behind: when it ``began``, the newest ``read``
    (``newest_read``) and the taxonomy ``versions`` then."""
    mark = _cache_call("get", _mark_key(project))
    return mark if isinstance(mark, dict) else None


def _turn(mark: dict) -> int:
    """How many times the night has let go of the pages, once every LASTS_S."""
    return max(0, int((time.time() - mark["began"]) // LASTS_S))


def newest_read(project, read: Callable[[], datetime | None]) -> datetime | None:
    """The project's newest read (``read()``); while a night holds its pages,
    the newest there was when it began to, or let go of them last. That is kept
    as the first who asks after it finds it, and every other one is told the
    same."""
    mark, sign = _mark_and_sign([project])[_pid(project)]
    if mark is None or not sign:
        return read()
    turn, said = _turn(mark), mark["read"]
    if turn:
        key = f"{TURN_PREFIX}:{_pid(project)}:{mark['began']}:{turn}"
        kept = _cache_call("get", key)
        if kept is None:
            newest = read()
            kept = ["" if newest is None else newest.isoformat()]
            if not _cache_call("add", key, kept, LASTS_S):
                kept = _cache_call("get", key) or kept
        said = kept[0]
    return datetime.fromisoformat(said) if said else None


def _mark_and_sign(projects) -> dict[str, tuple[dict | None, bool]]:
    """{project id: (the mark of its night, whether that is under way)}."""
    keys = {_pid(one): (_mark_key(one), _sign_key(one)) for one in projects}
    found = _cache_call("get_many", [key for pair in keys.values() for key in pair])
    return {
        pid: ((found or {}).get(mark), (found or {}).get(sign) is not None)
        for pid, (mark, sign) in keys.items()
    }


def note_moved(project) -> None:
    """``analytics.note_moved`` for what the night itself moved: said at its
    end, or at once without a night."""
    from tracer.services.topics import analytics

    if mark_of(project) is None:
        analytics.note_moved(project)
    else:
        _cache_call("set", _moved_key(project), True, MOVED_KEPT_S)


# ─── What the pages keep ─────────────────────────────────────────────────────
@dataclass(frozen=True)
class Standing:
    """How a project's pages stand to its nightly runs at one moment
    (``standing``). ``left``: for how many more seconds one holds them, 0 for
    not at all. ``turned``: when it let go of them last, once every LASTS_S, 0
    for not yet. ``ending``: whether it is about to end. ``lately``: whether
    one holds them or did until just now. ``since``: a page built before that
    is behind: the last end of a night (``last_end``), or ``turned``.
    ``removed``: when sessions of the project were removed lately."""

    left: int = 0
    turned: float = 0.0
    ending: bool = False
    lately: bool = False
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
        """Whether a night holds a copy of what was read at ``read_at`` as it
        is. Not one from before it let go of them last, nor once a session was
        removed since: that goes as on any other day."""
        if not self.left or (read_at or 0.0) < self.turned:
            return False
        return self.removal_after(read_at) is None

    def shows(self, read_at: float) -> bool:
        """Whether a page read at ``read_at`` may be shown while the next is
        built: for MAX_AGE_S, and longer by the time a night holds a page while
        one does and just after, however that came to stop: nobody waits for
        the next then either. But no longer than MAX_AGE_S after a session was
        removed that may be in it."""
        old = time.time() - read_at
        if old <= freshness.MAX_AGE_S:
            return True
        if self.shows_removed(read_at):
            return False
        return self.lately and old <= LASTS_S + freshness.MAX_AGE_S

    def shows_removed(self, read_at: float) -> bool:
        """Whether a session removed more than MAX_AGE_S ago may be in what was
        read at ``read_at``: nothing kept is shown then."""
        removal = self.removal_after(read_at)
        return removal is not None and time.time() - removal > freshness.MAX_AGE_S


def standing(project) -> Standing:
    if project is None:
        return Standing()
    named = (_mark_key, _sign_key, _over_key, _ended_key, _removed_key)
    keys = [name(project) for name in named]
    found = _cache_call("get_many", keys) or {}
    mark, sign, over, ended, removed = (found.get(key) for key in keys)
    left, turned = 0, 0.0
    if mark is not None and sign is not None:
        turn = _turn(mark)
        began = mark["began"] + turn * LASTS_S
        left = max(1, int(began + LASTS_S - time.time()))
        turned = began if turn else 0.0
    last = float(ended["at"]) if isinstance(ended, dict) else 0.0
    return Standing(
        left=left,
        turned=turned,
        ending=mark is not None and sign == ENDING,
        lately=mark is not None or over is not None,
        since=max(last, turned),
        removed=tuple(removed or ()),
    )


def holds(project) -> int:
    """For how many more seconds the project's night holds its pages; 0 for
    not at all."""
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
    ``read_at``, as it is. It is then kept until the night lets go of it at the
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


def began_at(project) -> datetime | None:
    """When the project's night began that is not over (``mark_of``)."""
    mark = mark_of(project)
    return None if mark is None else datetime.fromtimestamp(mark["began"], UTC)


def from_before(project, items):
    """Those of the project's suggestions ``items`` (a queryset) that a night
    under way did not make."""
    began = began_at(project)
    return items if began is None else items.filter(created_at__lt=began)


def is_tonights(topic) -> bool:
    """Whether a night that has not ended made the topic."""
    ref = getattr(topic, "origin_ref", None)
    return isinstance(ref, dict) and bool(ref.get(KEY))


def sorted_into(topic: str = "") -> Q:
    """The topics sessions are sorted into: the open ones, and those of a
    night under way. ``topic`` is the way to them ("topic__")."""
    ref = f"{topic}origin_ref"
    return Q(**{f"{topic}status__in": OPEN_STATUSES}) | (
        Q(**{f"{ref}__has_keys": [KEY, REMOVED]}) & ~Q(**{f"{ref}__has_key": INTO})
    )


def is_sorted_into(topic) -> bool:
    """``sorted_into`` for one topic."""
    if topic.deleted or goes_to(topic) is not None:
        return False
    hidden = is_tonights(topic) and bool(topic.origin_ref.get(REMOVED))
    return topic.status in OPEN_STATUSES or hidden


# ─── The sessions it sorts ───────────────────────────────────────────────────
def spot(topic_id, sub_id=None) -> tuple[str | None, str | None]:
    """The ``(topic id, subtopic id)`` to write for a session that goes to the
    topic, and in it to the subtopic: these. While the night that made the
    topic has not ended, the session waits: no topic, and as its subtopic the
    one it goes to. Asked for while the project is held
    (``store.lock_project``), as its end finds the sessions that wait."""
    from tracer.models.topics import Topic

    topic_id, sub_id = (str(one) if one else None for one in (topic_id, sub_id))
    asked = [one for one in (topic_id, sub_id) if one]
    if topic_id is None:
        return None, sub_id
    if Topic._base_manager.filter(pk__in=asked, origin_ref__has_key=KEY).exists():
        return None, sub_id or topic_id
    return topic_id, sub_id


def place(project, lens: str, topic_id, sub_id=None) -> tuple[str | None, str | None]:
    """``spot`` for the sessions the night itself sorts. Those that go to a
    topic there was wait as well, at one that stands for it, for its end to
    move them (``settle``): put there at once, they were in the counts of every
    page built since and not of those kept from before. Without a night, that
    is the topic itself."""
    from tracer.models.topics import Topic, TopicStatus

    goal_id, goal_sub = spot(topic_id, sub_id)
    if goal_id is None or mark_of(project) is None:
        return goal_id, goal_sub
    topics = Topic.no_workspace_objects.filter(project=project, lens=lens)
    goal = topics.filter(pk=goal_id).first()
    if goal is None:
        return goal_id, goal_sub
    into = f"{goal_id}:{goal_sub or ''}"
    waiting = topics.filter(origin_ref__into=into).first()
    if waiting is None:
        waiting = Topic.no_workspace_objects.create(
            project_id=_pid(project),
            lens=lens,
            name=goal.name,
            status=TopicStatus.HIDDEN,
            origin_ref={**OUT_OF_SIGHT, INTO: into},
        )
    return None, str(waiting.pk)


def goes_to(topic) -> tuple[str, str | None] | None:
    """The topic and subtopic that ``topic`` stands for, for the sessions that
    wait to go there (``place``); None for any other topic."""
    ref = getattr(topic, "origin_ref", None)
    into = ref.get(INTO) if isinstance(ref, dict) else None
    if not into:
        return None
    topic_id, _, sub_id = str(into).partition(":")
    return topic_id, sub_id or None


def homes(waits_at) -> dict[str, tuple[str, str | None]]:
    """``{id: (topic id, subtopic id)}``: where the sessions go that wait at
    each of the topics ``waits_at`` (ids: the subtopics of rows that name no
    topic). One that no session waits at is left out."""
    from tracer.models.topics import Topic

    ids = {str(one) for one in waits_at if one}
    if not ids:
        return {}
    found = Topic._base_manager.filter(pk__in=ids, origin_ref__has_key=KEY)
    return {str(topic.pk): _home(topic) for topic in found}


def _home(topic) -> tuple[str, str | None]:
    into = goes_to(topic)
    if into is not None:
        return into
    if topic.parent_id:
        return str(topic.parent_id), str(topic.pk)
    return str(topic.pk), None


def unsorted(project, lens: str) -> Q:
    """The rows of the lens's sessions that are in no topic and wait for none,
    for what sorts them: every other read counts one that waits as Other."""
    from tracer.models.topics import Topic

    tonights = Topic.no_workspace_objects.filter(
        project=project, lens=lens, origin_ref__has_key=KEY
    )
    waits_at = list(tonights.values_list("pk", flat=True))
    none = Q(topic__isnull=True)
    return none & ~Q(sub_topic_id__in=waits_at) if waits_at else none


def waiting_for(project, lens: str, topic_id) -> list[str]:
    """The ids of the topics that stand for the topic, or for a subtopic of it,
    for the sessions that wait to go there (``place``)."""
    from tracer.models.topics import Topic

    rows = Topic.no_workspace_objects.filter(
        project=project, lens=lens, origin_ref__into__startswith=f"{topic_id}:"
    )
    return [str(pk) for pk in rows.values_list("pk", flat=True)]


class UnderWay(Exception):
    """Somebody says again that the night is under way that was to be ended for
    a run that died: a step of it had waited for its turn, or begins it anew."""


@contextmanager
def _held(project, dead: bool = False) -> Iterator[None]:
    """The project, held for one transaction of its night's end. ``dead``: only
    while nobody says that the night is under way (UnderWay else), and not after
    a wait of more than SWEEP_WAITS (OperationalError else)."""
    from django.db import connection, transaction

    from tracer.services.topics import store

    with transaction.atomic():
        if dead:
            with connection.cursor() as cursor:
                cursor.execute(f"SET LOCAL lock_timeout = '{SWEEP_WAITS}'")
        store.lock_project(project)
        if dead and not left_behind([_pid(project)]):
            raise UnderWay
        yield


def end_dead(project, seconds: float) -> None:
    """Ends the night of a run that died (``left_behind``), for the sweep: what
    is left to move after ``seconds`` is for its next pass. A step that begins
    meanwhile has the night to itself (UnderWay)."""
    if settle(project, seconds, dead=True):
        end(project, dead=True)


def settle(project, seconds: float | None = None, *, dead: bool = False) -> bool:
    """Puts the night's topics in sight, then moves the sessions that wait
    (``spot``) to the topics they go to, SETTLED_AT_ONCE in a transaction, so
    that nobody waits long for the project. Whether none is left: not once
    ``seconds`` have passed. Begun again, it goes on where it stopped."""
    until = None if seconds is None else time.monotonic() + seconds

    def late() -> bool:
        return until is not None and time.monotonic() >= until

    waiting = list(_waiting(project))
    # First: while its sessions come, a page names the topic they are in.
    if not late() and any(_is_hidden(one) for one in waiting):
        with _held(project, dead):
            _show(project)
    for one in waiting:
        after, moved = None, 1
        while moved:
            if late():
                return False
            with _held(project, dead):
                after, moved = _move_on(one, after)
    return True


def _is_hidden(topic) -> bool:
    """Whether the night made the topic and has not shown it yet (``_show``)."""
    return goes_to(topic) is None and bool(topic.origin_ref.get(REMOVED))


def _show(project) -> None:
    """The topics the night made come in sight, in one write. They are new from
    now on, for what tells people of the topics made since it last looked
    (``alerts``): it may have looked while they were out of sight."""
    from django.utils import timezone

    from tracer.models.topics import TopicStatus

    hidden = _waiting(project).filter(origin_ref__has_key=REMOVED)
    now = timezone.now()
    hidden.exclude(origin_ref__has_key=INTO).update(
        status=TopicStatus.ACTIVE,
        origin_ref=_without(REMOVED),
        created_at=now,
        updated_at=now,
    )


def _without(key: str):
    """``origin_ref`` without ``key``, for an update: whatever else a person's
    change put there stays."""
    from django.db.models import JSONField
    from django.db.models.expressions import RawSQL

    return RawSQL('"origin_ref" - %s::text', (key,), output_field=JSONField())


def _waiting(project):
    """The topics that sessions wait at: those the night made, and those that
    stand for one there was (``place``)."""
    from tracer.models.topics import Topic

    rows = Topic.no_workspace_objects.filter(project=project, origin_ref__has_key=KEY)
    return rows.order_by("lens", "pk")


def _move_on(waiting, after: datetime | None) -> tuple[datetime | None, int]:
    """Moves the next SETTLED_AT_ONCE of the sessions that wait there, those
    that began ``after`` the ones moved before: when the last of them began,
    and how many."""
    from django.utils import timezone

    from tracer.models.topics import TopicAssignment

    # Those of removed sessions too: they name the topic, which may be to go.
    rows = TopicAssignment._base_manager.filter(
        project_id=waiting.project_id,
        lens=waiting.lens,
        topic__isnull=True,
        sub_topic_id=waiting.pk,
    )
    left = rows if after is None else rows.filter(started_at__gte=after)
    found = list(
        left.order_by("started_at").values_list("pk", "started_at")[:SETTLED_AT_ONCE]
    )
    if not found:
        return after, 0
    topic_id, sub_id = _goal(waiting)
    rows.filter(pk__in=[pk for pk, _ in found]).update(
        topic_id=topic_id, sub_topic_id=sub_id, updated_at=timezone.now()
    )
    return found[-1][1], len(found)


def _goal(waiting) -> tuple[Any, Any]:
    """Where the sessions that wait there go now: the topic they fit, also when
    a person merged it into another since, as the merge does not move those it
    has either: undoing it brings them back with the topic. Other, to be sorted
    again, when they closed or split it meanwhile, as one sorted now would be."""
    from tracer.models.topics import Topic
    from tracer.services.topics import store

    into = goes_to(waiting)
    if into is None:
        return _home(waiting)
    asked = [one for one in into if one]
    found = {str(topic.pk): topic for topic in Topic._base_manager.filter(pk__in=asked)}
    topic, sub = found.get(into[0]), found.get(into[1] or "")
    if topic is None:
        return None, None
    live = store.resolve_topic(topic)
    if not is_sorted_into(live) or "split_into" in (live.origin_ref or {}):
        return None, None
    kept = sub is not None and sub.parent_id == topic.pk and is_sorted_into(sub)
    return topic.pk, sub.pk if sub is not None and kept else None


def left_behind(project_ids) -> list[str]:
    """Those of the projects whose night was not ended, though nobody says any
    more that it is under way: it died, or its next step waits for its turn.
    Its mark stands, or topics are out of sight."""
    from tracer.models.topics import Topic

    project_ids = [str(pid) for pid in project_ids]
    hidden = Topic.no_workspace_objects.filter(
        project_id__in=project_ids, origin_ref__has_key=KEY
    )
    found = {
        str(pid)
        for pid in hidden.order_by().values_list("project_id", flat=True).distinct()
    }
    stands = _mark_and_sign(project_ids)
    return [
        pid
        for pid, (mark, sign) in stands.items()
        if (mark is not None and not sign) or (mark is None and pid in found)
    ]


# ─── The end ─────────────────────────────────────────────────────────────────
def _lenses(project) -> list[str]:
    from tracer.models.topics import Topic, TopicTaxonomyVersion

    found = {"want", "short", "feel", "did"}
    for model in (Topic, TopicTaxonomyVersion):
        rows = model.no_workspace_objects.filter(project=project).order_by()
        found.update(rows.values_list("lens", flat=True).distinct())
    return sorted(found)


def _over(project) -> None:
    """The night is over: nothing stands of it, and the pages it held may be
    shown while the next are built (``Standing.shows``)."""
    _cache_call("set", _over_key(project), time.time(), freshness.MAX_AGE_S)
    left = [_mark_key(project), _sign_key(project), _moved_key(project)]
    _cache_call("delete_many", left)


def end(project, handoffs=(), *, dead: bool = False) -> int:
    """Ends the project's night: its topics are the project's from now on, those
    of ``handoffs`` (topic ids) are marked as expected hand-overs, the reads
    that keep copies are told what it moved, and the mark goes. Returns how
    many topics came. A night that changed nothing leaves every page as it is.
    Once is enough: a second time only what is not over yet, or not marked, is
    left to do. ``settle`` comes before it: what is still out of sight then, or
    waits, is shown and moved here, while the project is held."""
    from django.db import transaction
    from django.utils import timezone

    from tracer.models.topics import Topic, TopicConfig
    from tracer.services.topics import analytics, map_read

    topics = Topic.no_workspace_objects.filter(project=project)
    tonights = topics.filter(origin_ref__has_key=KEY)
    handing = topics.filter(pk__in=list(handoffs), expected_handoff=False)
    with _held(project, dead):
        mark = mark_of(project)
        lenses = _lenses(project)
        changed = (
            tonights.exists()
            or handing.exists()
            or bool(_cache_call("get", _moved_key(project)))
            or (
                mark is not None
                and any(
                    analytics._newest_version(project, lens)
                    != mark["versions"].get(lens, 0)
                    for lens in lenses
                )
            )
        )
        if not changed:
            _over(project)
            return 0
        kept = {lens: list(_kept_under(project, lens)) for lens in lenses}
        maps = {lens: map_read._edits(project, lens) for lens in lenses}
        _show(project)
        for one in _waiting(project):
            while _move_on(one, None)[1]:
                pass
        now = timezone.now()
        # Nothing waits there any more.
        tonights.filter(origin_ref__has_key=INTO).delete()
        count: int = tonights.update(origin_ref=_without(KEY), updated_at=now)
        handing.update(expected_handoff=True, updated_at=now)
        TopicConfig.no_workspace_objects.filter(project=project).update(updated_at=now)
        said = uuid.uuid4().hex
        before = analytics.moved_stamp([project], shown=True)
        ended = {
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
            last = {**ended, "at": time.time()}
            _cache_call("set", _ended_key(project), last, ENDED_KEPT_S)
            analytics.say_moved(project, said)
            _over(project)

        # Once the topics can be read: a page built before that is of before.
        transaction.on_commit(tell)
    logger.info("topics_night_ended", project_id=_pid(project), topics=count)
    return count


def _kept_under(project, lens: str) -> tuple[int, str]:
    """What the lens's pages are kept under now, the night still on."""
    from tracer.services.topics import analytics

    version = analytics._taxonomy_version(project, lens)
    return shown(project, lens, version, analytics.topics_stamp(project, lens))
