"""The Topics overview's numbers (CONTRACT §2.2.3, E07).

- ``compare_window``: the window a change is measured against.
- ``topic_aggregates``: one grouped read of a lens's units by topic.
- ``topic_rows``: TopicRows (§2.7.0) with the measure, its change, chips and
  the 14-day sparkline.
- ``overview``: the E07 result; ``bridge_overview`` the same from a report
  run's kept units (the Phase 1 bridge).
- ``daily``: per topic, units and the measure per day over 14 days.

Every read goes through the store (``tracer.services.topics.store``), which
is imported lazily: without it these functions raise ImportError.
"""

from __future__ import annotations

import contextvars
import functools
import hashlib
import json
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from typing import Any, TypeVar, cast

import structlog
from django.core.cache import cache
from django.db.models import CharField, Count, F, Max, Min, Q, Sum, Value
from django.db.models.functions import TruncDate

from tracer.services.topics import (
    first_seen,
    freshness,
    growth,
    hour_counts,
    measures,
    night,
    pg_memory,
    stats,
)

# Kept here for the callers that read them from the analytics.
short_of_memory = pg_memory.short_of_memory
mark_degraded = freshness.mark_degraded

logger = structlog.get_logger(__name__)

_T = TypeVar("_T")

COMPARES = ("none", "prev7", "prev30")
COMPARE_LABELS = {
    "none": "None",
    "prev7": "Previous 7 days",
    "prev30": "Previous 30 days",
}
COMPARE_DAYS = {"prev7": 7, "prev30": 30}
# How a shorter window's compare says when it was ("Same day last week").
COMPARE_EARLIER = {"prev7": " last week", "prev30": ", 30 days before"}
RELEASE_PREFIX = "release:"
RELEASE_LOOKBACK = timedelta(days=30)
DAILY_DAYS = 14
# The days the window totals also count units in (``_fact_totals``): All
# projects' rolling week of bars.
TOTALS_DAYS = 7
# A copy is keyed by the newest read and the topics (``topics_stamp``), so
# its life only bounds what neither catches; the page says counts update
# about every 10 minutes.
OVERVIEW_CACHE_S = 600
OVERVIEW_CACHE_PREFIX = "topics-ov:v4"
# The grouped reads a page's reads share (``shared_read``): the Topics list
# and its change cards read the same lens over the same window, and a new
# measure, compare or order reads only what it changes. The version moves with
# the counts a kept row holds (one missing from an older copy would read as 0)
# and with what a copy is kept under.
SHARED_CACHE_PREFIX = "topics-shared:v5"
# A read that finds the same read already running waits for its copy (polling
# every SHARED_POLL_S) for as long as that read may hold its lock, and never
# starts the same one beside it: on a database that is behind, where a read
# takes minutes, every person who opened the page would add one more. A read
# whose process died holds its lock LOCK_LIFE_S at most.
SHARED_LOCK_S = 600
SHARED_WAIT_S = float(SHARED_LOCK_S)
SHARED_POLL_S = 0.05
# A page's last build (``serve_last``) is served while one read in the
# background builds the next, so nobody waits for a build of a page someone
# read lately. Never one with anything in it read more than STALE_MAX_S ago
# (``freshness``): a page nobody read for longer is built again before it is
# shown.
STALE_PREFIX = "topics-last:v3"
STALE_MAX_S = freshness.MAX_AGE_S
# A last build begun less than this long ago is the page as it is: no other is
# built for a batch read since. A page asked for again every few seconds while
# its project's sessions are read all the time would else be built all the
# time, on connections its first reads need. Nor is one that failed, or came
# back short of a part, tried again sooner (``note_tried``).
REBUILD_EVERY_S = 60
TRIED_PREFIX = "topics-tried:v1"
# What a job that moved sessions leaves for the copies kept under no lens's
# stamp (``note_moved``): longer than any copy made before the move is kept.
MOVED_PREFIX = "topics-moved:v1"
MOVED_KEPT_S = 2 * STALE_MAX_S
# One build of a page at a time: its lock is held this long at most, and a
# read that finds a build under way waits for it as long at most.
REBUILD_LOCK_S = 120
# A lock is taken for LOCK_LIFE_S and renewed every LOCK_RENEW_S while the
# read it is for goes on (``_held``). One whose process was killed is free
# again within LOCK_LIFE_S: held for the whole time a read may take, it kept
# every read of its page waiting for as long.
LOCK_LIFE_S = 15
LOCK_RENEW_S = 4
# Lets a lock go, or renews it, only while it still holds its owner's token:
# one that was held past its life may be another read's by now.
RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)
RENEW_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)
FIRST_BUILD_POLL_S = 0.2
# A build that is not to be kept (a part could not be read) is still the
# answer of the reads that waited for it: kept for them this long.
HANDOVER_S = 10
# At most this many pages are rebuilt in the background at once in one
# process, as the request threads bounded the cold builds before.
REBUILD_THREADS = 2
# A first read's independent reads run at once in this many threads, the
# caller's own among them.
PREFETCH_WORKERS = 5
# At most this many reader threads (each with its own connection) for one
# request, however deep its reads at once nest. The process's readers
# together stay within ``reader_limit()`` too, and one request may take them
# all. With a third of twelve kept for others, the slower of two cold filtered
# pages asked of one process at once took 9 to 13 s, as without (9 to 12 s: the
# database is the limit), and All projects alone about a second more.
PREFETCH_BUDGET = 16
# How long a read at once waits for its readers once it has nothing left to
# read itself. A reader still running then is left to finish (it still
# holds its place in both limits), and the caller reads what it has not got.
PREFETCH_WAIT_S = 60.0
# The process's readers when settings name no limit.
DEFAULT_READERS = 8
# Up to this many units, a filter's facts are looked up one by one
# (``_facts_of``). At 700,000 that takes as long as reading every fact (6 s
# on 3.7M), so past it Postgres picks how.
LOOKUP_MAX_UNITS = 500_000
# Up to this many units of a page's days holding a reading of its measure (a
# vote, an eval's result) are found once, and the page's reads of the measure
# look those up (``holders``).
HOLDERS_MAX_UNITS = 10_000
MAX_WHY_QUERIES = 50
OTHER_LABEL = "Other"

# Chip thresholds (CONTRACT §2.7.0 order; the numbers marked new are this
# chunk's, to tune on real data).
MAX_CHIPS = 2
CHIP_ORDER = (
    "sorting",
    "unsorted",
    "new",
    "got_worse",
    "no_tool",
    "silent_failure",
    "expected_handoff",
    "costs_most",
    "concentrated",
    "grew",
    "fewer",
    "from_reports",
    "from_review",
    "from_ask",
)
NO_TOOL_SHARE = 0.5
# The silent rule's numbers live with it (``measures.silent_on``).
SILENT_LIFT = measures.SILENT_LIFT
SILENT_POINTS = measures.SILENT_POINTS
SILENT_MAX_ERRORS = measures.SILENT_MAX_ERRORS
MIN_N = measures.MIN_N
COSTS_MOST_SHARE = 0.20  # new
REL_CHANGE = 0.12
RATE_POINTS = 0.05
ORIGIN_CHIPS = {"insights": "from_reports", "review": "from_review", "ask": "from_ask"}

SIGNAL_KEYS = measures.SIGNALS
FEELING_KEYS = measures.FEELINGS
# The feelings a user's words can show; neutral is none.
FELT = tuple(feeling for feeling in FEELING_KEYS if feeling != "neutral")
SORTS = ("sessions", "unresolved", "measure", "change", "name", "position")


class CompareError(ValueError):
    """A compare the project can't answer. ``code`` is the 400's code:
    ``unknown_release`` or ``release_out_of_range``."""

    MESSAGES = {
        "unknown_release": "That release isn't in this project.",
        "release_out_of_range": "Pick a release from the last 30 days.",
        "unknown_compare": "Compare with the previous 7 or 30 days, a release, or none.",
    }

    def __init__(self, code: str):
        self.code = code
        super().__init__(self.MESSAGES.get(code, code))


# ── Store and small helpers ─────────────────────────────────────────────────
def _store():
    from tracer.services.topics import store

    return store


def _config(project):
    from tracer.models.topics import TopicConfig

    return TopicConfig.objects.filter(project=project).first()


def _unit(config) -> str:
    return getattr(config, "unit", None) or "sessions"


def unit_label(project, config=None) -> dict:
    """{"one", "many"} for the project's unit (C2)."""
    config = config if config is not None else _config(project)
    return measures.unit_words(project, _unit(config))


def _iso(value):
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def _ratio(part, whole) -> float | None:
    return (part / whole) if whole else None


def ids_digest(unit_ids) -> str | None:
    """A short name for a set of unit ids (None: every unit). A hub filter's
    ids (``scope.UnitIds``, tens of thousands) name every copy a filtered
    read keeps, a few dozen a page: the set keeps its name, with how many
    ids it named, so they are sorted for it once."""
    if unit_ids is None:
        return None
    kept = getattr(unit_ids, "digest", None)
    if isinstance(kept, tuple) and len(kept) == 2 and kept[0] == len(unit_ids):
        return str(kept[1])
    digest = hashlib.sha1(
        "\n".join(sorted(str(u) for u in unit_ids)).encode(), usedforsecurity=False
    ).hexdigest()
    if hasattr(type(unit_ids), "digest"):
        unit_ids.digest = (len(unit_ids), digest)
    return digest


def data_stamp(read, version, topics: str) -> str:
    """What a copy of a lens's numbers rests on besides the request: the
    newest read, the taxonomy version and ``topics_stamp``. The Topics list,
    its change cards and the topic page key their copies on the same three,
    so one stamp names them all."""
    return json.dumps([_iso(read), version, topics], default=str)


def _cache_call(method: str, *args):
    try:
        return getattr(cache, method)(*args)
    except Exception:  # noqa: BLE001 - a cache outage only costs a read
        logger.warning("topics_shared_cache_unavailable", method=method, exc_info=True)
        return None


def _take(lock: str, seconds: int) -> tuple[str, bool | None]:
    """Asks for ``lock`` under a token of its own: ``(token, taken)``. False:
    another read holds it. None (the cache is down): nobody can be waited
    for."""
    token = uuid.uuid4().hex
    return token, _cache_call("add", lock, token, seconds)


def _let_go(lock: str, token: str) -> None:
    """Frees ``lock`` if it is still the one taken under ``token``."""
    client: Any = getattr(cache, "client", None)
    try:
        if hasattr(client, "get_client"):
            client.get_client(write=True).eval(
                RELEASE_LUA, 1, cache.make_key(lock), client.encode(token)
            )
        elif cache.get(lock) == token:
            cache.delete(lock)
    except Exception:  # noqa: BLE001 - it ends by itself
        logger.warning("topics_lock_not_let_go", exc_info=True)


def _renew(lock: str, token: str, seconds: int) -> None:
    """``lock`` for ``seconds`` from now, if it is still the one taken under
    ``token``."""
    client: Any = getattr(cache, "client", None)
    try:
        if hasattr(client, "get_client"):
            client.get_client(write=True).eval(
                RENEW_LUA, 1, cache.make_key(lock), client.encode(token), seconds
            )
        elif cache.get(lock) == token:
            cache.touch(lock, seconds)
    except Exception:  # noqa: BLE001 - it is renewed again, or read twice
        logger.warning("topics_lock_not_renewed", exc_info=True)


class _Keeper:
    """Renews the locks this process holds (``_held``), all in one thread,
    which runs only while there are any."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        # By (lock, token): when it is not renewed any more.
        self.held: dict[tuple[str, str], float] = {}
        self.thread: threading.Thread | None = None

    def hold(self, lock: str, token: str, seconds: int) -> None:
        with self.lock:
            self.held[lock, token] = time.monotonic() + seconds
            # A thread of the process this one was forked from is not alive.
            if self.thread is not None and self.thread.is_alive():
                return
            self.thread = threading.Thread(
                target=self._run, name="topics-locks", daemon=True
            )
            try:
                self.thread.start()
                return
            except RuntimeError:  # no thread to be had
                self.thread = None
                del self.held[lock, token]
        _renew(lock, token, seconds)

    def drop(self, lock: str, token: str) -> None:
        with self.lock:
            self.held.pop((lock, token), None)

    def _run(self) -> None:
        pause = threading.Event()
        while True:
            pause.wait(LOCK_RENEW_S)
            with self.lock:
                now = time.monotonic()
                self.held = {held: end for held, end in self.held.items() if end > now}
                if not self.held:
                    self.thread = None
                    return
                due = list(self.held)
            for lock, token in due:
                _renew(lock, token, LOCK_LIFE_S)


_keeper = _Keeper()


@contextmanager
def _held(lock: str, token: str, seconds: int):
    """Keeps ``lock``, just taken under ``token`` for LOCK_LIFE_S, while the
    body runs, ``seconds`` at most, then lets it go."""
    _keeper.hold(lock, token, seconds)
    try:
        yield
    finally:
        _keeper.drop(lock, token)
        _let_go(lock, token)


def shared_read(
    kind: str,
    project,
    lens: str,
    payload: dict,
    compute: Callable[[], _T],
    *,
    stamp: str,
) -> _T:
    """``compute()``, kept OVERVIEW_CACHE_S under the request (``payload``)
    and the lens's ``data_stamp``, so the Topics list and its change cards
    (read beside each other on one window) and a switch of measure, compare
    or order read each grouped read once. A read that finds the same read
    running waits for its copy (up to SHARED_WAIT_S) instead of reading the
    same rows again; a cache outage only costs the read. The copy says when
    the oldest of it was read, and any part it is short of
    (``mark_degraded``), for the page built from it, and is kept for the
    shorter time those leave it (``freshness``). While the project's nightly
    run is under way it is kept until that ends (``night``), so that a page
    built meanwhile has the numbers of those built before."""
    raw = json.dumps({"payload": payload, "stamp": stamp}, sort_keys=True, default=str)
    digest = hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()
    key = f"{SHARED_CACHE_PREFIX}:{kind}:{_pid_of(project)}:{lens}:{digest}"
    stands = night.standing(project)
    found = _kept_copy(key, stands)
    if found is not None:
        return cast(_T, found["value"])
    lock = f"{key}:running"
    deadline = time.monotonic() + SHARED_WAIT_S
    waited = False
    while True:
        # None (the cache is down): nobody can be waited for.
        token, taken = _take(lock, LOCK_LIFE_S)
        if taken is not False or time.monotonic() >= deadline:
            break
        found = _await_copy(key, lock, deadline, stands)
        if found is not None:
            return cast(_T, found["value"])
        # That read failed, or its process died: those that waited for it take
        # turns, one reading while the others wait for its copy.
        waited = True
    with _held(lock, token, SHARED_LOCK_S) if taken else nullcontext():
        # Another that waited may have read it before this one's turn.
        found = _kept_copy(key, stands) if waited else None
        if found is not None:
            return cast(_T, found["value"])
        with freshness.building() as made_of:
            value = compute()
        kept = made_of.entry(value=value)
        _cache_call("set", key, kept, made_of.life(OVERVIEW_CACHE_S))
        if not made_of.degraded:
            night.keep_on(key, stands, made_of.since)
    return value


def _await_copy(
    key: str, lock: str, deadline: float, stands: night.Standing
) -> dict | None:
    """The copy (``_kept_copy``) of the read that holds ``lock``, once it is
    there. None when the lock is let go without one, or at ``deadline``."""
    while time.monotonic() < deadline:
        time.sleep(SHARED_POLL_S)
        # Read before the copy: a lock seen gone was let go after its copy
        # was kept, so that copy is found below.
        reading = _cache_call("get", lock) is not None
        found = _kept_copy(key, stands)
        if found is not None or not reading:
            return found
    return None


def _kept_copy(key: str, stands: night.Standing) -> dict | None:
    """The copy ``shared_read`` kept under ``key``, or None. The read that
    finds it is as old as it is, and short of the same parts
    (``freshness.note_kept``). A whole copy that a night holds (``stands``) is
    kept until it ends, and does not age; one that none does is kept no longer
    than any other (``night.left_over``)."""
    found = _cache_call("get", key)
    if not isinstance(found, dict) or "value" not in found:
        return None
    read_at = found.get("at")
    if not found.get("degraded") and night.keep_on(key, stands, read_at):
        return found
    if night.left_over(key, read_at, OVERVIEW_CACHE_S):
        return None
    freshness.note_kept(found, OVERVIEW_CACHE_S)
    return found


def _pid_of(project) -> str:
    return str(getattr(project, "pk", project))


def last_key(kind: str, project_key, payload) -> str:
    """Where ``serve_last`` keeps a page's last build: the page's request
    (``payload``) without what only says how new its numbers are (the
    newest read), so a new batch of reads finds the build before it."""
    raw = json.dumps(payload, sort_keys=True, default=str)
    digest = hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()
    return f"{STALE_PREFIX}:{kind}:{project_key}:{digest}"


def serve_last(
    last: str | None,
    current: Callable[[], _T | None],
    build: Callable[[], tuple[_T, bool]],
    behind: Callable[[_T], _T] | None = None,
    project=None,
    since: float = 0.0,
) -> _T:
    """A page's copy (``current()``, None when there is none), else its last
    build (under ``last``, ``last_key``) while one read in the background
    builds the next, else a build now. ``build()`` reads the page, keeps its
    own copy and returns ``(value, keep)``: a build that is not to be kept
    (a part could not be read), or that is short of one
    (``mark_degraded``), is not kept as the last build either.

    So a page someone read lately never waits for a cold build: a new batch
    of reads changes its copy's key, and the reads in the meantime get the
    build before it, at most STALE_MAX_S old, until the new one is kept
    (``_rebuild_later``): marked by ``behind``, so that the page can say so
    and be asked for again. A last build begun within REBUILD_EVERY_S is
    answered as it is, unmarked, and nothing is built: a page is rebuilt that
    often at most, however fast its sessions are read, and while its rebuilds
    fail or come back short of a part (``tried_lately``), when the last build
    is answered marked. One build of a page runs at a time: a read that finds
    a build under way and no last build waits for that build
    (``_await_build``). Inside a transaction (a test, a write), whose rows
    another connection could not see, or where no thread can read, the page is
    built here at once, as it was before; the reads that find it being built
    so get the last build, marked, and so does the one that built it when it
    came back short.

    A read ahead (``freshness.fresh``) is not answered with a build before
    it: it leaves this read's own copy in the cache, building it here once a
    build under way is done, unless that build was of the same copy.

    While the nightly run of the ``project`` the page is of is under way
    (``night``), its last build is the page as it is, for a read ahead too: it
    is answered unmarked, however long the night takes, and nothing is built.
    A page without one is built here, once. While the night moves its sessions
    at the end both are marked by ``behind``, though nothing is built yet. After
    it a last build from before is behind, and the next is read in the
    background as ever.
    So is one begun before ``since``, for a page of many projects: no night
    holds that (``org_overview``)."""
    from django.db import connection

    found = current()
    if found is not None:
        return marked_while_ending(project, found, behind)
    if last is None or connection.in_atomic_block:
        with freshness.building():
            return build()[0]
    lock = f"{last}:building"
    stands = night.standing(project)
    since = max(since, stands.since)
    kept = _last_build(last, stands)
    began = 0.0 if kept is None else float(kept.get("began") or 0)
    # While the night ends, what it moved is in a page in part, or not yet.
    ending = behind if behind is not None and stands.ending else None
    held = stands.left > 0 and began > since
    if kept is not None and held and stands.removal_after(kept["at"]) is None:
        # Until the night ends, and then while the next is built.
        _cache_call("touch", last, stands.left + STALE_MAX_S)
        page = cast(_T, kept["value"])
        return page if ending is None else ending(page)
    fresh = freshness.wanted()
    if fresh:
        kept = None
    if kept is not None:
        if began > since and time.time() - began < REBUILD_EVERY_S:
            return _shown(kept)
        if tried_lately(last) or _rebuild_later(
            lock, lambda: build_and_keep(last, build, stands.left)
        ):
            return _shown(kept, behind)
    # Every read of the page waits on one build, whatever each one's own
    # copy is keyed by: the newest read moves while a page builds, and reads
    # that waited for a copy of their own each built the page again.
    deadline = time.monotonic() + REBUILD_LOCK_S
    while True:
        # False: another read is building it. None (the cache is down):
        # nobody can be waited for, so build at once.
        token, mine = _take(lock, LOCK_LIFE_S)
        if mine is not False or time.monotonic() >= deadline:
            break
        if fresh:
            _await_release(lock, deadline)
            found = current()
            if found is not None:
                return found
            continue
        if kept is not None:
            # Another read builds it here and now, as no thread can: the build
            # before it meanwhile, as beside one in the background.
            return _shown(kept, behind)
        made = _await_build(last, lock, deadline)
        if made is not None:
            return _shown(made)
        # That build failed, or its process died (its lock is then free within
        # LOCK_LIFE_S): the reads that waited for it take turns, one building
        # while the others wait for it.
    with _held(lock, token, REBUILD_LOCK_S) if mine else nullcontext():
        value, whole = _build_now(last, build, stands.left)
    kept = None if whole or kept is None else _last_build(last, stands)
    if kept is not None:
        return _shown(kept, behind)
    return value if ending is None else ending(value)


def marked_while_ending(project, page: _T, behind: Callable[[_T], _T] | None) -> _T:
    """A page's own copy, marked by ``behind`` while the project's nightly run
    moves its sessions (``night.ENDING``), as its last build is."""
    if behind is None or not night.standing(project).ending:
        return page
    return behind(page)


def _shown(kept: dict, behind: Callable[[_T], _T] | None = None) -> _T:
    """The page of a build kept before, marked by ``behind`` when there is to
    be a newer one (``serve_last``)."""
    freshness.note_kept(kept, STALE_MAX_S)
    value = cast(_T, kept["value"])
    return value if behind is None else behind(value)


def refreshing(page: dict) -> dict:
    """``page``, answered with its last build while the next is built
    (``serve_last``'s ``behind``): it says so, and its reader asks again."""
    return {**page, "refreshing": True}


def refreshing_result(kept: dict) -> dict:
    """``refreshing`` for a page kept as ``{"result": page, ...}``."""
    return {**kept, "result": refreshing(kept["result"])}


def _last_build(last: str, stands: night.Standing | None = None) -> dict | None:
    """The page's last build (``{"value", "at"}``) while it may be served:
    ``at`` is when the oldest of it was read, at most STALE_MAX_S ago, or
    longer as the page ``stands`` to a nightly run (``Standing.shows``)."""
    kept = _cache_call("get", last)
    if not isinstance(kept, dict) or "value" not in kept or not kept.get("at"):
        return None
    return kept if (stands or night.Standing()).shows(float(kept["at"])) else None


def _await_build(last: str, lock: str, deadline: float) -> dict | None:
    """The build another read has under way (``lock``), once it is done: the
    page's last build, or one handed over because it is not to be kept
    (``build_and_keep``). None when it failed, or at ``deadline``."""
    while time.monotonic() < deadline:
        # Read before the builds: a lock seen gone was let go after its
        # build was kept, so that build is found below.
        held = _cache_call("get", lock) is not None
        kept = _last_build(last)
        if kept is None:
            handed = _cache_call("get", f"{last}:handed")
            kept = handed if isinstance(handed, dict) and "value" in handed else None
        if kept is not None or not held:
            return kept
        time.sleep(FIRST_BUILD_POLL_S)
    return None


def _await_release(lock: str, deadline: float) -> None:
    """Waits until the build another read has under way (``lock``) is done,
    or until ``deadline``."""
    while time.monotonic() < deadline and _cache_call("get", lock) is not None:
        time.sleep(FIRST_BUILD_POLL_S)


def build_and_keep(
    last: str, build: Callable[[], tuple[_T, bool]], held: int = 0
) -> _T:
    """``build()`` now, kept as the page's last build (``serve_last``) for
    as long as the oldest of what it read may be shown, or through a night that
    holds the page for ``held`` more seconds. One short of a part another read
    may find (``mark_degraded``) never takes the last build's place: it is only
    handed to the reads waiting for it. It says when it was begun too: the
    oldest of what it read may be a copy read long before."""
    return _build_now(last, build, held)[0]


def _build_now(
    last: str, build: Callable[[], tuple[_T, bool]], held: int = 0
) -> tuple[_T, bool]:
    """``build_and_keep``, and whether the build was kept: that one was not,
    or failed, is noted (``note_tried``). ``held`` is for how many more
    seconds a night holds the page (``serve_last``)."""
    began = time.time()
    try:
        with freshness.building() as made_of:
            value, keep = build()
    except Exception:
        note_tried(last)
        raise
    whole = keep and not made_of.degraded
    made = made_of.entry(value=value, began=began)
    if whole:
        left = freshness.left(made_of.since)
        _cache_call("set", last, made, held + STALE_MAX_S if held else left)
    else:
        _cache_call("set", f"{last}:handed", made, HANDOVER_S)
        note_tried(last)
    return value, whole


def note_tried(page: str) -> None:
    """A build of ``page`` (the key its builds are kept under) failed just
    now, or came back short of a part. Its reads are answered with the build
    before it meanwhile, and none of them begins another for REBUILD_EVERY_S
    (``tried_lately``): asked for again every few seconds, the page was else
    built without a pause for as long as a part of it could not be read."""
    _cache_call("set", f"{TRIED_PREFIX}:{page}", time.time(), REBUILD_EVERY_S)


def tried_lately(page: str) -> bool:
    """Whether a build of ``page`` failed, or came back short, less than
    REBUILD_EVERY_S ago (``note_tried``)."""
    at = _cache_call("get", f"{TRIED_PREFIX}:{page}")
    return isinstance(at, int | float) and time.time() - at < REBUILD_EVERY_S


def short_of_last(last: str | None, project=None) -> bool:
    """Whether the build under way is short of a part (``mark_degraded``)
    while the page's last build, which never is, may still be shown: for longer
    after a nightly run of the ``project`` the page is of (``serve_last``). It
    is then not kept as the page's own copy either: that is found before the
    last build, and every read would lose the part."""
    if last is None or not freshness.short():
        return False
    return _last_build(last, night.standing(project)) is not None


def _rebuild_later(lock: str, rebuild: Callable[[], object]) -> bool:
    """``rebuild()`` in a thread of its own (the request's context, its own
    connection and read budget). True when the last build may be served:
    a rebuild of the page is under way (``lock``), was started now, or is
    held back because the process already runs REBUILD_THREADS or has no
    reader connection free now (the page's next read tries again, and past
    STALE_MAX_S the page is built before it is shown). False when no thread
    can read at all (``reader_limit()`` 0, or no thread to be had): the
    caller builds the page itself, as it did before."""
    if reader_limit() < 1:
        return False
    token, taken = _take(lock, LOCK_LIFE_S)
    if taken is False:
        return True
    readers = _readers()
    if not _rebuilds.take(1):
        _let_go(lock, token)
        logger.info("topics_rebuild_deferred", lock=lock, short_of="rebuilds")
        return True
    if not readers.take(1):
        _rebuilds.give(1)
        _let_go(lock, token)
        logger.info("topics_rebuild_deferred", lock=lock, short_of="readers")
        return True

    def run() -> None:
        from django.db import connections

        # Its own budget of readers, not the request's that started it, and no
        # part of the page or the read ahead (``beside``) it was started in:
        # those end without it.
        _prefetch_slots.set(None)
        _body_over.set(None)
        with _held(lock, token, REBUILD_LOCK_S):
            try:
                with pg_memory.parallel_fallback(), freshness.apart():
                    rebuild()
            except Exception:  # noqa: BLE001 - the next read builds it again
                logger.warning("topics_rebuild_failed", exc_info=True)
            finally:
                try:
                    connections.close_all()
                finally:
                    readers.give(1)
                    _rebuilds.give(1)

    context = contextvars.copy_context()
    thread = threading.Thread(
        target=context.run, args=(run,), name="topics-rebuild", daemon=True
    )
    try:
        thread.start()
    except RuntimeError:  # no thread to be had: the caller builds it
        logger.warning("topics_rebuild_unstarted", exc_info=True)
        readers.give(1)
        _rebuilds.give(1)
        _let_go(lock, token)
        return False
    return True


def prefetch(calls, *, workers: int | None = None) -> None:
    """Runs independent shared reads (``shared_read``) at once, so a first
    read waits for the slowest of them rather than for their sum; the reads
    that follow find their copies. The caller reads too, beside at most
    ``workers`` (PREFETCH_WORKERS) - 1 readers. Each reader is a thread with
    the request's context and its own database connection, which it closes
    once it has nothing left to read.

    Two limits bound those extra connections, and taking one never waits:

    - one request's readers, however deep its reads at once nest
      (PREFETCH_BUDGET);
    - the whole process's, across every request (``reader_limit()``).

    A read that finds neither left reads its parts here, one after another,
    as it does inside a transaction (a test, a write), where another
    connection could not see its rows. The caller waits for its readers at
    most PREFETCH_WAIT_S. A read that fails is only logged: the caller reads
    it again by itself. Inside a read ahead (``beside``) whose body is over,
    the calls not started are left out and it raises ReadNotNeeded, so the
    caller does not read those again either."""
    from django.db import connection

    calls = list(calls)
    if connection.in_atomic_block or len(calls) < 2:
        for call in calls:
            _guarded(call)
    else:
        with _request_budget() as budget:
            _read_at_once(calls, budget, workers or PREFETCH_WORKERS)
    still_needed()


class ReadNotNeeded(BaseException):
    """What a read ahead (``beside``) ends with once its body is over: the
    page was answered, or its filter refused, and has no use for the rest. No
    error of a read's own, so not an Exception: a part's ``except Exception``
    is not to keep, or log, an answer without it. Only ``_guarded`` catches
    it, in the reader the call runs in."""


def still_needed() -> None:
    """Raises ReadNotNeeded in a reader of ``beside``'s whose body is over:
    called before a read that ``prefetch`` does not start."""
    if _is_over():
        raise ReadNotNeeded


def _is_over() -> bool:
    over = _body_over.get()
    return over is not None and over.is_set()


@contextmanager
def beside(*calls):
    """Runs each of ``calls`` in a reader of its own while the body runs, for
    the body's reads to find or wait for its copies (``shared_read``, the
    ids a filter keeps). The body runs once, here, whatever the readers do:
    it never runs one of ``calls`` itself nor waits for one to end, so a
    filter refused in it is refused at once.

    A call runs only where both limits (``prefetch``) leave a reader free
    now; without one, or inside a transaction, it does not run and the body
    reads what it needs in its turn. Once the body is over, what a call has
    still to start (``prefetch`` inside it) is left out. A call that fails is
    only logged.

    Yields the ``_Beside`` holding them, for a body that starts some later,
    or that waits for them once it knows it will go on."""
    from django.db import connection

    if connection.in_atomic_block:
        yield _Beside(_Slots(0))
        return
    with _request_budget() as budget:
        ahead = _Beside(budget)
        ahead.start(*calls)
        try:
            yield ahead
        finally:
            ahead.over.set()


class _Beside:
    """The reads running beside a body (``beside``)."""

    def __init__(self, budget: _Slots):
        self.budget = budget
        self.over = threading.Event()
        self.threads: list[threading.Thread] = []

    def start(self, *calls) -> None:
        """Each of ``calls`` in a reader of its own, where one is free."""
        mark = _body_over.set(self.over)
        try:
            for call in calls:
                thread = _start_reader(
                    self.budget, lambda run, call=call: run(_guarded, call)
                )
                if thread is not None:
                    self.threads.append(thread)
        finally:
            _body_over.reset(mark)

    def wait(self) -> None:
        """Until the calls started have ended (``_wait_for_readers``)."""
        _wait_for_readers(self.threads)


@contextmanager
def _request_budget():
    """The request's reader threads still free to start (PREFETCH_BUDGET),
    the same ones for every read at once inside."""
    budget = _prefetch_slots.get()
    if budget is not None:
        yield budget
        return
    budget = _Slots(PREFETCH_BUDGET)
    token = _prefetch_slots.set(budget)
    try:
        yield budget
    finally:
        _prefetch_slots.reset(token)


def _guarded(call) -> None:
    if _is_over():
        # Read ahead for a page that has answered (``beside``).
        return
    try:
        call()
    except ReadNotNeeded:
        return
    except Exception:  # noqa: BLE001 - the caller reads it again
        logger.warning("topics_prefetch_failed", exc_info=True)


def _start_reader(budget: _Slots, work) -> threading.Thread | None:
    """A reader doing ``work(run)``, ``run(fn, *args)`` calling ``fn`` with
    the request's context: a thread with a database connection of its own,
    closed when it is done. None when either limit has no reader left, or
    there is no thread to be had."""
    readers_left = _readers()
    if not budget.take(1):
        return None
    if not readers_left.take(1):
        budget.give(1)
        return None
    context = contextvars.copy_context()

    def reader() -> None:
        from django.db import connections

        try:
            # A reader's own connection retries as the caller's does.
            with pg_memory.parallel_fallback():
                work(context.run)
        finally:
            try:
                connections.close_all()
            finally:
                readers_left.give(1)
                budget.give(1)

    thread = threading.Thread(target=reader, name="topics-reader", daemon=True)
    try:
        thread.start()
    except RuntimeError:
        logger.warning("topics_prefetch_thread_unstarted", exc_info=True)
        readers_left.give(1)
        budget.give(1)
        return None
    return thread


def _read_at_once(calls: list, budget: _Slots, workers: int) -> None:
    """``calls`` by the caller and as many readers as both limits leave
    (``prefetch``), each taking the next call until none is left. Between
    its calls the caller starts any reader that has come free since (up to
    ``workers`` - 1 in all), so a read that started short of readers does
    not stay in turn once others are done."""
    pending = deque(calls)
    threads: list[threading.Thread] = []

    def drain(run) -> None:
        while True:
            try:
                call = pending.popleft()
            except IndexError:
                return
            run(_guarded, call)

    def start_readers() -> None:
        # The caller takes one of the calls left itself.
        for _ in range(min(workers - 1 - len(threads), len(pending) - 1)):
            thread = _start_reader(budget, drain)
            if thread is None:
                return
            threads.append(thread)

    start_readers()
    while True:
        try:
            call = pending.popleft()
        except IndexError:
            break
        _guarded(call)
        if pending and len(threads) < workers - 1:
            start_readers()
    _wait_for_readers(threads)


def _wait_for_readers(threads: list[threading.Thread]) -> None:
    """Until every reader is done, PREFETCH_WAIT_S at most."""
    deadline = time.monotonic() + PREFETCH_WAIT_S
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    late = sum(1 for thread in threads if thread.is_alive())
    if late:
        logger.warning("topics_prefetch_readers_late", readers=late)


class _Slots:
    """Reader threads (each with a connection) still free to start."""

    def __init__(self, size: int):
        self.free = size
        self.lock = threading.Lock()

    def take(self, wanted: int) -> int:
        with self.lock:
            taken = max(0, min(wanted, self.free))
            self.free -= taken
            return taken

    def give(self, taken: int) -> None:
        with self.lock:
            self.free += taken


_prefetch_slots: contextvars.ContextVar[_Slots | None] = contextvars.ContextVar(
    "topics_prefetch_slots", default=None
)
# In the readers ``beside`` starts: set once the body they read ahead for is
# over.
_body_over: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "topics_body_over", default=None
)
# The background rebuilds running in this process (``_rebuild_later``).
_rebuilds = _Slots(REBUILD_THREADS)


def reader_limit() -> int:
    """How many reader connections this process's reads at once may hold
    together (``settings.TOPICS_READER_CONNECTIONS``); 0 reads every part in
    turn."""
    from django.conf import settings

    try:
        return max(0, int(settings.TOPICS_READER_CONNECTIONS))
    except (AttributeError, TypeError, ValueError):
        return DEFAULT_READERS


_READERS_LOCK = threading.Lock()


@functools.cache
def _process_readers() -> _Slots:
    """The process's free reader connections, sized once (``reader_limit``)."""
    return _Slots(reader_limit())


def _readers() -> _Slots:
    """``_process_readers()``, made on first use. The lock keeps two first
    reads at once from each sizing readers of their own."""
    with _READERS_LOCK:
        return _process_readers()


# ── Compare ─────────────────────────────────────────────────────────────────
def _days_words(length: timedelta) -> str:
    """A window's length: "7 days", "1 day", "36 hours"."""
    hours = length.total_seconds() / 3600
    days = hours / 24
    if days >= 1 and abs(days - round(days)) < 1e-6:
        whole = round(days)
        return "1 day" if whole == 1 else f"{whole} days"
    rounded = max(1, round(hours))
    return "1 hour" if rounded == 1 else f"{rounded} hours"


def _span_words(length: timedelta) -> str:
    """A window's length as a span: "day", "week", "3 days", "12 hours"."""
    words = _days_words(length)
    return {"1 day": "day", "7 days": "week", "1 hour": "hour"}.get(words, words)


def _previous(window, compare: str) -> dict:
    """``prev7`` / ``prev30``. A window at least as long as the compare is
    set against the span just before it, as long as it, so the two never
    overlap. A shorter one:

    - ``prev7`` (a day, say) is set against the same span 7 days earlier
      ("Same day last week"), so a day is never set against a week;
    - ``prev30`` is set against the 30 days before the window ("Previous 30
      days"), as the design's Compare says.

    ``scale`` is the window's length over the compare's: a count set against
    the compare is scaled by it (a week against 30 days), so counts still
    compare like for like. 1.0 when the two are as long."""
    start, end = window
    length = end - start
    days = timedelta(days=COMPARE_DAYS[compare])
    if length >= days:
        return {
            "mode": compare,
            "label": f"Previous {_days_words(length)}",
            "start": start - length,
            "end": start,
            "marker": None,
            "scale": 1.0,
        }
    if compare == "prev30":
        return {
            "mode": compare,
            "label": COMPARE_LABELS[compare],
            "start": start - days,
            "end": start,
            "marker": None,
            "scale": length / days,
        }
    return {
        "mode": compare,
        "label": f"Same {_span_words(length)}{COMPARE_EARLIER[compare]}",
        "start": start - days,
        "end": end - days,
        "marker": None,
        "scale": 1.0,
    }


def _held_scale(project, config, compared: dict, window) -> dict:
    """``prev30`` set against a shorter window scales the 30 days' counts by
    the window's share of them. A baseline that holds data on fewer days (a
    project sorted for a week or two) is scaled by the days it holds
    instead, from its first unit to its end, so its volume never reads as
    growth on every topic, and ``days_with_data`` says how many days it
    holds. The compare as it was when the baseline is full or empty."""
    days = timedelta(days=1)
    facts = _store().facts(
        project, unit=_unit(config), window=(compared["start"], compared["end"])
    )
    first = facts.aggregate(first=Min("started_at"))["first"]
    if first is None:
        return compared
    span = compared["end"] - compared["start"]
    held = compared["end"] - max(compared["start"], first)
    held_days = max(1, -((-held) // days))
    if held_days * days >= span:
        return compared
    length = window[1] - window[0]
    return {
        **compared,
        "scale": length / (held_days * days),
        "days_with_data": int(held_days),
    }


def count_scale(compared: dict | None) -> float:
    """What a count in the compare window is multiplied by to set it against
    the window's (``_previous``'s ``scale``); 1.0 when they are as long."""
    scale = (compared or {}).get("scale")
    return float(scale) if isinstance(scale, int | float) and scale > 0 else 1.0


def compare_window(project, window, compare: str) -> dict:
    """{"mode", "label", "start", "end", "marker"} for a compare:

    - ``none``: no window;
    - ``prev7`` / ``prev30``: the 7 (30) days before a 7-day (30-day)
      window, the span just before a longer one ("Previous 30 days" for a
      30-day window on prev7), the same span 7 days earlier for a window
      shorter than a week on prev7 ("Same day last week"), and the 30 days
      before a window shorter than that on prev30, with ``scale`` for its
      counts (``_previous``);
    - ``release:<uuid>``: the span before the release, as long as the window
      (at most 30 days); ``marker`` is ``{id, name, at}``.

    Raises CompareError for a release the project doesn't have or one older
    than 30 days before the window's end."""
    start, end = window
    compare = (compare or "none").strip()
    if compare == "none":
        return {
            "mode": "none",
            "label": "None",
            "start": None,
            "end": None,
            "marker": None,
        }
    if compare in COMPARE_DAYS:
        return _previous(window, compare)
    if not compare.startswith(RELEASE_PREFIX):
        raise CompareError("unknown_compare")
    try:
        marker_id = uuid.UUID(compare[len(RELEASE_PREFIX) :])
    except ValueError as exc:
        raise CompareError("unknown_release") from exc
    from tracer.models.why import ChangeMarker

    marker = ChangeMarker.no_workspace_objects.filter(
        project=project, id=marker_id, kind="release", deleted=False
    ).first()
    if marker is None:
        raise CompareError("unknown_release")
    if marker.at < end - RELEASE_LOOKBACK:
        raise CompareError("release_out_of_range")
    length = end - start
    before_start = max(marker.at - length, marker.at - RELEASE_LOOKBACK)
    return {
        "mode": "release",
        "label": f"Before {marker.name}",
        "start": before_start,
        "end": marker.at,
        "marker": {"id": str(marker.id), "name": marker.name, "at": marker.at},
    }


def resolved_measure(project, measure_id: str, window) -> str | None:
    """The measure id a grouped read can aggregate: thumbs_down_rate becomes
    the attribute it reads (None when there is none), the one the page's
    window reads when it is asked for one of the page's other windows
    (``measures.one_votes_measure``). A window with no vote leaves the other
    its own: the 14 days a page draws can hold votes its last day does not."""
    measure_id = measures.parse_id(measure_id)
    if measure_id != "thumbs_down_rate":
        return measure_id
    return measures.shared_votes() or window_votes(project, window)


def window_votes(project, window) -> str | None:
    """The attribute the window's thumbs-down votes are under
    (``measures.votes_measure``), kept (``shared_read``), none included: a
    page reads it several times, and where few sessions vote finding it
    passes over up to ``measures.VOTES_MAX_UNITS`` facts. A session read
    since looks for it again; the first vote on one already read shows once
    the copy lapses, OVERVIEW_CACHE_S at most."""
    return shared_read(
        "thumbs-votes",
        project,
        "",
        {"window": [_iso(window[0]), _iso(window[1])]},
        lambda: measures.votes_measure(_store().facts(project, window=window)),
        stamp=str(_iso(_latest_read(project))),
    )


def days_of(window, compare: str | None) -> tuple[datetime, datetime]:
    """The days a page of ``window`` reads: the window, the 7 or 30 days (or
    the window's own length) before it, and the DAILY_DAYS its trends draw.
    One set against a release may reach further back."""
    start, end = window
    before = timedelta(days=COMPARE_DAYS.get(compare or "", COMPARE_DAYS["prev7"]))
    return min(start - max(before, end - start), _daily_span(end)[0]), end


def holders(project, measure_id: str, window) -> str | None:
    """The ids of the window's facts that hold a reading of a measure stored
    under a key (``measures.held_under``), as ``store.of_facts`` takes them;
    None for any other measure, and past HOLDERS_MAX_UNITS of them. Looked
    for over all the days of the page being read (``measures.page_days``) and
    kept as ``window_votes`` is, so a page looks once: that passes over every
    fact there (1 s on 3.7M), and each read of the few there are (717 of 3.6M
    voted) then takes some milliseconds in place of a pass of its own."""
    held = measures.held_under(measure_id)
    if held is None:
        return None
    field, key = held
    days = measures.page_days(window)

    def read() -> str | None:
        facts = _store().facts(project, window=days)
        ids = list(
            facts.filter(**{f"{field}__has_key": key})
            .order_by()
            .values_list("id", flat=True)[: HOLDERS_MAX_UNITS + 1]
        )
        return None if len(ids) > HOLDERS_MAX_UNITS else "\n".join(map(str, ids))

    return shared_read(
        "holders",
        project,
        "",
        {"days": [_iso(days[0]), _iso(days[1])], "measure": measure_id},
        read,
        stamp=str(_iso(_latest_read(project))),
    )


def holding(qs, project, measure_id: str, window):
    """``qs`` (the window's facts, or assignments) without the units that
    have no reading of the measure, where those can be told: its value over
    them is the same (``measures.held_under``)."""
    held = measures.held_under(measure_id)
    if held is None:
        return qs
    store = _store()
    few = holders(project, measure_id, window)
    if few is not None:
        return store.of_facts(qs, few)
    field, key = held
    to = "" if qs.model is store.TopicSessionFact else "fact__"
    return qs.filter(**{f"{to}{field}__has_key": key})


def read_apart(project, measure_id: str, window, unit_ids) -> bool:
    """Whether a grouped read counts its units without the measure, as every
    page's reads do (the hour counts, where they hold them), and reads the
    measure from the units that hold one (``holding``). Not under a hub
    filter that leaves many holders: both would look up the same units."""
    return measures.held_under(measure_id) is not None and (
        unit_ids is None or holders(project, measure_id, window) is not None
    )


def _with_readings(rows: list[dict], units, measure_id: str, keys) -> list[dict]:
    """``rows`` of counts with the measure's ``aggregates`` over ``units``
    (the assignments that hold a reading, ``holding``), grouped by ``keys``
    as the rows are."""
    read = measures.aggregates(measure_id, "fact__")
    by = {"day": TruncDate("started_at", tzinfo=UTC)} if "day" in keys else {}
    names = [key for key in keys if key not in by]
    with pg_memory.roomy(units.db):
        found = {
            tuple(row[key] for key in keys): row
            for row in units.order_by().values(*names, **by).annotate(**read)
        }
    none = dict.fromkeys(read)
    out = []
    for row in rows:
        held = found.get(tuple(row[key] for key in keys), none)
        out.append({**row, **{name: held[name] for name in read}})
    return out


# ── Grouped reads ───────────────────────────────────────────────────────────
def _annotations(measure_id: str | None, with_users: bool = True) -> dict:
    """The grouped read's aggregates. ``with_users`` adds the distinct users:
    a distinct count makes the database sort every joined row by user, which
    costs more than the rest of the read, so a read whose users nobody shows
    (the compare window's) leaves it out."""
    prefix = "fact__"
    count_if = measures.count_if
    cost = measures.json_number("cost_usd", "fact__metrics")
    annotations = {
        "n": Count("id"),
        "no_tool": count_if(Q(fact__no_tool=True)),
        "silent": count_if(Q(fact__silent_failure=True)),
        "errored": count_if(Q(fact__metrics__error_count__gt=0)),
        "hit_error": count_if(measures.error_q(prefix)),
        "cost_sum": Sum(cost),
        "cost_n": Count(cost),
    }
    if with_users:
        annotations["users"] = Count(
            "fact__user_id", distinct=True, filter=~Q(fact__user_id="")
        )
    for bucket, outcomes in measures.OUTCOME_BUCKETS.items():
        annotations[f"o_{bucket}"] = count_if(Q(fact__outcome__in=list(outcomes)))
    for feeling in FEELING_KEYS:
        annotations[f"f_{feeling}"] = count_if(Q(fact__feeling=feeling))
    for signal in SIGNAL_KEYS:
        annotations[f"s_{signal}"] = count_if(measures.signal_q(prefix, signal))
    if measure_id:
        annotations.update(measures.aggregates(measure_id, prefix))
    return annotations


def _hours(project, lens: str, window, unit_ids) -> hour_counts.Reading | None:
    """How a grouped read of the lens over the window reads the hour counts
    (``hour_counts.reading``), or None when it reads the units alone: also
    under a hub filter, as the counts hold every unit."""
    if unit_ids is not None:
        return None
    return hour_counts.reading(project, lens, window)


def grouped_rows(
    project,
    lens: str,
    *,
    window,
    unit_ids,
    topic_ids,
    measure_id: str | None,
) -> list[dict]:
    """The lens's assignments in the window grouped by their raw topic id,
    with ``_annotations`` (no users): what every grouped read folds. With
    no measure of its own (none, or a rate read off the counts) the hours
    are summed from the hour counts, and only the units of the hours that
    changed since they were counted, and of the window's partial edge hours
    (a page's window, which ends on the hour, has none), are read: the same
    rows, a few thousand hour rows in place of every unit of the window.
    Under a hub filter, whose units the counts can't tell apart, the units
    it keeps are read, each fact looked up (``_facts_of``). A measure few
    units hold is read from those alone, beside the counts (``read_apart``)."""
    store = _store()
    if measure_id is not None and read_apart(project, measure_id, window, unit_ids):
        rows = grouped_rows(
            project,
            lens,
            window=window,
            unit_ids=unit_ids,
            topic_ids=topic_ids,
            measure_id=None,
        )
        units = store.assignments(
            project, lens, window=window, unit_ids=unit_ids, topic_ids=topic_ids
        )
        units = holding(units, project, measure_id, window)
        return _with_readings(rows, units, measure_id, ("topic_id",))
    annotations = _annotations(measure_id, with_users=False)
    found = _hours(project, lens, window, unit_ids) if measure_id is None else None
    if found is None:
        qs = store.assignments(
            project, lens, window=window, unit_ids=unit_ids, topic_ids=topic_ids
        )
        with _facts_of(qs, unit_ids), pg_memory.roomy(qs.db):
            return list(qs.order_by().values("topic_id").annotate(**annotations))
    kept = None if topic_ids is None else store._expand_merged(project, lens, topic_ids)
    rows = hour_counts.topic_rows(project, lens, found, kept)
    if not found.stretches:
        return rows
    rest = store.assignments(project, lens, topic_ids=topic_ids).filter(
        hour_counts.uncounted(found)
    )
    with pg_memory.roomy(rest.db):
        more = list(rest.order_by().values("topic_id").annotate(**annotations))
    return hour_counts.merged(rows, more)


def topic_groups(
    project, lens: str, *, window, topic_ids=None, include_other: bool = False
) -> list[dict] | None:
    """The lens's units in the window by unit kind, raw topic and sub-topic
    (``unit``, ``topic_id``, ``sub_topic_id``), Other (no topic) left out
    unless ``include_other``, each with the grouped read's counts,
    ``model_read`` and ``erroring``: what a topic page's own reads of those
    units' facts count, from the hour counts and from the units of the hours
    those do not hold. ``topic_ids`` keeps the topics (as topic or sub-topic,
    with every topic merged into them). None when the page reads the units
    instead: no hour can be read from the counts, or a unit's fact is not of
    its assignment's hour."""
    found = _hours(project, lens, window, None)
    if found is None:
        return None
    store = _store()
    kept = None if topic_ids is None else store._expand_merged(project, lens, topic_ids)
    rows = hour_counts.group_rows(project, lens, found, kept, include_other)
    if rows is None or not found.stretches:
        return rows
    count_if = measures.count_if
    rest = store.assignments(
        project, lens, topic_ids=topic_ids, include_other=include_other
    ).filter(hour_counts.uncounted(found))
    with pg_memory.roomy(rest.db):
        more = list(
            rest.order_by()
            .values("topic_id", "sub_topic_id", unit=F("fact__unit"))
            .annotate(
                **_annotations(None, with_users=False),
                model_read=count_if(~Q(fact__reading_mode="basic")),
                erroring=count_if(
                    Q(fact__failure_present=True) | Q(fact__metrics__error_count__gt=0)
                ),
                odd=count_if(
                    Q(fact__deleted=True)
                    | ~Q(fact__project_id=_pid_of(project))
                    | Q(fact__started_at__lt=window[0])
                    | Q(fact__started_at__gte=window[1])
                ),
            )
        )
    if any(row.pop("odd") for row in more):
        return None
    return hour_counts.merged(rows, more, keys=hour_counts.GROUP_KEYS)


def group_value(measure_id: str, row: dict) -> tuple[bool, float | None, int]:
    """``(held, value, readings)``: a measure over the units a row of counts
    sums (``topic_groups``, ``unit_counts``), as ``measures.aggregates`` reads
    it from those units, and how many of them have a reading of it; not held
    for a measure the counts have no part of."""
    held = dict(row)
    if derived_parts(measure_id):
        _derive([held], measure_id)
    elif measure_id == "cost_per_session" and "cost_n" in row:
        n = int(row["cost_n"] or 0)
        held["m_v"] = float(row["cost_sum"] or 0) / n if n else None
        held["m_n"] = n
    else:
        return False, None, 0
    value = measures.from_aggregates(measure_id, held)
    return True, value, measures.readings(measure_id, held)


def topic_users(project, lens: str, topic, raw_id, *, window, stamp: str | None) -> int:
    """The distinct users of a topic page's number strip, whose units are all
    of the raw topic ``raw_id``. An open topic's are read off the copy its
    row's users are (``topic_aggregates``): the lens's Other topic's own
    units are counted there beside its row's, which also take the hidden and
    unsorted ones. A topic with no row (a hidden one) reads its own."""
    tid = str(topic.id)
    if topic.status in _ROW_STATUSES:
        other, read_ids = _read_scope(project, lens, [tid])
        found = shared_users(
            project,
            lens,
            window=window,
            unit_ids=None,
            stamp=stamp,
            topic_ids=read_ids,
            under=_read_under([topic]),
        )
        return int(found.get(_own_key(other) if other else tid) or 0)
    ids = [tid]
    qs = _store().assignments(project, lens, window=window, topic_ids=ids)

    def users() -> dict:
        return _users_by_topic(qs, project, window)

    if stamp is None:
        own = users()
    else:
        request = _aggregate_request(window, None, ids)
        own = shared_read("users", project, lens, request, users, stamp=stamp)
    return int(own.get(raw_id) or 0)


def daily_rows(
    project,
    lens: str,
    *,
    span,
    unit_ids,
    topic_ids,
    annotations: dict,
    rate_counts: bool,
) -> list[dict]:
    """The lens's assignments in ``span`` grouped by raw topic id and UTC
    day, with ``annotations``: the units alone, or with the counts every
    derivable rate reads (``rate_counts``). Those come from the hour counts
    as ``grouped_rows``' do; any other measure reads the units, and so does
    a hub filter, looking each fact up (``_facts_of``) unless the units are
    only counted."""
    store = _store()
    joined = set(annotations) != {"n"}
    servable = rate_counts or not joined
    found = _hours(project, lens, span, unit_ids) if servable else None

    def grouped(qs) -> list[dict]:
        with _facts_of(qs, unit_ids, joined=joined), pg_memory.roomy(qs.db):
            return list(
                qs.order_by()
                .values("topic_id", day=TruncDate("started_at", tzinfo=UTC))
                .annotate(**annotations)
            )

    if found is None:
        return grouped(
            store.assignments(
                project, lens, window=span, unit_ids=unit_ids, topic_ids=topic_ids
            )
        )
    kept = None if topic_ids is None else store._expand_merged(project, lens, topic_ids)
    fields = ("n", *hour_counts.RATE_COUNTS) if rate_counts else ("n",)
    rows: list[dict] = hour_counts.day_rows(project, lens, found, kept, fields)
    if not found.stretches:
        return rows
    more = grouped(
        store.assignments(project, lens, topic_ids=topic_ids).filter(
            hour_counts.uncounted(found)
        )
    )
    return hour_counts.merged(rows, more, keys=("topic_id", "day"))


def derived_parts(measure_id: str | None) -> tuple[str, ...] | None:
    """The counts a rate measure is the share of, when every grouped read
    already holds them: the outcome buckets of an outcome rate (Resolution
    rate is ``o_resolved``), the signal of a behaviour rate, or the units
    that hit an error (what a project read without a model opens on), each
    out of every unit. None for any other measure (it is read by itself). A
    switch between these measures then reads nothing new, with the same
    numbers: the counts are the same CASE sums over the same rows."""
    if not measure_id:
        return None
    if measure_id == "error_share":
        return ("hit_error",)
    if measure_id in measures.SIGNAL_OF:
        return (f"s_{measures.SIGNAL_OF[measure_id]}",)
    outcomes = set(measures.RATE_OUTCOMES.get(measure_id) or ())
    if not outcomes:
        return None
    parts = tuple(
        f"o_{bucket}"
        for bucket, members in measures.OUTCOME_BUCKETS.items()
        if set(members) <= outcomes
    )
    covered = {
        outcome for part in parts for outcome in measures.OUTCOME_BUCKETS[part[2:]]
    }
    return parts if covered == outcomes else None


def _rate_counts(prefix: str) -> dict:
    """The errors, outcome buckets and signals every derivable rate reads."""
    counts = {"hit_error": measures.count_if(measures.error_q(prefix))}
    for bucket, outcomes in measures.OUTCOME_BUCKETS.items():
        counts[f"o_{bucket}"] = measures.count_if(
            Q(**{f"{prefix}outcome__in": list(outcomes)})
        )
    for signal in SIGNAL_KEYS:
        counts[f"s_{signal}"] = measures.count_if(measures.signal_q(prefix, signal))
    return counts


def _derive(rows, measure_id: str | None, units: str = "n") -> None:
    """Puts a derivable rate's ``m_k``/``m_n`` on each grouped row, from its
    counts (``derived_parts``)."""
    parts = derived_parts(measure_id)
    if parts is None:
        return
    for row in rows:
        row["m_k"] = sum(int(row.get(part) or 0) for part in parts)
        row["m_n"] = int(row.get(units) or 0)


ADDITIVE = (
    "n",
    "no_tool",
    "silent",
    "errored",
    "hit_error",
    "cost_sum",
    "cost_n",
    *[f"o_{b}" for b in measures.OUTCOME_BUCKETS],
    *[f"f_{f}" for f in FEELING_KEYS],
    *[f"s_{s}" for s in SIGNAL_KEYS],
)


def catch_all(project, lens: str) -> str | None:
    """The id of the lens's own "Other" topic (shown, top level, named
    Other in any case), under which a hidden topic's units and the unsorted
    ones count, as the Hide toast says; None when the lens has none."""
    from tracer.models.topics import Topic

    shown = Topic.objects.filter(
        project=project,
        lens=lens,
        status__in=("active", "candidate"),
        parent__isnull=True,
    )
    for topic_id, name in shown.values_list("id", "name"):
        if " ".join(str(name or "").split()).casefold() == OTHER_LABEL.casefold():
            return str(topic_id)
    return None


def _read_scope(project, lens: str, topic_ids) -> tuple[str | None, list | None]:
    """(the Other topic the read folds into, the topic ids it reads) for a
    read of ``topic_ids`` (None: every topic): the lens's Other topic when it
    is among them, and then every topic, since it also takes the hidden and
    unsorted units; else no Other topic and the ids as given."""
    other = catch_all(project, lens)
    if topic_ids is not None and other not in {str(t) for t in topic_ids}:
        other = None
    return other, (None if other else topic_ids)


# The topics that have a row (the Topics list's and a topic page's).
_ROW_STATUSES = ("active", "candidate")


def _read_under(topics) -> str | None:
    """The topic a read of ``topics`` (open, as read) counts every unit
    under: a sub-topic read by itself (its own page), whose units are its
    topic's too; else None."""
    if len(topics) == 1 and topics[0].parent_id:
        return str(topics[0].id)
    return None


def _own_key(topic_id) -> str:
    """The users read's key for the Other topic's own units alone."""
    return f"own:{topic_id}"


def _fold_keys(
    project, lens: str, other: str | None, *, fold_hidden: bool = True
) -> dict[str | None, str | None]:
    """{raw topic id | None: the key its units count under}, for those that
    fold: a merged topic under the live topic it went into (``merge_map``),
    and a hidden topic, one merged into a hidden topic and the unsorted units
    (None) under ``other``. Read off the lens's topics alone, so a row's
    units and its users fold by one map. ``fold_hidden`` False keeps a hidden
    topic (and one merged into it) under its own id, as a hidden topic's own
    daily bars read it."""
    from tracer.models.topics import Topic

    hidden: set[str] = set()
    if fold_hidden:
        hidden = {
            str(t)
            for t in Topic.objects.filter(
                project=project, lens=lens, status="hidden"
            ).values_list("id", flat=True)
        }
    fold: dict[str | None, str | None] = {None: other}
    for raw, target in _store().merge_map(project, lens).items():
        fold[str(raw)] = other if str(target) in hidden else str(target)
    for raw in hidden:
        fold[raw] = other
    return fold


def _users_by_topic(
    qs,
    project,
    window,
    key: Any = None,
    fold: dict[str | None, str | None] | None = None,
    own: Sequence[str] = (),
) -> dict:
    """{raw topic id | None: distinct users} over the assignments ``qs`` (of
    ``window``), a topic without a user left out. Read on its own: a
    distinct count inside the grouped read makes the database sort every
    joined row with all of its columns. Here the facts are scoped as the
    store reads a window's facts (the project, live, the window), so both
    sides read their narrow covering indexes alone, and each topic's
    (topic, user) pairs are hashed once, then counted. Assignments that can
    match nothing (hub filters that keep no unit) have no users. With ``key``
    (an expression of the assignment) each person counts once per key
    instead of per raw topic id. With ``fold`` (``_fold_keys``) each person
    counts once per key their topic folds to, a raw id not in it under its
    own; the people of the raw ids ``own`` also count under ``_own_key`` of
    their key. The fold is a join to a short list of (raw id, key, own)
    rows, so the pairs stay uuid-keyed and are hashed once, as unfolded."""
    from django.db import connections

    store = _store()
    pairs = (
        store.with_fact_scope(qs, project, window)
        .exclude(fact__user_id="")
        .order_by()
        .values(
            u_topic=F("topic_id") if key is None else key,
            u_user=F("fact__user_id"),
        )
    )
    fold = fold or {}
    links: list[tuple[str | None, str | None, int]] = [
        (raw, to, 0) for raw, to in fold.items() if raw is not None
    ]
    links += [(raw, fold.get(raw, raw), 1) for raw in own]
    links += [(raw, raw, 0) for raw in own if raw not in fold]
    unsorted = fold.get(None)
    folded = bool(links) or unsorted is not None
    if not folded:
        sql, params = store.sql_of(pairs.distinct())
        query = f'SELECT s."u_topic", COUNT(*) FROM ({sql}) AS s GROUP BY 1'
    else:
        sql, inner = store.sql_of(pairs)
        # A NULL raw id joins nothing: the list is never empty.
        links = links or [(None, None, 0)]
        values = ", ".join(["(%s::uuid, %s::uuid, %s)"] * len(links))
        query = (
            'SELECT s."u_key", s."u_own", COUNT(*) FROM (SELECT DISTINCT '
            'CASE WHEN m."raw" IS NOT NULL THEN m."key" '
            'WHEN p."u_topic" IS NULL THEN %s::uuid ELSE p."u_topic" END AS "u_key", '
            'COALESCE(m."own", 0) AS "u_own", p."u_user" '
            f"FROM ({sql}) AS p LEFT JOIN (VALUES {values}) "
            'AS m("raw", "key", "own") ON m."raw" = p."u_topic") AS s GROUP BY 1, 2'
        )
        params = (unsorted, *inner, *(v for link in links for v in link))
    with pg_memory.roomy(pairs.db), connections[pairs.db].cursor() as cursor:
        cursor.execute(query, params)
        rows = cursor.fetchall()
    if not folded:
        return {topic_id: int(users) for topic_id, users in rows}
    return {_own_key(k) if mark else k: int(n) for k, mark, n in rows}


def _open_topics(project, lens: str):
    """The lens's open top-level topics: the Topics list's rows."""
    from tracer.models.topics import Topic

    return Topic.objects.filter(
        project=project,
        lens=lens,
        status__in=("active", "candidate"),
        parent__isnull=True,
    )


def _open_sub_topics(project, lens: str, parent_id):
    """A topic's open sub-topics."""
    from tracer.models.topics import Topic

    return Topic.objects.filter(
        project=project,
        lens=lens,
        status__in=("active", "candidate"),
        parent_id=parent_id,
    )


def _facts_of(qs, unit_ids, *, joined: bool = True):
    """What a grouped read of the assignments ``qs`` with their facts runs
    under (``joined`` False: it reads no fact). Under a hub filter each unit's
    fact is looked up (``pg_memory.by_lookup``): for the units a filter keeps,
    Postgres otherwise hashed every fact there is, 7 to 9 s on 3.7M facts
    when no parallel worker was free, where looking up 157,000 takes 4. Not
    for filters that keep every unit (``scope.AllUnits``), read whole, or
    more than LOOKUP_MAX_UNITS."""
    if (
        not joined
        or unit_ids is None
        or getattr(unit_ids, "window", None) is not None
        or len(unit_ids) > LOOKUP_MAX_UNITS
    ):
        return nullcontext()
    return pg_memory.by_lookup(qs.db)


def _aggregate_request(window, unit_ids, topic_ids) -> dict:
    """What a grouped read's copy is kept under, besides its measure. No
    ``topic_ids`` (None) is every topic of the lens; an empty list is none of
    them, and its copy, which holds nothing, is not the whole lens's."""
    return {
        "window": [_iso(window[0]), _iso(window[1])],
        "ids": ids_digest(unit_ids),
        "topics": None if topic_ids is None else sorted(str(t) for t in topic_ids),
    }


def shared_users(
    project,
    lens: str,
    *,
    window,
    unit_ids,
    stamp: str | None,
    topic_ids=None,
    under: str | None = None,
) -> dict:
    """{key: distinct users} of the lens's assignments in the window, each
    person once under the key their topic folds to (``_fold_keys``, into the
    Other topic ``_read_scope`` gives, as ``topic_aggregates`` folds its
    rows); ``under``, a sub-topic read alone, takes them all. A read folded
    into the Other topic also counts its own units' people (and those of the
    topics merged into it) under ``_own_key(other)``, as its page's number
    strip shows them. Kept as ``topic_aggregates`` reads them, so the
    overview's prefetch warms the list's copy and a topic page's row and
    strip read it once (``topic_users``)."""

    def users() -> dict:
        other, read_ids = _read_scope(project, lens, topic_ids)
        qs = _store().assignments(
            project, lens, window=window, unit_ids=unit_ids, topic_ids=read_ids
        )
        if under:
            key = Value(str(under), output_field=CharField())
            found = _users_by_topic(qs, project, window, key=key)
        else:
            found = _users_by_topic(
                qs,
                project,
                window,
                fold=_fold_keys(project, lens, other),
                own=_store()._expand_merged(project, lens, [other] if other else []),
            )
        return {None if k is None else str(k): n for k, n in found.items()}

    if stamp is None:
        return users()
    payload = {**_aggregate_request(window, unit_ids, topic_ids), "under": under}
    return shared_read("folded-users", project, lens, payload, users, stamp=stamp)


def topic_aggregates(
    project,
    lens: str,
    *,
    window,
    unit_ids,
    measure_id: str | None,
    topic_ids=None,
    with_users: bool = True,
    under: str | None = None,
    _stamp: str | None = None,
) -> dict:
    """{topic_id | None: counts} over the lens's assignments in the window:
    units, users (each person once per row; unless ``with_users`` is False),
    the five outcome buckets, the four feelings, no-tool, silent, errored,
    the four signals, cost, and the measure's aggregates (with its
    ``value``). Merged topics count under the topic they went into; hidden topics count as Other (None), or under
    the lens's own Other topic when it has one, as its row, its page and its
    daily bars all read it. ``under`` is the one topic read when that is a
    sub-topic: its units, which are its topic's too, count under it.

    With ``_stamp`` (the lens's ``data_stamp``) the grouped rows and the
    users are each kept (``shared_read``): the users do not depend on the
    measure, so a new measure reads only its own rows."""
    store = _store()
    wanted = None if topic_ids is None else {str(t) for t in topic_ids}
    # The Other topic also takes the hidden and unsorted units: read them.
    other, read_ids = _read_scope(project, lens, topic_ids)
    # What each raw topic counts under; the users read folds by the same.
    fold = _fold_keys(project, lens, other)
    qs = store.assignments(
        project,
        lens,
        window=window,
        unit_ids=unit_ids,
        topic_ids=read_ids,
    )
    # Kept under the topics actually read, so a read widened for the Other
    # topic shares the whole lens's copy.
    request = _aggregate_request(window, unit_ids, read_ids)
    # An outcome, behaviour or error rate is read off the counts every
    # grouped read holds, so the rows are the same for all of them.
    read_measure = None if derived_parts(measure_id) else measure_id

    def grouped() -> list[dict]:
        return grouped_rows(
            project,
            lens,
            window=window,
            unit_ids=unit_ids,
            topic_ids=read_ids,
            measure_id=read_measure,
        )

    def read_users() -> dict:
        return shared_users(
            project,
            lens,
            window=window,
            unit_ids=unit_ids,
            stamp=_stamp,
            topic_ids=read_ids,
            under=under,
        )

    if _stamp is None:
        rows = grouped()
        found_users = read_users() if with_users else {}
    else:

        def read_rows() -> list[dict]:
            return shared_read(
                "rows",
                project,
                lens,
                {**request, "measure": read_measure},
                grouped,
                stamp=_stamp,
            )

        if with_users:
            # Neither needs the other: both at once, then from their copies.
            prefetch([read_rows, read_users])
        rows = read_rows()
        found_users = read_users() if with_users else {}
    _derive(rows, measure_id)

    groups: dict = {}
    members: dict = {}
    for row in rows:
        raw = None if row["topic_id"] is None else str(row["topic_id"])
        key = under or fold.get(raw, raw)
        members.setdefault(key, []).append(raw)
        group = groups.get(key)
        if group is None:
            groups[key] = dict(row, topic_id=key)
            continue
        for field in ADDITIVE:
            group[field] = (group.get(field) or 0) + (row.get(field) or 0)
        if measure_id and measures.kind_of(measure_id) in (
            measures.RATE,
            measures.EVAL,
        ):
            for field in ("m_k", "m_n"):
                group[field] = (group.get(field) or 0) + (row.get(field) or 0)
        group["_folded"] = True

    if other and wanted is not None:
        groups = {key: group for key, group in groups.items() if key in wanted}
    for key, group in groups.items():
        if with_users:
            group["users"] = found_users.get(None if key is None else str(key), 0)
        folded = group.pop("_folded", False)
        if measure_id and folded:
            kind = measures.kind_of(measure_id)
            if kind in (measures.MEAN, measures.PCTL, measures.EVAL):
                raw = members[key]
                scope = qs.filter(topic_id__in=[r for r in raw if r is not None])
                if None in raw:
                    scope = scope | qs.filter(topic_id__isnull=True)
                scope = holding(scope, project, measure_id, window)
                group.update(
                    scope.order_by().aggregate(
                        **measures.aggregates(measure_id, "fact__")
                    )
                )
        group["value"] = (
            measures.from_aggregates(measure_id, group) if measure_id else None
        )
    return groups


def _outcomes(group: dict) -> dict:
    return {b: int(group.get(f"o_{b}") or 0) for b in measures.OUTCOME_BUCKETS}


def _feelings(group: dict) -> dict | None:
    counts = {f: int(group.get(f"f_{f}") or 0) for f in FEELING_KEYS}
    return counts if any(counts.values()) else None


def _cost(group: dict) -> dict | None:
    """What a group's units cost: all of them, and each of those whose cost is
    known. None when none is."""
    known = int(group.get("cost_n") or 0)
    if not known:
        return None
    total = float(group.get("cost_sum") or 0)
    return {"total_usd": total, "per_session_usd": total / known}


def _signal_rates(group: dict) -> dict:
    n = int(group.get("n") or 0)
    return {s: _ratio(int(group.get(f"s_{s}") or 0), n) or 0.0 for s in SIGNAL_KEYS}


def project_rates(groups: dict) -> dict:
    """Each signal's rate over every unit of the lens (Other included)."""
    total = sum(int(g.get("n") or 0) for g in groups.values())
    return {
        s: _ratio(sum(int(g.get(f"s_{s}") or 0) for g in groups.values()), total) or 0.0
        for s in SIGNAL_KEYS
    }


def silent_base(base_rates: dict | None, groups: dict) -> dict:
    """The baseline a silent failure is read against: the caller's
    window-wide rates where it has them (Where AI falls short), else the
    lens's own over ``groups`` (``project_rates``)."""
    return base_rates or project_rates(groups)


def silent_signal(
    group: dict, base_rates: dict, *, expected_handoff: bool = False
) -> str | None:
    """The signal that makes a topic a silent failure (F032,
    ``measures.silent_on``), or None. Asking for a person on a hand-off
    topic never counts."""
    n = int(group.get("n") or 0)
    errored = int(group.get("errored") or 0)
    best = None
    for signal, rate in _signal_rates(group).items():
        if measures.handoff_expected(expected_handoff, signal):
            continue
        base = base_rates.get(signal) or 0.0
        if measures.silent_on(n, errored, rate, base):
            if best is None or rate - base > best[1]:
                best = (signal, rate - base)
    return best[0] if best else None


def silent_detail(
    group: dict, base_rates: dict, *, expected_handoff: bool = False
) -> dict | None:
    """The silent failure's signal (``silent_signal``) with its rate and the
    lens's, so the Few errors chip can say "38% of users asked again"; None
    when the topic is no silent failure."""
    signal = silent_signal(group, base_rates, expected_handoff=expected_handoff)
    if signal is None:
        return None
    return {
        "signal": signal,
        "rate": _signal_rates(group)[signal],
        "project_rate": base_rates.get(signal) or 0.0,
    }


def moved_far(value, previous) -> bool:
    """Whether money, time or a score moved by REL_CHANGE or more: enough to
    ask why, though nothing tests it against chance. From nothing there is no
    telling how much: a cost of 0 is often one that was not recorded."""
    if value is None or not previous:
        return False
    far: bool = abs(value - previous) / abs(previous) >= REL_CHANGE
    return far


def _change(measure_id, now_group, prev_group, q):
    """{value, previous, delta, q, significant} of a topic's measure. Only a
    rate's change is tested (``q``). That of money, time or a score has no
    ``q`` and is never ``significant``, however large, so no page colours it
    or calls it worse."""
    value = now_group.get("value") if now_group else None
    previous = prev_group.get("value") if prev_group else None
    delta = (value - previous) if value is not None and previous is not None else None
    significant = False
    if delta is not None and measure_id:
        counts_now = measures.rate_counts(measure_id, now_group)
        counts_prev = measures.rate_counts(measure_id, prev_group)
        if counts_now and counts_prev:
            significant = stats.significant_rate_change(
                counts_now[0],
                counts_now[1],
                counts_prev[0],
                counts_prev[1],
                min_points=RATE_POINTS,
                q=q,
            )
    return {
        "value": value,
        "previous": previous,
        "delta": delta,
        "q": q,
        "significant": bool(significant),
    }


def _p_value(measure_id, now_group, prev_group) -> float | None:
    if not measure_id or not now_group or not prev_group:
        return None
    a = measures.rate_counts(measure_id, now_group)
    b = measures.rate_counts(measure_id, prev_group)
    if not a or not b or not a[1] or not b[1]:
        return None
    return stats.fisher_p(a[0], a[1], b[0], b[1])


def _sorting(topic) -> dict | None:
    progress = getattr(topic, "sort_progress", None) or {}
    if not progress.get("started_at") or progress.get("finished_at"):
        return None
    done = int(progress.get("done") or 0)
    total = int(progress.get("total") or 0)
    if total and done >= total:
        return None
    return {"done": done, "total": total, "pct": _ratio(done, total) or 0.0}


def _unsorted(topic) -> bool:
    """A person's topic (added, accepted, tracked, split off) whose sorting
    finished without its sessions because nothing could seed it on this
    deployment (its words alone can't be compared with the sessions). It
    reads as finished, so it says why it holds nothing."""
    progress = getattr(topic, "sort_progress", None) or {}
    if not isinstance(progress, dict) or not progress.get("finished_at"):
        return False
    person = (getattr(topic, "origin", "") or "discovered") != "discovered"
    return person and progress.get("error") == "no_seed"


def is_worse(delta, hib: bool) -> bool:
    """Whether a change went the wrong way for the measure's direction."""
    return delta is not None and ((delta < 0) if hib else (delta > 0))


def _chips(
    topic,
    *,
    new: bool,
    now_group,
    change,
    hib,
    silent,
    costs_most,
    volume: str = growth.STEADY,
) -> list:
    """The row's chips in CHIP_ORDER, at most MAX_CHIPS. ``new``: the topic was
    first seen in the window (``first_seen.Seen.new``). ``volume``: whether it
    grew or is fading (``growth.kind``), for Grew and Fewer."""
    n = int(now_group.get("n") or 0) if now_group else 0
    found = set()
    if _sorting(topic):
        found.add("sorting")
    elif _unsorted(topic):
        found.add("unsorted")
    if new:
        found.add("new")
    if change["significant"] and is_worse(change["delta"], hib):
        found.add("got_worse")
    if n and (_ratio(int(now_group.get("no_tool") or 0), n) or 0.0) >= NO_TOOL_SHARE:
        found.add("no_tool")
    if silent:
        found.add("silent_failure")
    if getattr(topic, "expected_handoff", False):
        found.add("expected_handoff")
    if costs_most:
        found.add("costs_most")
    if volume == growth.GROWN:
        found.add("grew")
    elif volume == growth.FADING:
        found.add("fewer")
    origin_chip = ORIGIN_CHIPS.get(getattr(topic, "origin", "") or "")
    if origin_chip:
        found.add(origin_chip)
    return [chip for chip in CHIP_ORDER if chip in found][:MAX_CHIPS]


def _prev_unit_ids(project, config, filters, prev_window):
    """The units the filters keep in the compare window, or None (no
    narrowing). A filter reader that can't answer leaves no before."""
    if not filters:
        return None
    try:
        from tracer.services.topics import scope
    except ImportError:
        return set()
    try:
        found = scope.matching_unit_ids(
            str(project.id), _unit(config), filters, prev_window
        )
    except (ValueError, TimeoutError) as exc:
        logger.warning(
            "topics_overview_prev_scope_unreadable", project_id=str(project.id)
        )
        freshness.note_unread(exc)
        return set()
    # A set as it came (scope.AllUnits stays one).
    return None if found is None else found if isinstance(found, set) else set(found)


def _daily_span(end: datetime) -> tuple[datetime, datetime]:
    """The DAILY_DAYS the daily chart draws, to the window's end."""
    return end - timedelta(days=DAILY_DAYS), end


def prefetch_scopes(project, config, window, compare: str, filters) -> None:
    """Reads the units the hub filters keep in the compare window and over
    the daily chart's DAILY_DAYS at once (``prefetch``), so a filtered read
    waits for the slower of them, not for both: the reads that follow
    (``_prev_unit_ids``) find them in the scope's cache. On a week against
    the week before, the DAILY_DAYS are the two weeks' ids joined
    (``scope.matching_unit_ids``): a page that starts this beside its read
    of the week waits for two reads at once, not three in turn."""
    spans = [_daily_span(window[1])]
    try:
        compared = compare_window(project, window, compare)
    except CompareError:
        compared = {"start": None}
    if compared.get("start") is not None:
        spans.append((compared["start"], compared["end"]))
    prefetch(
        [
            lambda span=span: _prev_unit_ids(project, config, filters, span)
            for span in spans
        ]
    )


def why_refs(
    project,
    lens: str,
    rows: list[dict],
    window,
    measure_id: str,
    compare: str | None = None,
) -> dict:
    """{topic_id: WhyRef} from the why lookup (why-explainer-4); {} where it
    isn't installed. A row whose change is significant is looked up in
    full, with which way it moved and the days it moved from (``compare``),
    so what it opens, or starts, is about that change, and so is one of money,
    time or a score, which nothing tests, that ``moved_far``; one that held,
    after those, in the saved explanations only (its normal ups and downs), so
    the map's Why different? reaches it without reading a series.

    A compare that ends before the window starts (a day against the same day
    last week) says where it does (``against_end``): the days between are in
    neither, as on the topic's page."""
    try:
        from tracer.services.why.lookup import lookup
    except ImportError:
        return {}
    start, end = window
    prior = _previous(window, compare) if compare in COMPARE_DAYS else {}
    days: dict = {"against": _iso(prior["start"]) if prior else None}
    if prior and prior["end"] < start:
        days["against_end"] = _iso(prior["end"])

    def moved_from(row) -> dict:
        delta = row["measure"].get("delta")
        if not delta:
            return {}
        return {"moved": "up" if delta > 0 else "down", **days}

    def query(row, saved_only):
        return {
            "key": str(row["id"]),
            "metric": {"type": "topic_measure", "id": measure_id},
            "topic_id": str(row["id"]),
            "lens": lens,
            "start": _iso(start),
            "end": _iso(end),
            **({"saved_only": True} if saved_only else moved_from(row)),
        }

    def asked(row) -> bool:
        measure = row["measure"]
        if measure.get("significant"):
            return True
        untested = measure.get("q") is None and row.get("sessions", MIN_N) >= MIN_N
        return untested and moved_far(measure.get("value"), measure.get("previous"))

    measured = [row for row in rows if row.get("measure")]
    moved = [row for row in measured if asked(row)]
    held = [row for row in measured if not asked(row)]
    queries = [query(row, False) for row in moved]
    queries += [query(row, True) for row in held]
    queries = queries[:MAX_WHY_QUERIES]
    if not queries:
        return {}
    try:
        found = lookup(project, queries) or {}
    except Exception:  # noqa: BLE001 - a why link must never fail the overview
        logger.warning("topics_overview_why_lookup_failed", exc_info=True)
        return {}
    return {str(key): ref for key, ref in found.items() if isinstance(ref, dict)}


def listed_q(
    project, lens: str, measure_id, now, prior, *, parent=None, stamp=None
) -> dict[str, float]:
    """{topic id: q} of the changes the Topics list tests, all of its topics'
    at once; with a ``parent``, of its sub-topics', judged together the same
    way. ``now`` and ``prior``: ``(window, unit ids)`` each. With the
    ``stamp``, from the list's own copies of the same reads."""
    if parent is None:
        topics = _open_topics(project, lens)
    else:
        topics = _open_sub_topics(project, lens, parent)
    ids = [str(pk) for pk in topics.values_list("id", flat=True)]

    def counted(span, sub: str | None = None) -> dict:
        return topic_aggregates(
            project,
            lens,
            window=span[0],
            unit_ids=span[1],
            measure_id=measure_id,
            topic_ids=[sub] if sub else None,
            with_users=False,
            # A sub-topic's units are its topic's too: each is read by itself,
            # as on its own page.
            under=sub,
            _stamp=stamp,
        )

    subs: list[str | None] = [None] if parent is None else [*ids]
    if stamp is not None:
        prefetch(
            [
                functools.partial(counted, span, sub)
                for sub in subs
                for span in (now, prior)
            ]
        )
    after: dict = {}
    before: dict = {}
    for sub in subs:
        after.update(counted(now, sub))
        before.update(counted(prior, sub))
    p_values = {}
    for pk in ids:
        p = _p_value(measure_id, after.get(pk), before.get(pk))
        if p is not None:
            p_values[pk] = p
    return dict(zip(p_values, stats.bh(list(p_values.values())), strict=True))


def _prior_counts(project, lens: str, unit: str, prior, prior_ids, stamp) -> dict:
    """The compare window's ``unit_counts``, kept once with the ``stamp``
    (``shared_read``) for every derivable rate and for how many units it held
    in all (``growth``)."""

    def compute() -> dict:
        return unit_counts(project, unit, prior, prior_ids)

    if stamp is None:
        return compute()
    counts: dict = shared_read(
        "prior-counts",
        project,
        lens,
        {
            "window": [_iso(prior[0]), _iso(prior[1])],
            "ids": ids_digest(prior_ids),
            "unit": unit,
        },
        compute,
        stamp=stamp,
    )
    return counts


def _matched_total(project, config, window, unit_ids) -> int:
    total: int = (
        _store()
        .facts(project, unit=_unit(config), window=window, unit_ids=unit_ids)
        .count()
    )
    return total


def topic_rows(
    project,
    lens: str,
    *,
    window,
    compare: str,
    measure_id: str,
    unit_ids,
    topic_ids=None,
    with_why: bool = False,
    filters: list | None = None,
    prev_unit_ids=None,
    _context: dict | None = None,
) -> list[dict]:
    """TopicRows (CONTRACT §2.7.0) of the lens's open topics: active and
    candidate, top level unless ``topic_ids`` names them. ``filters`` (the
    hub filters behind ``unit_ids``) narrow the compare window too."""
    from tracer.models.topics import Topic

    config = (_context or {}).get("config") or _config(project)
    end = window[1]
    measure_id = measures.parse_id(measure_id)
    agg_measure = resolved_measure(project, measure_id, window)
    hib = measures.higher_is_better(measure_id)

    if topic_ids:
        query = Topic.objects.filter(
            project=project,
            lens=lens,
            status__in=_ROW_STATUSES,
            id__in=[str(t) for t in topic_ids],
        )
    else:
        query = _open_topics(project, lens)
    topics = list(query)
    if topic_ids and not topics:
        # None of those asked for is open (a hidden topic's page).
        return []
    ids = [str(t.id) for t in topics]
    # A caller that keys its own copy on the lens's data stamp passes it, so
    # the grouped reads are shared with the other reads of the same lens.
    stamp = (_context or {}).get("stamp")

    compared = compare_window(project, window, compare)
    prior = None
    prior_ids = None
    if compared["start"] is not None and count_scale(compared) < 1.0:
        # Grew and Fewer set the window against the days the 30 hold.
        compared = _held_scale(project, config, compared, window)
    if compared["start"] is not None:
        prior = (compared["start"], compared["end"])
        prior_ids = prev_unit_ids
        if prior_ids is None and unit_ids is not None:
            prior_ids = _prev_unit_ids(project, config, filters, prior)
            if prior_ids is None:
                prior_ids = set()
    # The sparkline spans 14 days: the filters are read over that span, not
    # the window's units alone, so its first days don't read as zero. It
    # counts units a day, which the assignments alone hold; a caller that
    # draws the measure a day too (the topic page, the list's Over time view)
    # asks for it through ``_context["daily_measure"]`` and finds the series
    # in its context and each row's ``measure_daily``.
    # A caller that shows neither the users nor the sparkline (All projects,
    # the change cards) asks for a lean read: both are left out (0 and []),
    # the users a pass over every unit fewer.
    lean = bool((_context or {}).get("lean"))
    series_ids = unit_ids
    if unit_ids is not None and filters and not lean:
        # The caller's, where it read them already (``_context``).
        series_ids = (
            _context["series_ids"]
            if _context and "series_ids" in _context
            else _prev_unit_ids(project, config, filters, _daily_span(end))
        )
    with_measure = bool((_context or {}).get("daily_measure"))
    # A sub-topic read by itself (its own page) counts its units.
    under = _read_under(topics) if topic_ids else None

    def read_now() -> dict:
        return topic_aggregates(
            project,
            lens,
            window=window,
            unit_ids=unit_ids,
            measure_id=agg_measure,
            topic_ids=ids if topic_ids else None,
            with_users=not lean,
            under=under,
            _stamp=stamp,
        )

    def read_prev() -> dict:
        if prior is None:
            return {}
        # No row shows the compare window's users.
        return topic_aggregates(
            project,
            lens,
            window=prior,
            unit_ids=prior_ids,
            measure_id=agg_measure,
            topic_ids=ids if topic_ids else None,
            with_users=False,
            under=under,
            _stamp=stamp,
        )

    def read_series() -> dict:
        if not ids or lean:
            return {}
        return daily(
            project,
            lens,
            ids,
            window=window,
            measure_id=measure_id,
            unit_ids=series_ids,
            with_measure=with_measure,
            under=under,
            _stamp=stamp,
        )

    def read_before() -> int:
        """How many units the compare window held in all, in a topic or not:
        under the list's own filters, on a topic's page too. A caller that
        reads that window's units anyway says how (``before_of``): filtered,
        the hour counts cannot, and it is a pass over them of its own. Not
        read for one that leaves the window's own out (``matched`` 0)."""
        if prior is None or (_context or {}).get("matched") == 0:
            return 0
        before_of = (_context or {}).get("before_of")
        if before_of is not None:
            return int(before_of())
        every = (_context or {}).get("list_unit_ids", prior_ids)
        counts = _prior_counts(project, lens, _unit(config), prior, every, stamp)
        return int(counts.get("_units") or 0)

    def alone(now: dict, prev: dict) -> tuple[dict[int, float], list[int]]:
        """``{row: q}`` of the changes that can be tested, judged among each
        other, and those of them that pass there."""
        p_values = [_p_value(agg_measure, now.get(i), prev.get(i)) for i in ids]
        tested = [i for i, p in enumerate(p_values) if p is not None]
        known = [p for p in p_values if p is not None]
        q_values = dict(zip(tested, stats.bh(known), strict=True)) if tested else {}
        passes = [
            index
            for index in tested
            if _change(
                agg_measure, now.get(ids[index]), prev.get(ids[index]), q_values[index]
            )["significant"]
        ]
        return q_values, passes

    def read_listed(now: dict, prev: dict) -> dict[str, float]:
        """Read by itself (its page), a change is judged as the list judges
        it, among every topic's, and a sub-topic's among its topic's others
        (``listed_q``): alone it would be told from chance more easily. Only
        one that passes alone can pass there, so nothing is read for others."""
        if not topic_ids or prior is None or not alone(now, prev)[1]:
            return {}
        every = (_context or {}).get("list_unit_ids", unit_ids)
        return listed_q(
            project,
            lens,
            agg_measure,
            (window, every),
            (prior, every),
            parent=topics[0].parent_id if under else None,
            stamp=stamp,
        )

    if stamp is not None:
        # Kept under the stamp, the grouped reads run at once; each is then
        # read from its copy.
        calls: list[Callable[[], object]] = [
            read_now,
            read_prev,
            read_series,
            read_before,
        ]
        if topic_ids and prior is not None:
            # As soon as the topic's own change is in, beside its series.
            calls.append(lambda: read_listed(read_now(), read_prev()))
        prefetch(calls)
    now = read_now()
    prev = read_prev()
    all_before = read_before()

    matched = (_context or {}).get("matched")
    matched_of = (_context or {}).get("matched_of")
    if matched is None and matched_of is not None:
        # The caller's window totals (``window_totals``), read beside these
        # rows into a copy: the same count of the window's units.
        matched = matched_of()
    if matched is None:
        matched = _matched_total(project, config, window, unit_ids)
    # The baseline a silent failure is read against: the caller's window-wide
    # rates where it has them (Where AI falls short), else the lens's own.
    lens_rates = silent_base((_context or {}).get("base_rates"), now)
    spend = sum(float(g.get("cost_sum") or 0) for g in now.values())
    top_cost = max(
        ((float(now.get(i, {}).get("cost_sum") or 0), i) for i in ids),
        default=(0.0, None),
    )
    costs_most_id = (
        top_cost[1] if spend and top_cost[0] >= COSTS_MOST_SHARE * spend else None
    )

    q_values, passes = alone(now, prev)
    listed = read_listed(now, prev)
    if listed:
        for index in passes:
            q_values[index] = listed.get(ids[index], q_values[index])

    series = read_series()
    seen = first_seen.read(project, lens, ids)
    whole = seen.tells_growth(compared)
    # Whether each topic grew or is fading, against what the others did.
    volume = {
        tid: growth.kind(
            int((now.get(tid) or {}).get("n") or 0),
            int((prev.get(tid) or {}).get("n") or 0),
            matched,
            all_before,
            whole=whole,
            scale=count_scale(compared),
        )
        for tid in ids
    }
    parents = {
        str(p)
        for p in Topic.objects.filter(
            project=project,
            lens=lens,
            parent_id__in=ids,
            status__in=("active", "candidate"),
        ).values_list("parent_id", flat=True)
    }

    rows = []
    for index, topic in enumerate(topics):
        tid = str(topic.id)
        handoff = bool(getattr(topic, "expected_handoff", False))
        now_group = now.get(tid) or {}
        prev_group = prev.get(tid) or {}
        n = int(now_group.get("n") or 0)
        change = _change(agg_measure, now_group, prev_group, q_values.get(index))
        if agg_measure is None:
            change = {
                "value": None,
                "previous": None,
                "delta": None,
                "q": None,
                "significant": False,
            }
        rows.append(
            {
                "id": tid,
                "name": topic.name,
                "lens": lens,
                "parent_id": str(topic.parent_id) if topic.parent_id else None,
                "status": topic.status,
                "origin": topic.origin,
                "sessions": n,
                "share": _ratio(n, matched) or 0.0,
                "users": int(now_group.get("users") or 0),
                "outcomes": _outcomes(now_group),
                "feelings": _feelings(now_group),
                "measure": change,
                "cost": _cost(now_group),
                "sparkline": [
                    {"date": point["date"], "value": point["sessions"]}
                    for point in series.get(tid, [])
                ],
                # The measure a day over the same 14 days, from the same read:
                # the Over time view's line over the sparkline's bars. Only a
                # read that draws it (``daily_measure``) has it.
                "measure_daily": (
                    [
                        {
                            "date": point["date"],
                            "value": point.get("measure"),
                            "readings": point.get("readings"),
                        }
                        for point in series.get(tid, [])
                    ]
                    if with_measure
                    else []
                ),
                "chips": _chips(
                    topic,
                    new=seen.new(tid, window),
                    now_group=now_group,
                    change=change,
                    hib=hib,
                    silent=bool(
                        silent_signal(now_group, lens_rates, expected_handoff=handoff)
                    ),
                    costs_most=costs_most_id == tid,
                    volume=volume[tid],
                ),
                # The Few errors chip's signal and its rates, for its words.
                "silent": silent_detail(
                    now_group, lens_rates, expected_handoff=handoff
                ),
                "has_children": tid in parents,
                "position": getattr(topic, "position", None),
                "sorting": _sorting(topic),
                "why": None,
                # The row's name tooltip ("<description> · 7% of all
                # sessions") and its New chip ("First seen Nov 26").
                "description": getattr(topic, "description", "") or "",
                "first_seen_at": _iso(seen.of(tid)),
            }
        )
    _keep_split_counts(rows, topics, now, matched)
    if with_why and rows:
        refs = why_refs(project, lens, rows, window, measure_id, compare)
        for row in rows:
            row["why"] = refs.get(row["id"])
    if _context is not None:
        _context.update(
            {
                "now": now,
                "prev": prev,
                "compare": compared,
                "agg_measure": agg_measure,
                "matched": matched,
                "series": series if with_measure else None,
                "seen": seen,
                "volume": volume,
                # What all units did meanwhile, said beside a topic's own
                # change; None where they held, or a part is held of before.
                "all_change": (
                    growth.all_change(matched, all_before * count_scale(compared))
                    if whole
                    else None
                ),
            }
        )
    return rows


def _keep_split_counts(rows: list[dict], topics, now: dict, matched) -> None:
    """A split topic stays listed, sorting, until every part has finished
    (resort._finish_splits hides it then). Its units sort into the parts at
    once, so meanwhile it keeps the count it had, its own and its parts',
    instead of reading 0 beside them."""
    for row, topic in zip(rows, topics, strict=True):
        parts = (getattr(topic, "origin_ref", None) or {}).get("split_into")
        if not parts or row["sorting"] is None:
            continue
        held = sum(int((now.get(str(part)) or {}).get("n") or 0) for part in parts)
        row["sessions"] += held
        row["share"] = _ratio(row["sessions"], matched) or 0.0


def _is_other(row: dict) -> bool:
    """The catch-all topic ("Other", any case). It is not a kind of request,
    so every order lists it last."""
    return str(row.get("name") or "").strip().casefold() == OTHER_LABEL.casefold()


def sort_rows(rows: list[dict], sort: str | None, hib: bool) -> list[dict]:
    """Server-side order; with no sort, your order when any topic has one,
    else most units first. Missing numbers go last, and the catch-all topic
    after every other."""
    if not sort:
        sort = (
            "position"
            if any(r.get("position") is not None for r in rows)
            else "sessions"
        )

    def by_sessions(row):
        return -int(row.get("sessions") or 0)

    def number(value, ascending):
        if value is None:
            return (1, 0.0)
        return (0, value if ascending else -value)

    if sort == "unresolved":
        # Most units left unresolved first: a count, not a rate.
        ordered = sorted(
            rows,
            key=lambda r: (
                -int((r.get("outcomes") or {}).get("unresolved") or 0),
                by_sessions(r),
            ),
        )
    elif sort == "measure":
        ordered = sorted(
            rows, key=lambda r: (number(r["measure"]["value"], hib), by_sessions(r))
        )
    elif sort == "change":
        ordered = sorted(
            rows, key=lambda r: (number(r["measure"]["delta"], hib), by_sessions(r))
        )
    elif sort == "name":
        ordered = sorted(
            rows, key=lambda r: (str(r.get("name") or "").casefold(), by_sessions(r))
        )
    elif sort == "position":
        ordered = sorted(
            rows, key=lambda r: (number(r.get("position"), True), by_sessions(r))
        )
    else:
        ordered = sorted(rows, key=by_sessions)
    others = [r for r in ordered if _is_other(r)]
    return [r for r in ordered if not _is_other(r)] + others


def other_row(
    lens: str,
    now: dict,
    prev: dict,
    *,
    measure_id: str | None,
    matched: int,
    unplaced: int = 0,
    clean: int = 0,
    felt: dict | None = None,
) -> dict:
    """The window's units in none of the listed topics, as a row beside them,
    so that the rows add up to every unit: unsorted or in a hidden topic
    (``topic_aggregates``' None group), and the ``unplaced`` the lens holds no
    row of. It is no kind of request, so its change is never tested with the
    topics' own.

    Where it falls short, most of them had no problem and have a row of their
    own (``clean``): what is left fell short in a way none of the topics is.
    Their outcomes and measure can't be told from the others' here, so the row
    holds none. The same on How users feel, where most of them showed no
    feeling: the row counts those who showed one (``felt``, ``felt_in_none``)."""
    group = now.get(None) or {}
    units = int(group.get("n") or 0) + unplaced
    row: dict = {
        "sessions": units,
        "label": OTHER_LABEL,
        "share": _ratio(units, matched) or 0.0,
        "users": None,
        "outcomes": None,
        "feelings": None,
        "measure": None,
        "cost": None,
    }
    if lens == "short":
        units = max(0, units - clean)
        return {**row, "sessions": units, "share": _ratio(units, matched) or 0.0}
    if felt is not None and sum(felt.values()) < units:
        row.update(sessions=sum(felt.values()), feelings=felt)
        row["share"] = _ratio(row["sessions"], matched) or 0.0
        return row
    if group:
        before = prev.get(None) or {}
        row.update(
            users=int(group["users"]) if group.get("users") is not None else None,
            outcomes=_outcomes(group),
            feelings=_feelings(group),
            # By itself: its ``q`` is its own chance.
            measure=_change(
                measure_id, group, before, _p_value(measure_id, group, before)
            ),
            cost=_cost(group),
        )
    return row


def felt_in_none(now: dict, feelings: dict, unplaced: int) -> dict:
    """Of the units in none of How users feel's topics, those whose words
    showed a feeling, by feeling: the grouped read's (``topic_aggregates``'
    None group) and, of the ``unplaced`` the lens holds no row of, what the
    window's own counts (``feelings``) hold past every group's."""
    group = now.get(None) or {}
    felt = {f: int(group.get(f"f_{f}") or 0) for f in FELT}
    if unplaced:
        for feeling in FELT:
            held = sum(int(g.get(f"f_{feeling}") or 0) for g in now.values())
            felt[feeling] += max(0, int(feelings.get(feeling) or 0) - held)
    return {f: felt.get(f, 0) for f in FEELING_KEYS}


def _lens_sorting(config, lens: str) -> dict | None:
    """A new lens's first sort, from the config's backfill progress."""
    progress = (
        (getattr(config, "backfill_progress", None) or {}).get("lenses") or {}
    ).get(lens)
    if not isinstance(progress, dict) or progress.get("finished_at"):
        return None
    done = int(progress.get("done") or 0)
    total = int(progress.get("total") or 0)
    return {"done": done, "total": total, "pct": _ratio(done, total) or 0.0}


def _latest_read(project):
    """When the project's newest read was made; while its nightly run holds
    the pages, the newest when that began to (``night.newest_read``)."""
    # Only the read watermark is needed to identify the cached overview.
    # Population counting and ClickHouse scope resolution belong to config.
    from tracer.models.topics import TopicSessionFact

    facts = TopicSessionFact.no_workspace_objects.filter(project=project)
    newest = facts.order_by("-read_at").values_list("read_at", flat=True)
    return night.newest_read(project, newest.first)


def _taxonomy_version(project, lens: str) -> int:
    """The lens's newest taxonomy version; while the project's nightly run is
    under way, the newest when that began: what a person makes meanwhile shows
    in ``topics_stamp``."""
    mark = night.mark_of(project)
    if mark is not None:
        return int(mark["versions"].get(lens, 0))
    return _newest_version(project, lens)


def _newest_version(project, lens: str) -> int:
    from tracer.models.topics import TopicTaxonomyVersion

    versions = TopicTaxonomyVersion.all_objects.filter(project=project, lens=lens)
    return versions.aggregate(latest=Max("version"))["latest"] or 0


def newest_edit(project, lens: str) -> tuple[Any, ...] | None:
    """The lens's newest edit as (id, at), read with no workspace bound, or
    None: a session moved by hand changes no topic row."""
    from tracer.models.topics import TopicEdit

    return (
        TopicEdit.no_workspace_objects.filter(project=project, lens=lens)
        .order_by("-at")
        .values_list("id", "at")
        .first()
    )


def topics_stamp(project, lens: str) -> str:
    """A digest of everything about the lens's topics a cached read shows:
    each topic's name, status, parent, merge, position, hand-off, origin,
    first seen and sorting progress, plus the newest edit (a session moved
    by hand changes no topic row), the project's settings and its releases
    (a compare names one). It is read from the rows, so it catches changes
    however they were written, queryset.update() included. The topics of a
    night under way are out of sight, and out of it (``night``)."""
    from tracer.models.topics import Topic, TopicConfig
    from tracer.models.why import ChangeMarker

    digest = hashlib.sha1(usedforsecurity=False)
    rows = (
        night.in_sight(Topic.objects.filter(project=project, lens=lens))
        .order_by("id")
        .values_list(
            "id",
            "name",
            "status",
            "parent_id",
            "merged_into_id",
            "position",
            "expected_handoff",
            "origin",
            "first_seen_at",
            "sort_progress",
        )
    )
    for row in rows:
        digest.update(json.dumps(row, sort_keys=True, default=str).encode())
        digest.update(b"\x1e")
    edit = newest_edit(project, lens)
    config = (
        TopicConfig.objects.filter(project=project)
        .values_list("updated_at", flat=True)
        .first()
    )
    releases = ChangeMarker.no_workspace_objects.filter(project=project).aggregate(
        n=Count("id"), at=Max("updated_at")
    )
    digest.update(json.dumps([edit, config, releases], default=str).encode())
    return digest.hexdigest()


def lens_stamp(project, lens: str) -> str:
    """The lens's ``data_stamp`` read now: the newest read, the taxonomy
    version and ``topics_stamp``. A read kept under it (``shared_read``)
    reads again once a batch is read, a sorting moves on or finishes, a topic
    or session is edited, or a background job says it moved sessions
    (``note_moved``). Any other write (a session removed, unless it was the
    newest read) shows once the copies lapse: a shared read's within
    OVERVIEW_CACHE_S, a page's, whose last build is shown until the next is
    read, within STALE_MAX_S."""
    return data_stamp(
        _latest_read(project),
        _taxonomy_version(project, lens),
        topics_stamp(project, lens),
    )


def note_moved(project) -> None:
    """Moves the project's data stamps, for a job that moved sessions between
    topics without touching a topic, an edit or a read (a merged suggestion's
    sessions, sorted in after the merge): ``topics_stamp`` reads when the
    settings were last written, so the copies made before the move are not
    found again, nor is a page's last build (``serve_last``), which is kept
    under ``topics_stamp`` too. What is kept under no lens's stamp, All
    projects and the release a topic follows, is kept under ``moved_stamp``:
    the settings are also written with every batch of a first sort, which is
    no reason to read either again. The hour counts need nothing: the move
    marked the hours it changed as it was written (``hour_counts``)."""
    from django.db import transaction

    from tracer.models.topics import TopicConfig

    TopicConfig.no_workspace_objects.filter(project=project).update(
        updated_at=datetime.now(UTC)
    )
    said = uuid.uuid4().hex
    # Once the move can be read: a copy made before that is of before it.
    transaction.on_commit(lambda: say_moved(project, said))


def say_moved(project, said: str) -> None:
    _cache_call("set", _moved_key(project), said, MOVED_KEPT_S)


def _moved_key(project) -> str:
    return f"{MOVED_PREFIX}:{_pid_of(project)}"


def moved_stamp(projects, *, shown: bool = False) -> str | None:
    """What ``note_moved`` last said of any of the projects, None when it has
    said nothing of them lately. ``shown`` is for where a page's last build is
    kept (``serve_last``): what the end of a night said is left out of it, so
    the build from before is found (``night.shown_moved``)."""
    said = _cache_call("get_many", [_moved_key(project) for project in projects])
    if said and shown:
        by_key = {_moved_key(project): project for project in projects}
        said = {key: night.shown_moved(by_key[key], one) for key, one in said.items()}
    found = sorted(one for one in (said or {}).values() if one is not None)
    return "|".join(found) if found else None


def _cache_key(project, lens, payload, last_sorted_at) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str)
    digest = hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()
    return f"{OVERVIEW_CACHE_PREFIX}:{project.id}:{lens}:{digest}:{last_sorted_at}"


def measure_over(facts, agg_measure: str) -> float | None:
    """``measures.value`` over a queryset of facts; a derivable rate is read
    off the same counts the totals read (``derived_parts``)."""
    if not derived_parts(agg_measure):
        return measures.value(agg_measure, facts)
    row = facts.order_by().aggregate(_units=Count("id"), **_rate_counts(""))
    _derive([row], agg_measure, units="_units")
    return measures.from_aggregates(agg_measure, row)


def _week_days(end: datetime) -> list[tuple[datetime, datetime]]:
    """The TOTALS_DAYS whole 24-hour spans ending at ``end``."""
    start = end - timedelta(days=TOTALS_DAYS)
    return [
        (start + timedelta(days=index), start + timedelta(days=index + 1))
        for index in range(TOTALS_DAYS)
    ]


def _counted_totals(project, lens: str, unit: str, found, days=()) -> dict:
    """The counted hours of a window (``found``, ``hour_counts.reading`` of
    every unit) as ``_fact_totals`` reads them off the facts."""
    sums = hour_counts.unit_sums(project, found, unit, days)
    row = {"_units": sums["n"]}
    row.update({f"_day{i}": sums[f"day{i}"] for i in range(len(days))})
    row.update({key: sums[key] for key in hour_counts.RATE_COUNTS})
    if lens == "short":
        row["_clean"] = sums["no_problem"]
        row.update({f"_sig_{s}": sums[f"s_{s}"] for s in SIGNAL_KEYS})
    if lens == "feel":
        row.update({f"_feel_{f}": sums[f"f_{f}"] for f in FEELING_KEYS})
    return row


def unit_counts(project, unit: str, window, unit_ids) -> dict:
    """``_units`` and the counts every derivable rate reads
    (``_rate_counts``) over the window's units: from the hour counts, and
    from the units of the hours those do not hold."""
    facts = _store().facts(project, unit=unit, window=window, unit_ids=unit_ids)
    counts = {"_units": Count("id"), **_rate_counts("")}
    found = _hours(project, hour_counts.EVERY_UNIT, window, unit_ids)
    if found is None:
        return dict(facts.order_by().aggregate(**counts))
    row = _counted_totals(project, "", unit, found)
    if not found.stretches:
        return row
    rest = facts.filter(hour_counts.uncounted(found))
    return hour_counts.added(row, rest.order_by().aggregate(**counts))


def fell_short(project, unit: str, window) -> int:
    """The window's units the reading found something wrong in: all but those
    with no problem, in a topic of Where it falls short or in none, as the
    Topics list's rows and its Other add up to. Read as ``unit_counts``."""
    facts = _store().facts(project, unit=unit, window=window)
    counts = {
        "_units": Count("id"),
        "_clean": measures.count_if(measures.no_problem_q()),
    }
    found = _hours(project, hour_counts.EVERY_UNIT, window, None)
    if found is None:
        row = facts.order_by().aggregate(**counts)
    else:
        row = _counted_totals(project, "short", unit, found)
        if found.stretches:
            rest = facts.filter(hour_counts.uncounted(found))
            row = hour_counts.added(row, rest.order_by().aggregate(**counts))
    return max(0, int(row["_units"] or 0) - int(row["_clean"] or 0))


def _fact_totals(
    facts,
    agg_measure: str | None,
    lens: str,
    end: datetime | None = None,
    counted: Callable[[list], dict] | None = None,
) -> dict:
    """One read of the window's facts for the overview's totals: how many
    units, the measure over all of them, the units the falls-short lens
    found no problem in, and how many felt each way (lens feel). The same
    numbers ``facts.count()``, ``measures.value`` and the two grouped reads
    gave, in one pass. With ``end``, also the units in each of the
    TOTALS_DAYS whole days ending there (``"days"``, oldest first), which
    All projects' row draws, in the same pass. ``counted`` gives the part
    of those counts read elsewhere (the hour counts), given the days;
    ``facts`` (None for nothing more) then holds the other units alone."""
    count_if = measures.count_if
    annotations: dict = {"_units": Count("id")}
    days = _week_days(end) if end is not None else []
    for index, (since, until) in enumerate(days):
        annotations[f"_day{index}"] = Count(
            "id", filter=Q(started_at__gte=since, started_at__lt=until)
        )
    if derived_parts(agg_measure):
        annotations.update(_rate_counts(""))
    elif agg_measure:
        annotations.update(measures.aggregates(agg_measure, ""))
    if lens == "short":
        annotations["_clean"] = count_if(measures.no_problem_q())
        # Falls short's topics hold only units that fell short, so their
        # own rates are no baseline: a silent failure is read against
        # every unit of the window.
        for signal in SIGNAL_KEYS:
            annotations[f"_sig_{signal}"] = count_if(measures.signal_q("", signal))
    if lens == "feel":
        for feeling in FEELING_KEYS:
            annotations[f"_feel_{feeling}"] = count_if(Q(feeling=feeling))
    row = facts.order_by().aggregate(**annotations) if facts is not None else {}
    if counted is not None:
        row = hour_counts.added(counted(days), row)
    _derive([row], agg_measure, units="_units")
    totals: dict = {
        "matched": int(row.get("_units") or 0),
        "measure": measures.from_aggregates(agg_measure, row) if agg_measure else None,
        "clean": int(row.get("_clean") or 0),
        "feelings": {f: int(row.get(f"_feel_{f}") or 0) for f in FEELING_KEYS},
        # Each signal over every unit of the window (lens short only).
        "signals": (
            {s: int(row.get(f"_sig_{s}") or 0) for s in SIGNAL_KEYS}
            if lens == "short"
            else None
        ),
        # The counts a derivable rate is read off, so a copy serves them all.
        "counts": {
            key: int(row.get(key) or 0)
            for key in _rate_counts("")
            if derived_parts(agg_measure)
        },
    }
    if days:
        totals["days"] = [int(row.get(f"_day{i}") or 0) for i in range(len(days))]
    return totals


def window_signal_rates(totals: dict, lens: str) -> dict | None:
    """Each signal's rate over every unit of the window, from
    ``_fact_totals``: the silent-failure baseline on Where AI falls short,
    whose topics hold only the units that fell short (the list's rows and
    the change cards both read it). None on other lenses, or for a kept
    copy read before the totals carried the signals."""
    signals = totals.get("signals") if lens == "short" else None
    units = int(totals.get("matched") or 0)
    if not signals or not units:
        return None
    return {s: _ratio(int(signals.get(s) or 0), units) or 0.0 for s in SIGNAL_KEYS}


def _totals_measure(totals: dict, agg_measure: str) -> float | None:
    """A derivable rate over the totals' counts (``_fact_totals``)."""
    row = {**(totals.get("counts") or {}), "_units": totals.get("matched") or 0}
    _derive([row], agg_measure, units="_units")
    return measures.from_aggregates(agg_measure, row)


def totals_counted(project, window) -> bool:
    """Whether ``window_totals`` with a rate over every unit of the window
    would sum hour counts rather than read the units."""
    return (
        hour_counts.on_the_hour(window[1])
        and _hours(project, hour_counts.EVERY_UNIT, window, None) is not None
    )


def window_totals(
    project, lens, unit, window, unit_ids, agg_measure, *, stamp=None
) -> dict:
    """``_fact_totals`` over the window's units, kept (``shared_read``) for
    the Topics list and its change cards; the derivable rates share one
    read. With such a rate (or no measure) over a window that ends on the
    hour, as the pages' do, they are the hour counts' sums, and only the
    units of the hours changed since are read; a measure few units hold is
    read from those alone (``read_apart``)."""
    facts = _store().facts(project, unit=unit, window=window, unit_ids=unit_ids)
    derivable = bool(derived_parts(agg_measure))

    def totals_of(measure_id: str | None) -> dict:
        end = window[1]
        found = None
        if (derivable or not measure_id) and hour_counts.on_the_hour(end):
            found = _hours(project, hour_counts.EVERY_UNIT, window, unit_ids)
        if found is None:
            return _fact_totals(facts, measure_id, lens, end=end)
        rest = facts.filter(hour_counts.uncounted(found)) if found.stretches else None
        return _fact_totals(
            rest,
            measure_id,
            lens,
            end=end,
            counted=lambda days: _counted_totals(project, lens, unit, found, days),
        )

    def compute() -> dict:
        if not agg_measure or not read_apart(project, agg_measure, window, unit_ids):
            return totals_of(agg_measure)
        held = holding(facts, project, agg_measure, window)
        return {**totals_of(None), "measure": measures.value(agg_measure, held)}

    if stamp is None:
        totals = compute()
    else:
        totals = shared_read(
            "totals",
            project,
            lens,
            {
                "window": [_iso(window[0]), _iso(window[1])],
                "ids": ids_digest(unit_ids),
                "unit": unit,
                "measure": "rate-counts" if derivable else agg_measure,
            },
            compute,
            stamp=stamp,
        )
    if derivable:
        # The copy may hold another derivable rate's total: read this one.
        totals = {**totals, "measure": _totals_measure(totals, agg_measure)}
    return totals


@pg_memory.parallel_fallback()
@measures.one_votes_measure
def overview(
    project,
    lens: str,
    *,
    window,
    compare: str,
    measure_id: str,
    unit_ids,
    sort: str | None,
    with_why: bool,
    filters: list | None = None,
    daily_measure: bool = False,
) -> dict:
    """E07: the lens's topics with the measure and its change, Other, the
    no-problem share (lens short), the feelings (lens feel), totals, the
    filters in words and the sorting progress. ``daily_measure`` also draws
    each topic's measure a day (its ``measure_daily``, the Over time view's
    line); without it the trend counts units a day alone and never joins
    the facts.

    Cached OVERVIEW_CACHE_S per exact window, keyed by the newest read, the
    taxonomy version and ``topics_stamp`` (so a rename, a hide, a merge or a
    moved session reads again at once, and a new batch serves the build
    before it while the next is read, ``serve_last``). The page asks for
    windows that end on the hour, so its reads within an hour share one
    copy. The copy keeps the rows in the order they were read and each read
    puts them in its own order, so a new order is never a new read. Why
    links are looked up on every read, outside the copy, so an explanation
    saved a minute ago links at once."""
    # The page's tests of tables (who is hit hardest, the cards' changes)
    # will want scipy: imported beside this read, once per process.
    stats.warm()
    measure_id = measures.parse_id(measure_id)
    last_sorted_at = _latest_read(project)
    version = _taxonomy_version(project, lens)
    topics = topics_stamp(project, lens)
    request = {
        "window": [_iso(window[0]), _iso(window[1])],
        "compare": compare,
        "measure": measure_id,
        "ids": ids_digest(unit_ids),
        "taxonomy_version": version,
        "topics": topics,
        "filters": filters or [],
        "daily_measure": bool(daily_measure),
    }
    key = _cache_key(project, lens, request, last_sorted_at)

    def current() -> dict | None:
        try:
            found = cache.get(key)
        except Exception:  # noqa: BLE001 - a cache outage only costs a read
            return None
        if not isinstance(found, dict) or "result" not in found:
            return None
        freshness.note_kept(found, OVERVIEW_CACHE_S)
        return found

    def build() -> tuple[dict, bool]:
        result, order = _overview_body(
            project,
            lens,
            window=window,
            compare=compare,
            measure_id=measure_id,
            unit_ids=unit_ids,
            filters=filters,
            version=version,
            last_sorted_at=last_sorted_at,
            daily_measure=daily_measure,
            stamp=data_stamp(last_sorted_at, version, topics),
        )
        built = freshness.entry(result=result, order=order)
        if short_of_last(last, project):
            return built, True
        try:
            cache.set(key, built, freshness.life(OVERVIEW_CACHE_S))
        except Exception:  # noqa: BLE001 - a cache outage only costs a read
            logger.warning("topics_overview_cache_unwritable", exc_info=True)
        return built, True

    # A new batch of reads (the newest read moved) serves the build before
    # it while the next is read; a topic, taxonomy or settings change does
    # not (its stamp is in the request), so it reads again at once. What the
    # nightly run changed is shown as a new batch is (``night.shown``).
    shown_version, shown_topics = night.shown(project, lens, version, topics)
    last = last_key(
        "overview",
        project.id,
        {
            "lens": lens,
            **request,
            "taxonomy_version": shown_version,
            "topics": shown_topics,
        },
    )
    cached = serve_last(last, current, build, refreshing_result, project)
    result = cast(dict, cached["result"])
    result["topics"] = sort_rows(
        result["topics"], sort, measures.higher_is_better(measure_id)
    )
    if with_why and result["topics"]:
        # Looked up in the topics' own order, as the rows were read, so the
        # lookup's cap picks the same rows whatever the sort.
        by_id = {row["id"]: row for row in result["topics"]}
        ordered = [by_id[i] for i in cached["order"] if i in by_id]
        refs = why_refs(project, lens, ordered, window, measure_id, compare)
        for row in result["topics"]:
            row["why"] = refs.get(row["id"])
    return result


def _overview_body(
    project,
    lens: str,
    *,
    window,
    compare: str,
    measure_id: str,
    unit_ids,
    filters: list | None,
    version: int,
    last_sorted_at,
    daily_measure: bool = False,
    stamp: str | None = None,
) -> tuple[dict, list[str]]:
    """The overview's result without its why links (``overview``), its rows
    in the order they were read (``overview`` sorts each read), and their
    ids in that order. ``stamp`` shares the grouped reads (``shared_read``)."""
    store = _store()
    config = _config(project)
    unit = _unit(config)
    agg_measure = resolved_measure(project, measure_id, window)

    def shared(kind: str, payload: dict, compute):
        if stamp is None:
            return compute()
        return shared_read(kind, project, lens, payload, compute, stamp=stamp)

    def prior_counts(prior, prior_ids):
        return _prior_counts(project, lens, unit, prior, prior_ids, stamp)

    def every_unit() -> int:
        """The window's units before any filter."""
        units: int = shared(
            "units-all",
            {"window": [_iso(window[0]), _iso(window[1])], "unit": unit},
            lambda: int(store.facts(project, unit=unit, window=window).count()),
        )
        return units

    compared = compare_window(project, window, compare)
    prior = (
        (compared["start"], compared["end"]) if compared["start"] is not None else None
    )
    # The units the filters keep in the compare window and over the daily
    # chart's days, as ``topic_rows`` narrows to them.
    prior_ids = None
    series_ids = unit_ids
    if unit_ids is not None:
        if filters:
            prefetch_scopes(project, config, window, compare, filters)
            series_ids = _prev_unit_ids(
                project, config, filters, _daily_span(window[1])
            )
        if prior is not None:
            prior_ids = _prev_unit_ids(project, config, filters, prior)
            if prior_ids is None:
                prior_ids = set()
    if stamp is not None:
        # A first read of the scope: its independent reads at once, each kept
        # under the stamp for the reads below.
        topic_ids = [
            str(t) for t in _open_topics(project, lens).values_list("id", flat=True)
        ]
        calls: list[Callable[[], object]] = [
            lambda: window_totals(
                project, lens, unit, window, unit_ids, agg_measure, stamp=stamp
            ),
            lambda: topic_aggregates(
                project,
                lens,
                window=window,
                unit_ids=unit_ids,
                measure_id=agg_measure,
                with_users=False,
                _stamp=stamp,
            ),
            lambda: shared_users(
                project, lens, window=window, unit_ids=unit_ids, stamp=stamp
            ),
            lambda: daily(
                project,
                lens,
                topic_ids,
                window=window,
                measure_id=measure_id,
                unit_ids=series_ids,
                with_measure=bool(daily_measure),
                _stamp=stamp,
            ),
        ]
        if prior is not None:
            calls.append(
                lambda: topic_aggregates(
                    project,
                    lens,
                    window=prior,
                    unit_ids=prior_ids,
                    measure_id=agg_measure,
                    with_users=False,
                    _stamp=stamp,
                )
            )
            # Its units, and with them every derivable rate over them.
            calls.append(lambda: prior_counts(prior, prior_ids))
        if unit_ids is not None:
            calls.append(every_unit)
        if daily_measure:
            calls.append(lambda: _warm_releases(project, lens, window[1]))
        prefetch(calls)

    totals = window_totals(
        project, lens, unit, window, unit_ids, agg_measure, stamp=stamp
    )
    matched = totals["matched"]
    all_units = matched if unit_ids is None else every_unit()
    context = {
        "config": config,
        "matched": matched,
        "daily_measure": bool(daily_measure),
        "stamp": stamp,
        "base_rates": window_signal_rates(totals, lens),
        "series_ids": series_ids,
    }
    rows = topic_rows(
        project,
        lens,
        window=window,
        compare=compare,
        measure_id=measure_id,
        unit_ids=unit_ids,
        filters=filters,
        prev_unit_ids=prior_ids,
        _context=context,
    )
    now = context["now"]
    compared = context["compare"]
    agg_measure = context["agg_measure"]

    sorting = _lens_sorting(config, lens) or store.sorting_progress(
        project, config, lens
    )
    # Units the lens holds no row of (a reading in another embedding model
    # waits for the nightly refit) are in no topic either; while a sort is
    # under way they are only not sorted yet, as its progress says.
    unplaced = 0
    if sorting is None and not any(_is_other(row) for row in rows):
        placed = sum(int(group.get("n") or 0) for group in now.values())
        unplaced = max(0, matched - placed)
    felt = None
    no_feeling = None
    if lens == "feel":
        # A user who showed no feeling is in no topic because there is nothing
        # to sort: they have a row of their own, and Other counts the rest, as
        # on the map (``map_read._felt``).
        felt = felt_in_none(now, totals["feelings"], unplaced)
        in_none = int((now.get(None) or {}).get("n") or 0) + unplaced
        none = max(0, in_none - sum(felt.values()))
        no_feeling = {"sessions": none, "share": _ratio(none, matched) or 0.0}
    other = other_row(
        lens,
        now,
        context["prev"],
        measure_id=agg_measure,
        matched=matched,
        unplaced=unplaced,
        clean=totals["clean"],
        felt=felt,
    )
    no_problem = None
    if lens == "short":
        clean = totals["clean"]
        no_problem = {"sessions": clean, "share": _ratio(clean, matched) or 0.0}
    feelings = totals["feelings"] if lens == "feel" else None

    total_now = totals["measure"]
    total_prev = None
    if prior is not None and agg_measure:
        prior_facts = store.facts(project, unit=unit, window=prior, unit_ids=prior_ids)
        if derived_parts(agg_measure):
            # The prior window's counts, kept once for every derivable rate.
            row = dict(prior_counts(prior, prior_ids))
            _derive([row], agg_measure, units="_units")
            total_prev = measures.from_aggregates(agg_measure, row)
        else:
            total_prev = shared(
                "prior-total",
                {
                    "window": [_iso(prior[0]), _iso(prior[1])],
                    "ids": ids_digest(prior_ids),
                    "unit": unit,
                    "measure": agg_measure,
                },
                lambda: measures.value(
                    agg_measure, holding(prior_facts, project, agg_measure, prior)
                ),
            )
    if daily_measure:
        _row_releases(project, lens, rows, end=window[1], measure_id=measure_id)
    filters_note = None
    if filters:
        try:
            from tracer.services.topics.scope import describe_filters

            filters_note = describe_filters(filters) or None
        except ImportError:
            filters_note = None

    result = {
        "lens": lens,
        "taxonomy_version": version,
        "source": "live",
        "sample": None,
        "unit": unit,
        "unit_label": measures.unit_words(project, unit),
        # The outcome buckets in the project's words (Completed / Returned /
        # Failed on runs, Transferred on calls).
        "outcome_labels": measures.outcome_words(project, unit),
        "measure": measures.describe(project, measure_id, lens),
        "compare": {
            "mode": compared["mode"],
            "label": compared["label"],
            "start": _iso(compared["start"]),
            "end": _iso(compared["end"]),
            "marker": (
                {**compared["marker"], "at": _iso(compared["marker"]["at"])}
                if compared["marker"]
                else None
            ),
            # A Previous 30 days holding fewer days of data says how many.
            **(
                {"days_with_data": compared["days_with_data"]}
                if compared.get("days_with_data")
                else {}
            ),
        },
        "topics": rows,
        "other": other,
        "no_problem": no_problem,
        "no_feeling": no_feeling,
        "feelings": feelings,
        "totals": {
            "sessions": all_units,
            "matched_sessions": matched,
            "measure": {
                "value": total_now,
                "previous": total_prev,
                "delta": (
                    total_now - total_prev
                    if total_now is not None and total_prev is not None
                    else None
                ),
            },
        },
        "filters_note": filters_note,
        "sorting": sorting,
        "updated_at": _iso(last_sorted_at),
    }
    return result, [row["id"] for row in rows]


def _warm_releases(project, lens: str, end: datetime) -> None:
    """Which units carry each release ``_row_releases`` sets the rows
    against, worked out beside the grouped reads: neither needs the other."""
    try:
        from tracer.services.topics.release_attribution import warm_bases
    except ImportError:
        return
    warm_bases(project, lens, window=_daily_span(end))


def _row_releases(project, lens: str, rows: list[dict], *, end, measure_id) -> None:
    """Each row's ``release``: the first release the topic is clearly worse
    on (``release_attribution``, the rule every chart that names a release
    uses) over the DAILY_DAYS its daily chart draws, as ``{id, name, at}``,
    or None. The Over time view's cards draw only that release. The rule is
    read for the rows that moved the wrong way most first, as many as
    ``attribute_many`` reads; a read that fails names no release, and the list
    is kept only briefly so (``freshness.mark_missed``)."""
    for row in rows:
        row["release"] = None
    if not rows:
        return
    try:
        from tracer.services.topics.release_attribution import (
            attribute_many,
            first_attributed,
        )
    except ImportError:
        return
    sign = 1 if measures.higher_is_better(measure_id) else -1

    def drawn_change(row: dict) -> float | None:
        """The change over the days the card draws, its last week's mean
        reading against its first week's: what orders the rows when the
        period has nothing before it to compare with (Past 14D on two weeks
        of data), so the topic that fell is still read first."""
        points = [point.get("value") for point in row.get("measure_daily") or []]
        half = len(points) // 2
        first = [v for v in points[:half] if isinstance(v, int | float)]
        last = [v for v in points[half:] if isinstance(v, int | float)]
        if not first or not last:
            return None
        return sum(last) / len(last) - sum(first) / len(first)

    def worse_first(row: dict) -> tuple[int, float]:
        delta = (row.get("measure") or {}).get("delta")
        if not isinstance(delta, int | float):
            delta = drawn_change(row)
        if delta is None:
            return (1, 0.0)
        return (0, sign * float(delta))

    ordered = [row["id"] for row in sorted(rows, key=worse_first)]
    missed = f"releases:{project.id}:{lens}:{measure_id}"
    try:
        found = attribute_many(
            project,
            lens,
            ordered,
            window=(end - timedelta(days=DAILY_DAYS), end),
            measure_id=measure_id,
        )
    except Exception:  # noqa: BLE001 - the cards then draw no release
        logger.warning("topics_overview_release_unread", exc_info=True)
        freshness.mark_missed(missed)
        return
    freshness.not_missed(missed)
    for row in rows:
        release = first_attributed(found.get(row["id"]))
        if release is not None:
            row["release"] = {**release, "at": _iso(release["at"])}


# ── Daily ───────────────────────────────────────────────────────────────────
def _days(end: datetime, days: int = DAILY_DAYS) -> list[date]:
    # The window is [start, end): an end at midnight closes the day before,
    # so the series never ends on an empty day the window does not hold.
    last = (end - timedelta(microseconds=1)).astimezone(UTC).date()
    return [last - timedelta(days=offset) for offset in range(days - 1, -1, -1)]


def daily(
    project,
    lens: str,
    topic_ids: list[str],
    *,
    window,
    measure_id: str,
    unit_ids,
    with_measure: bool = True,
    under: str | None = None,
    days: int = DAILY_DAYS,
    _stamp: str | None = None,
) -> dict[str, list[dict]]:
    """{topic_id: [{"date", "sessions", "readings", "measure"}]} for the
    ``days`` days ending at the window's end (DAILY_DAYS by default),
    zero-filled (a day with no units has
    measure None). ``readings`` is how many of the day's units the measure
    was read from: all of them for an outcome, the scored ones for an eval.
    Merged topics count under the topic they went into; the lens's own Other
    topic counts hidden topics' units and unsorted ones too, as its row
    does, and a sub-topic read by itself (``under``) its own.

    ``with_measure=False`` counts the units only (every measure None): the
    assignments hold that alone, so the read never joins the facts. With
    ``_stamp`` the grouped rows are kept as ``topic_aggregates`` keeps its."""
    if not topic_ids:
        return {}
    end = window[1]
    span = (end - timedelta(days=days), end)
    measure_id = measures.parse_id(measure_id)
    agg_measure = resolved_measure(project, measure_id, span) if with_measure else None
    wanted = {str(t) for t in topic_ids}
    # The Other topic also takes the hidden and unsorted units: read them.
    other, read_ids = _read_scope(project, lens, topic_ids)
    derived = derived_parts(agg_measure)

    def grouped() -> list[dict]:
        annotations = {"n": Count("id")}
        # Its readings by themselves, beside the units a day.
        apart = agg_measure is not None and read_apart(
            project, agg_measure, span, unit_ids
        )
        if derived:
            # The counts every derivable rate reads, so one read serves them all.
            annotations.update(_rate_counts("fact__"))
        elif agg_measure and not apart:
            annotations.update(measures.aggregates(agg_measure, "fact__"))
        rows = daily_rows(
            project,
            lens,
            span=span,
            unit_ids=unit_ids,
            topic_ids=read_ids,
            annotations=annotations,
            rate_counts=bool(derived),
        )
        if agg_measure is None or not apart:
            return rows
        units = _store().assignments(
            project, lens, window=span, unit_ids=unit_ids, topic_ids=read_ids
        )
        units = holding(units, project, agg_measure, span)
        return _with_readings(rows, units, agg_measure, ("topic_id", "day"))

    if _stamp is None:
        rows = grouped()
    else:
        rows = shared_read(
            "daily",
            project,
            lens,
            {
                "end": _iso(end),
                "days": days,
                "ids": ids_digest(unit_ids),
                # The topics actually read (every one, for the Other topic).
                "topics": (
                    None if read_ids is None else sorted(str(t) for t in read_ids)
                ),
                "measure": "rate-counts" if derived else agg_measure,
            },
            grouped,
            stamp=_stamp,
        )
    _derive(rows, agg_measure)
    # As the topic's row folds; a hidden topic read by itself (no Other
    # topic read) keeps its own days.
    fold = _fold_keys(project, lens, other, fold_hidden=other is not None)
    kind = measures.kind_of(agg_measure) if agg_measure else None
    cells: dict = {}
    for row in rows:
        raw = str(row["topic_id"]) if row["topic_id"] else None
        tid = under or fold.get(raw, raw)
        if tid not in wanted:
            continue
        day = row["day"]
        cell = cells.setdefault(
            (tid, day), {"n": 0, "m_k": 0, "m_n": 0, "w": 0.0, "wn": 0}
        )
        cell["n"] += int(row.get("n") or 0)
        if kind in (measures.RATE, measures.EVAL):
            cell["m_k"] += float(row.get("m_k") or 0)
            cell["m_n"] += int(row.get("m_n") or 0)
        # A mean of topics counted as one: each weighs as many units as have a
        # reading of it.
        mean, over = (
            (row.get("m_s"), int(row.get("m_sn") or 0))
            if kind == measures.EVAL
            else (row.get("m_v"), int(row.get("m_n") or 0))
        )
        if mean is not None and over:
            cell["w"] += float(mean) * over
            cell["wn"] += over
    out: dict[str, list[dict]] = {}
    for tid in wanted:
        points = []
        for day in _days(end, days):
            cell = cells.get((tid, day))
            value, readings = None, 0
            if cell and agg_measure:
                mean = cell["w"] / cell["wn"] if cell["wn"] else None
                if kind in (measures.RATE, measures.EVAL):
                    value = measures.from_aggregates(agg_measure, {**cell, "m_s": mean})
                    readings = cell["m_n"] or cell["wn"]
                else:
                    value = mean
                    readings = cell["wn"]
            points.append(
                {
                    "date": day.isoformat(),
                    "sessions": cell["n"] if cell else 0,
                    "readings": readings,
                    "measure": value,
                }
            )
        out[tid] = points
    return out


# ── The bridge (a report run's kept units) ─────────────────────────────────
def _report_topics(run) -> dict[str, str]:
    """{category id: name} of the run's level-1 categories, without the
    unmatched ones and "Other"."""
    result = getattr(run, "result", None) or {}
    names = {}
    for category in result.get("categories") or []:
        if category.get("level") != 1:
            continue
        name = str(category.get("name") or "")
        if category.get("status") == "unmatched" or name.strip().lower() == "other":
            continue
        names[str(category.get("id"))] = name
    return names


def bridge_overview(
    project, run, lens: str, window, measure_id, unit_ids, sort
) -> dict:
    """E07 on ``source=insights_report``: the run's kept units grouped by
    their category, with the measure; no compare (a report has no before)."""
    store = _store()
    measure_id = measures.parse_id(measure_id)
    facts = list(store.report_facts(run, lens) or [])
    kept = [f for f in facts if unit_ids is None or str(f.get("unit_id")) in unit_ids]
    names = _report_topics(run)
    grouped: dict = {}
    for fact in kept:
        topic_id = fact.get("topic_id")
        key = str(topic_id) if topic_id is not None and str(topic_id) in names else None
        grouped.setdefault(key, []).append(fact)
    matched = len(kept)
    rows: list[dict] = []
    for topic_id, name in names.items():
        members = grouped.get(topic_id, [])
        outcomes = dict.fromkeys(measures.OUTCOME_BUCKETS, 0)
        for fact in members:
            bucket = measures.BUCKET_OF.get(
                str(fact.get("outcome") or "").strip().lower()
            )
            if bucket:
                outcomes[bucket] += 1
        rows.append(
            {
                "id": topic_id,
                "name": name,
                "lens": lens,
                "parent_id": None,
                "status": "active",
                "origin": "insights",
                "sessions": len(members),
                "share": _ratio(len(members), matched) or 0.0,
                "users": None,
                "outcomes": outcomes,
                "feelings": None,
                "measure": {
                    "value": measures.reduce_python(measure_id, members)
                    if members
                    else None,
                    "previous": None,
                    "delta": None,
                    "q": None,
                    "significant": False,
                },
                "cost": None,
                "sparkline": [],
                "chips": [],
                "has_children": False,
                "position": None,
                "sorting": None,
                "why": None,
            }
        )
    hib = measures.higher_is_better(measure_id)
    meta = measures.describe(project, measure_id, lens)
    sample = {
        "n": getattr(run, "sample_size", None)
        or getattr(run, "analysed_count", None)
        or len(facts),
        "as_of": _iso(
            getattr(run, "finished_at", None) or getattr(run, "created_at", None)
        ),
        "report_id": str(getattr(run, "config_id", "") or ""),
        "run_id": str(run.id),
    }
    return {
        "lens": lens,
        "taxonomy_version": None,
        "source": "insights_report",
        "sample": sample,
        "unit": "sessions",
        "unit_label": {"one": "session", "many": "sessions"},
        "outcome_labels": measures.outcome_words(project, "sessions"),
        "measure": {
            "id": measure_id,
            "label": meta["label"],
            "unit": meta["unit"],
            "higher_is_better": hib,
        },
        "compare": {
            "mode": "none",
            "label": "None",
            "start": None,
            "end": None,
            "marker": None,
        },
        "topics": sort_rows(rows, sort, hib),
        "other": {
            **other_row(lens, {}, {}, measure_id=None, matched=matched),
            "sessions": len(grouped.get(None, [])),
            "share": _ratio(len(grouped.get(None, [])), matched) or 0.0,
        },
        "no_problem": None,
        "no_feeling": None,
        "feelings": None,
        "totals": {
            "sessions": len(facts),
            "matched_sessions": matched,
            "measure": {
                "value": measures.reduce_python(measure_id, kept) if kept else None,
                "previous": None,
                "delta": None,
            },
        },
        "filters_note": None,
        "sorting": None,
        "updated_at": sample["as_of"],
    }
