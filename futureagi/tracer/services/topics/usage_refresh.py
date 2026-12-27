"""The cost and tokens of units Topics read before it counted all their spans,
or while their spans could not be read (``unit_data.USAGE_OF``): read again
from ClickHouse and written into the stored numbers, on a schedule.

Only what a unit used is read: no text, and no model, so nothing is charged
and no reading, topic or outcome changes. A unit is read once: its numbers are
marked as they are written. One whose spans are gone keeps the numbers it has,
marked as its roots' (``ROOTS``), and is not asked for again. Its hours are
marked with it (``_write``), so the hour counts follow. The pages' kept copies
are left behind (``analytics.note_moved``) once the project is read through:
left behind after every pass, its pages were each built again, with someone
waiting, every few minutes for the hours a large project takes. Meanwhile they
follow as their copies end (``freshness.MAX_AGE_S``).

A pass goes on where the last one stopped (``_Place``). At the oldest unit it
looks from the newest once more, for those stored or left since, before the
project is taken as read through.

A batch that can't be read holds back neither the older units nor the other
projects. It is halved until what is left of it can be read; a unit that can't
be read by itself is passed over for half a day (``_Place``). The projects take
turns, the one tried longest ago first, each with the time of one whole read at
least. While ClickHouse is away nothing is passed over: all of it waits.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

import structlog
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Q

from tracer.services.topics import hour_counts, unit_data

logger = structlog.get_logger(__name__)

# The units of one statement in each store.
BATCH = unit_data.BATCH
ROOTS = "roots"
# A project with nothing left to read is looked through again a day later: a
# unit read since while its spans could not be waits that long at most.
DONE_PREFIX = "topics-usage-read:v1"
DONE_S = 24 * 3600
TRIED_PREFIX = "topics-usage-tried:v1"
PLACE_PREFIX = "topics-usage-place:v1"
RUNNING_STATUSES = ("live", "backfilling", "paused_credits")
# One batch's ClickHouse read, and the least a project's turn lasts: a read that
# fails with less time than this was only cut short.
READ_MS = 30_000
WHOLE = 0.9
# The read of no unit that tells a batch at fault from ClickHouse being away.
ANSWER_MS = 10_000
# A batch that takes less of its time than this is doubled.
QUICK = 0.25
# How long a unit that can't be read by itself is passed over, how many are
# kept, and how many in a row end the project's turn.
PASSED_S = 12 * 3600
PASSED_MAX = 1000
PASSED_IN_A_ROW = 3
# A row another transaction is writing is left for the next pass: a unit being
# read again gets its numbers from that read, and nothing waits here.
WRITE_SQL = """
WITH mine AS (
  SELECT id FROM tracer_topic_session_fact
  WHERE id = ANY(%(ids)s::uuid[]) AND NOT deleted
    AND NOT jsonb_exists(metrics, %(key)s)
  FOR UPDATE SKIP LOCKED
)
UPDATE tracer_topic_session_fact AS f
SET metrics = f.metrics || p.patch::jsonb, updated_at = now()
FROM mine
JOIN unnest(%(ids)s::uuid[], %(patches)s::text[]) AS p(id, patch) ON p.id = mine.id
WHERE f.id = mine.id
"""


@dataclass
class _Place:
    """What one pass over a project leaves the next: the batch it could read,
    the units it passed over ({fact id: until when, epoch seconds}), the last
    unit it read (when it started, its fact's id; None at the end), and whether
    it wrote numbers the pages were not told of."""

    size: int
    passed: dict[str, float] = field(default_factory=dict)
    before: tuple[datetime, uuid.UUID] | None = None
    untold: bool = False

    @classmethod
    def of(cls, project_id: str) -> _Place:
        kept = cache.get(f"{PLACE_PREFIX}:{project_id}")
        if not isinstance(kept, dict):
            return cls(size=BATCH)
        now = time.time()
        before = kept.get("before")
        return cls(
            size=min(BATCH, max(1, int(kept.get("size") or BATCH))),
            passed={
                pk: until
                for pk, until in (kept.get("passed") or {}).items()
                if until > now
            },
            before=(
                (datetime.fromisoformat(before[0]), uuid.UUID(before[1]))
                if before
                else None
            ),
            untold=bool(kept.get("untold")),
        )

    def keep(self, project_id: str) -> None:
        newest = sorted(self.passed.items(), key=lambda item: item[1])[-PASSED_MAX:]
        cache.set(
            f"{PLACE_PREFIX}:{project_id}",
            {
                "size": self.size,
                "passed": dict(newest),
                # As text: a worker with a key of its own cannot read a value
                # the cache had to sign.
                "before": [self.before[0].isoformat(), str(self.before[1])]
                if self.before
                else None,
                "untold": self.untold,
            },
            DONE_S,
        )


def _unread(project, unit: str):
    from tracer.services.topics import store

    return store.facts(project, unit=unit).exclude(metrics__has_key=unit_data.USAGE_OF)


def _read(
    project_id: str,
    unit: str,
    unit_ids: list[str],
    *,
    since: datetime,
    ms: int,
    sure: bool = True,
) -> dict:
    """``unit_data.usage_for_units`` for one batch, raising when it can't be
    read in ``ms``. ``since``: when the first of them started, as stored. One
    not found from then on is looked for in every day before it is taken to have
    no span left, for that is never asked again; not so with ``sure`` False."""
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.topics.store import canonical_unit_id

    deadline = ReadDeadline.start(ms)
    with get_reader() as reader:
        read = (
            reader.usage_by_trace_ids
            if unit == unit_data.TRACES
            else reader.usage_by_session_ids
        )
        found = read(
            unit_ids,
            project_id=project_id,
            since=since - unit_data.USAGE_SLACK,
            deadline=deadline,
        )
        missing = [unit_id for unit_id in unit_ids if unit_id not in found]
        if missing and sure:
            found = {
                **found,
                **read(missing, project_id=project_id, deadline=deadline),
            }
    return {canonical_unit_id(key): used for key, used in found.items()}


def _answers(project_id: str, unit: str) -> bool:
    """Whether ClickHouse answers the same read of a unit there is none of."""
    try:
        _read(
            project_id,
            unit,
            [str(uuid.uuid4())],
            since=datetime.now(UTC),
            ms=ANSWER_MS,
            sure=False,
        )
    except Exception:  # noqa: BLE001 - it does not, whatever the reason
        return False
    return True


def _write(project_id: str, patches: dict[str, dict], started) -> int:
    """Writes the units' numbers, and has the hours they ``started`` in counted
    again whether or not a number changed: a unit without them was stored by
    an older version, whose hour counts may hold an older rule too (one
    answered 'none' was counted as having had a problem)."""
    ids = sorted(patches)
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                WRITE_SQL,
                {
                    "ids": ids,
                    "patches": [json.dumps(patches[i]) for i in ids],
                    "key": unit_data.USAGE_OF,
                },
            )
            written = int(cursor.rowcount)
        hour_counts.mark_units(project_id, started)
    return written


def refresh(project, unit: str, *, until: float | None = None) -> dict:
    """Reads the project's units again, newest first and from where the last
    pass stopped, until none is left or ``until`` (``time.monotonic``). Returns
    ``{"read", "left"}``: how many were written, and whether some may be left.
    One passed over is not: it is asked for again when the project is next
    looked through."""
    from tracer.services.topics import analytics

    pid = str(project.pk)
    place = _Place.of(pid)
    # Whether units newer than where this pass begins are still to be looked for.
    resumed = place.before is not None
    # A size that failed in this pass is not tried again in it.
    most = BATCH
    in_a_row = 0
    written = 0
    left = False
    try:
        while True:
            ms = READ_MS
            if until is not None:
                ms = min(ms, int((until - time.monotonic()) * 1000))
            if ms <= 0:
                left = True
                break
            units = _unread(project, unit)
            if place.passed:
                units = units.exclude(pk__in=list(place.passed))
            if place.before is not None:
                started_at, pk = place.before
                # An index is read from a bound on its own column, never from
                # an OR: with that alone, every unit read already is walked
                # past again for each batch.
                units = units.filter(
                    Q(started_at__lt=started_at) | Q(started_at=started_at, pk__lt=pk),
                    started_at__lte=started_at,
                )
            batch = list(
                units.order_by("-started_at", "-pk").values_list(
                    "started_at", "pk", "unit_id"
                )[: place.size]
            )
            if not batch:
                place.before = None
                if not resumed:
                    break
                resumed = left = False
                continue
            began = time.monotonic()
            try:
                found = _read(
                    pid,
                    unit,
                    [unit_id for _, _, unit_id in batch],
                    since=batch[-1][0],
                    ms=ms,
                )
            except Exception:  # noqa: BLE001 - what to do with it is decided here
                logger.warning(
                    "topics_usage_batch_unread",
                    project_id=pid,
                    units=len(batch),
                    ms=ms,
                    exc_info=True,
                )
                if ms < WHOLE * READ_MS or not _answers(pid, unit):
                    left = True
                    break
                if len(batch) > 1:
                    place.size = most = len(batch) // 2
                    continue
                # What the larger batches failed on is found: the next may grow.
                most = BATCH
                started_at, pk, _ = batch[0]
                place.passed[str(pk)] = time.time() + PASSED_S
                hour_counts.mark_units(pid, [started_at])
                in_a_row += 1
                if in_a_row >= PASSED_IN_A_ROW:
                    left = True
                    break
                continue
            if time.monotonic() - began < QUICK * READ_MS / 1000:
                place.size = max(place.size, min(most, place.size * 2))
            in_a_row = 0
            place.before = (batch[-1][0], batch[-1][1])
            done = _write(
                pid,
                {
                    str(pk): (
                        unit_data.usage_metrics(found[unit_id])
                        if unit_id in found
                        else {unit_data.USAGE_OF: ROOTS}
                    )
                    for _, pk, unit_id in batch
                },
                [started_at for started_at, _, _ in batch],
            )
            written += done
            left = left or done < len(batch)
    except Exception:  # noqa: BLE001 - the rest waits for the next pass
        logger.exception("topics_usage_refresh_failed", project_id=pid)
        left = True
    place.untold = place.untold or written > 0
    if place.untold and not left:
        analytics.note_moved(project)
        place.untold = False
    place.keep(pid)
    if written or place.passed:
        logger.info(
            "topics_usage_read",
            project_id=pid,
            units=written,
            passed_over=len(place.passed),
            left=left,
        )
    return {"read": written, "left": left}


def refresh_all(seconds: float) -> dict:
    """One scheduled pass over the projects whose Topics is on and that have
    not been looked through in the last DONE_S, for ``seconds`` and what the
    last of them takes. Returns ``{"projects", "read", "left"}``."""
    from tracer.models.topics import TopicConfig

    until = time.monotonic() + seconds
    configs = TopicConfig.no_workspace_objects.filter(
        enabled=True, status__in=RUNNING_STATUSES, project__deleted=False
    ).select_related("project")
    waiting = [
        config
        for config in configs.order_by("created_at")
        if not cache.get(f"{DONE_PREFIX}:{config.project_id}")
    ]
    tried_at = cache.get_many([f"{TRIED_PREFIX}:{c.project_id}" for c in waiting])
    waiting.sort(key=lambda c: tried_at.get(f"{TRIED_PREFIX}:{c.project_id}", 0.0))
    totals = {"projects": len(waiting), "read": 0, "left": 0}
    for index, config in enumerate(waiting):
        # An equal share of what is left of the pass, so that a project with
        # millions of units holds no other one back, and time for a whole read
        # at least: those the pass does not reach come first in the next.
        now = time.monotonic()
        if now >= until:
            totals["left"] += len(waiting) - index
            break
        share = max(READ_MS / 1000, (until - now) / (len(waiting) - index))
        cache.set(f"{TRIED_PREFIX}:{config.project_id}", time.time(), 2 * DONE_S)
        unit = getattr(config, "unit", None) or unit_data.SESSIONS
        done = refresh(config.project, unit, until=now + share)
        totals["read"] += done["read"]
        totals["left"] += int(done["left"])
        if not done["left"]:
            cache.set(f"{DONE_PREFIX}:{config.project_id}", True, DONE_S)
    return totals
