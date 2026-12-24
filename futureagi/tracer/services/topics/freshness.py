"""How old what a Topics page shows may be, and how long an answer short of a
part is kept.

A page (the Topics list, its change cards, a topic page, All projects) is
kept, and so are the reads it is made of: the grouped reads the pages share,
the release a drop follows, a card on another page. Were each kept for its
own life alone, a page kept from a copy kept from a copy would show numbers
older than any of them allows, and one built past a part that could not be
read would stay short of it long after the part can be read again. So:

- a build notes when the oldest thing in it was read (``building``): its own
  start, or the moment a kept read it used was read (``note``);
- it notes the parts it had to do without too (``mark_degraded``), its own
  and those of the copies it used;
- what is kept from a build carries both (``Build.entry``), and whoever uses
  the copy notes both again (``note_kept``);
- it is kept for the shorter of its two limits (``Build.life``): nothing is
  shown more than MAX_AGE_S after it was read, however many copies it went
  through, and an answer short of a part is kept DEGRADED_CACHE_S at most, and
  no page is while its last build, a whole one, can be shown
  (``analytics.short_of_last``).

``fresh`` is for a read that is to leave the page as it is now in the cache
(a read ahead, a card built for another page's rows), or that nobody makes
again for the newer one (a script's): inside it no page answers with its last
build (``analytics.serve_last``).

A build and ``fresh`` are the context's own, so the threads a build reads in
(``analytics.prefetch``) note into the same build.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import structlog

logger = structlog.get_logger(__name__)

# Nothing a page shows was read longer ago than this.
MAX_AGE_S = 900
# A copy goes at this part of what its numbers have left, so a page's last
# build is still there to show while the next one is read.
COPY_PART = 2 / 3
# An answer built past a part that could not be read (``mark_degraded``) is
# kept only this long: enough for the reads that waited on it.
DEGRADED_CACHE_S = 30
# How long a part that could not be read is remembered (``mark_missed``).
MISSED_PREFIX = "topics-missed:v1"
MISSED_S = 600


class Build:
    """What one build reads: ``since``, when the oldest of it was read
    (``time.time()``), and ``degraded``, the parts it did without because
    they could not be read now."""

    def __init__(self) -> None:
        self.since = time.time()
        self.degraded: list[str] = []
        self._lock = threading.Lock()

    def note(self, at: float) -> None:
        with self._lock:
            self.since = min(self.since, at)

    def life(self, seconds: int, *, part: float = COPY_PART) -> int:
        """How long to keep a copy of the build that would be kept for
        ``seconds``: the shorter of what is left of it (``part`` of that) and,
        for one short of a part, DEGRADED_CACHE_S. 0, not at all, once
        nothing is left."""
        wanted = min(seconds, DEGRADED_CACHE_S) if self.degraded else seconds
        return min(wanted, int(left(self.since) * part))

    def entry(self, **kept) -> dict:
        """``kept`` as a copy of the build holds it: with ``at``, when the
        oldest of it was read, and ``degraded``, the parts it is short of
        (left out when there are none). ``note_kept`` reads both."""
        entry = {**kept, "at": self.since}
        if self.degraded:
            entry["degraded"] = sorted(set(self.degraded))
        return entry


_build: ContextVar[Build | None] = ContextVar("topics_build", default=None)
_fresh: ContextVar[bool] = ContextVar("topics_fresh", default=False)


@contextmanager
def building() -> Iterator[Build]:
    """What is read inside is one build. It is a part of the build around
    it, if any, which is then no newer than this one, and short of the same
    parts."""
    outer = _build.get()
    build = Build()
    token = _build.set(build)
    try:
        yield build
    finally:
        _build.reset(token)
        if outer is not None:
            outer.note(build.since)
            outer.degraded.extend(build.degraded)


@contextmanager
def apart() -> Iterator[None]:
    """What is read inside is no part of the build around it: it is shown
    with the page but not kept with it."""
    token = _build.set(None)
    try:
        yield
    finally:
        _build.reset(token)


def note(at: float) -> None:
    """The build uses something read at ``at`` (``time.time()``)."""
    build = _build.get()
    if build is not None:
        build.note(at)


def note_within(seconds: float) -> None:
    """The build uses a copy kept for ``seconds`` at most, which does not
    say when it was read: as old as it can be."""
    note(time.time() - seconds)


def note_kept(entry: dict, seconds: float) -> None:
    """The build uses ``entry``, kept for ``seconds`` at most, which says
    when it was read under ``at`` (one kept before copies did does not) and
    what it is short of under ``degraded``."""
    at = entry.get("at")
    if isinstance(at, int | float):
        note(float(at))
    else:
        note_within(seconds)
    if entry.get("degraded"):
        mark_degraded(*entry["degraded"])


def note_units(unit_ids) -> None:
    """The build is of the units a hub filter keeps (``scope.UnitIds``), so
    it is no newer than they are (``read_at``): for an answer that is not
    kept under the ids themselves (``analytics.ids_digest``), which would
    leave it behind once they are read again."""
    read_at = getattr(unit_ids, "read_at", None)
    if read_at is not None:
        note(read_at)


def note_unread(exc: BaseException) -> None:
    """The build goes without a part, as reading it raised ``exc``. It is
    marked when another read may find the part: this one ran out of time, as
    the error says (``passing``, the read's name: ``mark_missed``)."""
    passing = getattr(exc, "passing", None)
    if passing:
        mark_missed(passing)
    elif isinstance(exc, TimeoutError):
        mark_degraded("out_of_time")


def mark_missed(what: str) -> None:
    """The build goes without ``what``, which could not be read now. It is
    marked (``mark_degraded``) while the miss is new. A part still missing
    when the answer short of it has gone is taken to stay so (filters no read
    of the window has time for, a project whose topics always fail): the next
    answer is kept as a whole one, a page's last build with it, and not read
    again every DEGRADED_CACHE_S for nothing. Once ``what`` has been read
    (``not_missed``), and after MISSED_S, a miss is new again."""
    from django.core.cache import cache

    key = f"{MISSED_PREFIX}:{what}"
    now = time.time()
    first = None
    try:
        first = cache.get(key)
        if first is None:
            cache.set(key, now, MISSED_S)
    except Exception:  # noqa: BLE001 - nothing is kept in an outage anyway
        logger.warning("topics_miss_not_kept", exc_info=True)
    if first is None or now - first <= DEGRADED_CACHE_S:
        mark_degraded("missed")


def not_missed(what: str) -> None:
    """``what`` was read just now, so a miss of it before (``mark_missed``)
    was a passing one, and says nothing of the next."""
    from django.core.cache import cache

    try:
        cache.delete(f"{MISSED_PREFIX}:{what}")
    except Exception:  # noqa: BLE001 - it goes by itself after MISSED_S
        logger.warning("topics_miss_not_forgotten", exc_info=True)


def mark_degraded(*reasons: str) -> None:
    """The build answers without a part it could not read now, so what is
    kept from it is kept only DEGRADED_CACHE_S. Only for a part another read
    may find; one that is never there (an id nothing reads) is a settled
    answer. It does nothing outside a build."""
    build = _build.get()
    if build is not None:
        build.degraded.extend(reasons or ("degraded",))


def short() -> bool:
    """Whether the build under way is short of a part (``mark_degraded``)."""
    build = _build.get()
    return build is not None and bool(build.degraded)


def left(at: float) -> int:
    """For how many more seconds something read at ``at`` may be shown."""
    return max(0, int(MAX_AGE_S - (time.time() - at)))


def life(seconds: int) -> int:
    """How long to keep a copy of the build under way that would be kept for
    ``seconds`` (``Build.life``)."""
    return (_build.get() or Build()).life(seconds)


def entry(**kept) -> dict:
    """``kept`` as a copy of the build under way holds it (``Build.entry``)."""
    return (_build.get() or Build()).entry(**kept)


@contextmanager
def fresh() -> Iterator[None]:
    """Every page read inside is the page as it is now, kept for the reads
    after it: never its last build."""
    token = _fresh.set(True)
    try:
        yield
    finally:
        _fresh.reset(token)


def wanted() -> bool:
    """Whether the read is inside ``fresh``."""
    return _fresh.get()
