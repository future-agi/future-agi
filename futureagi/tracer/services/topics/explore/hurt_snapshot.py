"""Who is hit hardest, worked out ahead for the Topics landing (E19 ``hurt``).

``hurt`` caches a read by its exact window, and the landing's window ends on
a new 30-second stamp, so a cold open of the card runs the full attribute
scan. The topic sweep therefore works out the landing's default reads ahead:
live Topics, Past 7D, no hub filters, no topic, the default attributes, and
each lens's default measure (``error_share`` in basic mode). One copy is kept
per project, rows lens, measure and span.

``hurt.compute`` serves a copy while its window ends within 15 minutes of
the request's and the lens's topics (ids, names, status, expected hand-off)
are unchanged. Anything else is read on request, as before. Serving a copy
writes nothing to ``hurt``'s own cache.

The landing's window ends on the next whole hour, so the sweep reads that
window (``windows_ahead``), and within NEXT_HOUR_S of the hour the next
hour's too. Copies are kept per hour (the window's end, to the nearest
hour), so the next hour's copy never replaces the one still being read.

Copies live in the shared cache, never in the database: they are derived and
short-lived, and a lost copy only means the read runs on request. Only a
project whose landing was read in the last 7 days is warmed, at most every 5
minutes: the sweep asks ``warm_due`` before it starts a warm, and each read
leaves an attempt stamp for 5 minutes before it starts, so a read that
failed, was cut short or could not draw is not tried again on every pass.
One warm has WARM_DEADLINE_S for all its reads together, well inside the
step's own time limit; each read gets an even share of what is left.

Not an Explore view: it stays out of ``explore.VIEWS``. ``hurt`` is imported
inside ``warm_project`` only, since ``hurt`` imports this module.
"""

from __future__ import annotations

import hashlib
import time
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict, cast

import structlog
from django.core.cache import cache
from django.utils import timezone

from tracer.services.topics import freshness, night, pg_memory
from tracer.services.topics.explore import MAP_ONLY_LENS, rows_lens

logger = structlog.get_logger(__name__)

# v2: rows are top-level topics only (a sub-topic counts under its topic).
# v3: one copy per hour the window ends on.
PREFIX = "topics-explore-hurt-snapshot:v3"
# The spans worked out ahead: the landing's default period.
SPANS_DAYS = (7,)
# A copy serves a request whose window ends within 15 minutes of its own.
MAX_AGE_S = 900
# The sweep works a copy out again once it is this old.
REFRESH_S = 300
TTL_S = 1800
# How far a request's span may be from SPANS_DAYS and still be served.
SPAN_SLACK_S = 60
VIEWED_PREFIX = "topics-explore-hurt-viewed:v1"
VIEWED_TTL_S = 7 * 86400
# A warm started in the last REFRESH_S (per project), and a read tried in the
# last REFRESH_S (per copy): neither runs again until it has passed.
WARMED_PREFIX = "topics-explore-hurt-warmed:v1"
ATTEMPT_PREFIX = "topics-explore-hurt-attempt:v2"
# Within this long before the hour, the next hour's window is read too, so
# the first landing read after the hour finds its copy.
NEXT_HOUR_S = 600
# The most split time one read gets; a read on request stops at 10 s.
WARM_BUDGET_S = 120
# All of one warm's reads together, the reads of the units included. It
# stays a minute inside the sweep step's 5-minute limit, which a split
# already running when it passes may still use.
WARM_DEADLINE_S = 240
# A read with less than this left would only come back cut short.
WARM_MIN_LEFT_S = 20
STORED_STATES = ("ok", "weak")
BASIC_MEASURE = "error_share"
BASIC_MODE = "basic"
FEEL_LENS = "feel"


class HurtSnapshot(TypedDict):
    """One copy: the window it read (ISO 8601), when it was worked out, the
    digest of the lens's topics it read, and the view's result."""

    start: str
    end: str
    computed_at: str
    topics: str
    result: dict[str, Any]


def _sha1(text: str) -> str:
    return hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def hour_slot(end: datetime) -> str:
    """The hour a window's end is nearest to (ISO 8601): the copy it reads
    is kept under that hour."""
    rounded = _aware(end) + timedelta(minutes=30)
    return rounded.replace(minute=0, second=0, microsecond=0).isoformat()


def key(
    project_id: object, row_lens: str, measure_id: str, days: int, end: datetime
) -> str:
    """The cache key of one copy: per hour its window ends on. It names the
    measure the request asked for, not the one ``hurt`` falls back to: a
    forced measure says so in the copy's scope tag."""
    measure = _sha1(str(measure_id))
    return f"{PREFIX}:{project_id}:{row_lens}:{days}:{measure}:{hour_slot(end)}"


def _viewed_key(project_id: object) -> str:
    return f"{VIEWED_PREFIX}:{project_id}"


def _warmed_key(project_id: object) -> str:
    return f"{WARMED_PREFIX}:{project_id}"


def _attempt_key(
    project_id: object, row_lens: str, measure_id: str, days: int, end: datetime
) -> str:
    measure = _sha1(str(measure_id))
    return f"{ATTEMPT_PREFIX}:{project_id}:{row_lens}:{days}:{measure}:{hour_slot(end)}"


def windows_ahead(now: datetime, days: int) -> list[tuple[datetime, datetime]]:
    """The windows of ``days`` the landing reads now: to the next whole hour
    (now itself on the hour), and within NEXT_HOUR_S before it, to the hour
    after as well."""
    now = _aware(now)
    hour = now.replace(minute=0, second=0, microsecond=0)
    end = hour + timedelta(hours=1) if now > hour else hour
    ends = [end]
    if 0 < (end - now).total_seconds() <= NEXT_HOUR_S:
        ends.append(end + timedelta(hours=1))
    return [(e - timedelta(days=days), e) for e in ends]


def _parse(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def span_days(window) -> int | None:
    """The SPANS_DAYS value the window spans, within SPAN_SLACK_S; else
    None."""
    start, end = window
    seconds = (_aware(end) - _aware(start)).total_seconds()
    for days in SPANS_DAYS:
        if abs(seconds - days * 86400) <= SPAN_SLACK_S:
            return days
    return None


def topics_digest(project, row_lens: str) -> str:
    """A digest of the lens's topics (id, name, status, parent, expected
    hand-off), ordered by id, and the lens's newest edit (a session moved by
    hand changes no topic row). It is read from the rows, so it catches
    renames and merges however they were written, queryset.update()
    included. Sorting fields stay out, so automatic sorting keeps the copy."""
    from tracer.models.topics import Topic
    from tracer.services.topics import analytics

    rows = (
        night.in_sight(Topic.objects.filter(project=project, lens=row_lens))
        .order_by("id")
        .values_list("id", "name", "status", "parent_id", "expected_handoff")
    )
    digest = hashlib.sha1(usedforsecurity=False)
    for topic_id, name, status, parent_id, handoff in rows:
        line = f"{topic_id}\x1f{name}\x1f{status}\x1f{parent_id}"
        digest.update(f"{line}\x1f{bool(handoff)}\x1e".encode())
    edit = analytics.newest_edit(project, row_lens)
    digest.update(f"edit\x1f{edit}".encode())
    return digest.hexdigest()


# --------------------------------------------------------------------------
# Landing reads
# --------------------------------------------------------------------------


def mark_viewed(project_id: object) -> None:
    """Notes that the project's landing was read; the sweep warms it for the
    next 7 days. A cache outage only skips the warm."""
    try:
        cache.set(_viewed_key(project_id), timezone.now().isoformat(), VIEWED_TTL_S)
    except Exception:  # noqa: BLE001 - never fails the landing's read
        logger.warning("topics_hurt_viewed_unwritable", exc_info=True)


def viewed(project_id: object) -> bool:
    """Whether the project's landing was read in the last 7 days."""
    try:
        return cache.get(_viewed_key(project_id)) is not None
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_hurt_viewed_unreadable", exc_info=True)
        return False


def warm_due(project_id: object) -> bool:
    """Whether the sweep should start a warm of the project now: its landing
    was read in the last 7 days and no warm of it started in the last
    REFRESH_S. One cache read; a cache outage only skips the warm."""
    viewed_key, warmed_key = _viewed_key(project_id), _warmed_key(project_id)
    try:
        found = cache.get_many([viewed_key, warmed_key])
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_hurt_viewed_unreadable", exc_info=True)
        return False
    return found.get(viewed_key) is not None and found.get(warmed_key) is None


# --------------------------------------------------------------------------
# Copies
# --------------------------------------------------------------------------


def _read(snapshot_key: str) -> HurtSnapshot | None:
    try:
        found = cache.get(snapshot_key)
    except Exception:  # noqa: BLE001 - a cache outage reads on request
        logger.warning("topics_hurt_snapshot_unreadable", exc_info=True)
        return None
    if not isinstance(found, dict) or not isinstance(found.get("result"), dict):
        return None
    return cast(HurtSnapshot, found)


def lookup(project, *, row_lens: str, measure_id: str, window) -> dict | None:
    """The copy that serves this default-scope read, with ``extra.as_of``
    set to when it was worked out (the window it read may end on the next
    hour); None when there is none: another span, no copy, a copy whose
    window ends over 15 minutes from the request's, or one whose topics
    changed since."""
    days = span_days(window)
    if days is None:
        return None
    snapshot = _read(key(project.id, row_lens, measure_id, days, window[1]))
    if snapshot is None:
        return None
    end = _parse(snapshot.get("end"))
    if end is None or abs((_aware(window[1]) - end).total_seconds()) > MAX_AGE_S:
        return None
    # Only now the database: a miss above never reads it.
    try:
        digest = topics_digest(project, row_lens)
    except Exception:  # noqa: BLE001 - an unreadable digest reads on request
        logger.warning(
            "topics_hurt_snapshot_digest_failed",
            project_id=str(project.id),
            exc_info=True,
        )
        return None
    if digest != snapshot.get("topics"):
        return None
    result = dict(snapshot["result"])
    extra = result.get("extra")
    computed = _parse(snapshot.get("computed_at"))
    # Explore's own copy of the card is no newer than the snapshot in it.
    if computed:
        freshness.note(computed.timestamp())
    else:
        freshness.note_within(TTL_S)
    as_of = min(computed, end).isoformat() if computed else snapshot["end"]
    result["extra"] = {
        **(extra if isinstance(extra, dict) else {}),
        "as_of": as_of,
    }
    return result


def store(
    project,
    *,
    row_lens: str,
    measure_id: str,
    window,
    result: dict,
    topics: str,
    computed_at: datetime | None = None,
) -> HurtSnapshot | None:
    """Keeps a copy for TTL_S; None when the window spans no SPANS_DAYS value
    or the cache refuses it."""
    days = span_days(window)
    if days is None:
        return None
    start, end = window
    snapshot: HurtSnapshot = {
        "start": _aware(start).isoformat(),
        "end": _aware(end).isoformat(),
        "computed_at": _aware(computed_at or timezone.now()).isoformat(),
        "topics": topics,
        "result": result,
    }
    try:
        cache.set(key(project.id, row_lens, measure_id, days, end), snapshot, TTL_S)
    except Exception:  # noqa: BLE001 - a cache outage reads on request
        logger.warning("topics_hurt_snapshot_unwritable", exc_info=True)
        return None
    return snapshot


# --------------------------------------------------------------------------
# Warming
# --------------------------------------------------------------------------


def _lens_ids(config) -> list[str]:
    """The lenses the landing offers: the enabled, non-map lenses of the
    config, else the built-in three; never "did"."""
    from tracer.serializers.topics import BUILTIN_LENSES

    stored = list(getattr(config, "lenses", None) or []) or list(BUILTIN_LENSES)
    ids: list[str] = []
    for lens in stored:
        if isinstance(lens, dict):
            if not bool(lens.get("enabled", True)) or lens.get("map_only"):
                continue
            lens_id = str(lens.get("id") or "")
        else:
            lens_id = str(lens or "")
        if lens_id and lens_id != MAP_ONLY_LENS and lens_id not in ids:
            ids.append(lens_id)
    return ids


def _default_measure(project, lens: str, basic: bool) -> str:
    """The measure the landing opens a lens with: error share in basic mode,
    else the lens's catalog default, else the built-in default."""
    if basic:
        return BASIC_MEASURE
    from tracer.services.topics import measures

    try:
        default = (measures.catalog(project, lens) or {}).get("default")
    except Exception:  # noqa: BLE001 - the built-in default stands in
        logger.warning(
            "topics_hurt_snapshot_catalog_failed",
            project_id=str(project.id),
            lens=lens,
            exc_info=True,
        )
        default = None
    return str(default) if default else measures.default_for(lens)


def targets(project, config) -> list[tuple[str, str]]:
    """(rows lens, measure) for each read the landing opens Who is hit
    hardest with, each once: lenses that share rows and a default measure
    share one copy. Basic mode has no feel lens."""
    basic = getattr(config, "reading_mode", "") == BASIC_MODE
    found: list[tuple[str, str]] = []
    for lens in _lens_ids(config):
        if basic and lens == FEEL_LENS:
            continue
        target = (rows_lens(lens), _default_measure(project, lens, basic))
        if target not in found:
            found.append(target)
    return found


def _storable(result: object) -> bool:
    """Only a drawn, complete answer is kept: never one cut short by the
    time budget, one still sorting, or one that could not be drawn."""
    if not isinstance(result, dict) or result.get("state") not in STORED_STATES:
        return False
    extra = result.get("extra")
    return not (isinstance(extra, dict) and extra.get("partial"))


def _fresh(
    snapshot: HurtSnapshot | None,
    digest: str,
    now: datetime,
    stands: night.Standing | None = None,
) -> bool:
    """Whether the copy need not be read again yet: for nearly as long as it is
    kept while a nightly run holds it as it is (``night``), and not at all from
    before its end, when it moved sessions between the topics."""
    if snapshot is None or snapshot.get("topics") != digest:
        return False
    computed = _parse(snapshot.get("computed_at"))
    if computed is None:
        return False
    if stands is not None and computed.timestamp() < stands.since:
        return False
    age = (_aware(now) - computed).total_seconds()
    held = stands is not None and stands.holds(computed.timestamp())
    return age < (TTL_S - REFRESH_S if held else REFRESH_S)


def _tried(
    project_id: object, row_lens: str, measure_id: str, days: int, end: datetime
) -> bool:
    """Whether a warm tried this read (of the window ending at ``end``) in
    the last REFRESH_S, kept or not. A cache outage reads as tried: nothing
    could be kept anyway."""
    try:
        stamp = cache.get(_attempt_key(project_id, row_lens, measure_id, days, end))
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_hurt_snapshot_attempt_unreadable", exc_info=True)
        return True
    return stamp is not None


def _claim(
    project_id: object,
    row_lens: str,
    measure_id: str,
    days: int,
    end: datetime,
    now: datetime,
    *,
    force: bool,
) -> bool:
    """Stamps the read as tried for REFRESH_S before it starts; False when
    another warm stamped it first (or the cache refuses), so it is left
    alone. ``force`` stamps it whatever is there."""
    stamp_key = _attempt_key(project_id, row_lens, measure_id, days, end)
    stamp = _aware(now).isoformat()
    try:
        if force:
            cache.set(stamp_key, stamp, REFRESH_S)
            return True
        return bool(cache.add(stamp_key, stamp, REFRESH_S))
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_hurt_snapshot_attempt_unwritable", exc_info=True)
        return False


def note_warmed(project_id: object, now: datetime) -> None:
    """Holds the project's next warm back for REFRESH_S (``warm_due`` is
    False until then). Called when a warm starts, and by the sweep when the
    project may not be warmed, so that check is not repeated every pass."""
    try:
        cache.set(_warmed_key(project_id), _aware(now).isoformat(), REFRESH_S)
    except Exception:  # noqa: BLE001 - a cache outage only skips the warm
        logger.warning("topics_hurt_warmed_unwritable", exc_info=True)


Due = tuple[str, str, int, tuple[datetime, datetime], str]


def _due(project, config, now: datetime, *, force: bool) -> list[Due]:
    """(rows lens, measure, span, window, topics digest) of each read to
    work out now, the hour's windows first (``windows_ahead``): no copy for
    that hour younger than REFRESH_S on unchanged topics, and not tried in
    the last REFRESH_S, unless ``force``. The digest is read before the
    work: topics that change meanwhile leave a copy that no longer matches,
    never a stale one that does."""
    due: list[Due] = []
    stands = night.standing(project)
    digests: dict[str, str | None] = {}
    wanted = targets(project, config)
    for days in SPANS_DAYS:
        for window in windows_ahead(now, days):
            end = window[1]
            for row_lens, measure_id in wanted:
                if row_lens not in digests:
                    try:
                        digests[row_lens] = topics_digest(project, row_lens)
                    except Exception:  # noqa: BLE001 - that read stays on request
                        logger.exception(
                            "topics_hurt_snapshot_warm_failed",
                            project_id=str(project.id),
                            row_lens=row_lens,
                            measure_id=measure_id,
                        )
                        digests[row_lens] = None
                digest = digests[row_lens]
                if digest is None:
                    continue
                snapshot_key = key(project.id, row_lens, measure_id, days, end)
                if not force and (
                    _tried(project.id, row_lens, measure_id, days, end)
                    or _fresh(_read(snapshot_key), digest, now, stands)
                ):
                    continue
                due.append((row_lens, measure_id, days, window, digest))
    return due


@pg_memory.parallel_fallback()
def warm_project(project, config, now: datetime, *, force: bool = False) -> int:
    """Works out the landing's default reads ahead and keeps them; the number
    of copies kept. A copy younger than REFRESH_S on unchanged topics, or a
    read tried in the last REFRESH_S, is left as it is unless ``force``.

    All the reads share WARM_DEADLINE_S: each gets an even share of what is
    left, the read of its units included, so one large read never takes the
    others' time; none starts with less than WARM_MIN_LEFT_S left, and one
    that does not start is not stamped, so the next warm reads it. One
    read's failure never stops the others."""
    from tracer.services.topics.explore import hurt

    deadline = time.monotonic() + WARM_DEADLINE_S
    note_warmed(project.id, now)
    due = _due(project, config, now, force=force)
    warmed = 0
    for index, (row_lens, measure_id, days, window, digest) in enumerate(due):
        mark = time.monotonic()
        left = deadline - mark
        if left < WARM_MIN_LEFT_S:
            logger.info(
                "topics_hurt_snapshot_warm_out_of_time",
                project_id=str(project.id),
                not_read=len(due) - index,
            )
            break
        end = window[1]
        if not _claim(project.id, row_lens, measure_id, days, end, now, force=force):
            continue
        try:
            result = hurt.precompute(
                project,
                row_lens=row_lens,
                measure_id=measure_id,
                window=window,
                budget_s=WARM_BUDGET_S,
                deadline=mark + left / (len(due) - index),
            )
        except Exception:  # noqa: BLE001 - that read stays on request
            logger.exception(
                "topics_hurt_snapshot_warm_failed",
                project_id=str(project.id),
                row_lens=row_lens,
                measure_id=measure_id,
            )
            continue
        if not _storable(result):
            # Stamped above, so it is not read again for REFRESH_S.
            logger.info(
                "topics_hurt_snapshot_not_kept",
                project_id=str(project.id),
                row_lens=row_lens,
                state=result.get("state"),
            )
            continue
        kept = store(
            project,
            row_lens=row_lens,
            measure_id=measure_id,
            window=window,
            result=result,
            topics=digest,
            computed_at=now,
        )
        if kept is not None:
            warmed += 1
    return warmed
