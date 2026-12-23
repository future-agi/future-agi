"""The cost and tokens of units Topics read before it counted all their spans,
or while their spans could not be read (``unit_data.USAGE_OF``): read again
from ClickHouse and written into the stored numbers, on a schedule.

Only what a unit used is read: no text, and no model, so nothing is charged
and no reading, topic or outcome changes. A unit is read once: its numbers are
marked as they are written. One whose spans are gone keeps the numbers it has,
marked as its roots' (``ROOTS``), and is not asked for again. Its hours are
marked with it (``_write``), so the hour counts follow, and the pages' kept
copies are left behind (``analytics.note_moved``).
"""

from __future__ import annotations

import json
import time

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
RUNNING_STATUSES = ("live", "backfilling", "paused_credits")
# One batch's ClickHouse read.
READ_MS = 30_000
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


def _unread(project, unit: str):
    from tracer.services.topics import store

    return store.facts(project, unit=unit).exclude(metrics__has_key=unit_data.USAGE_OF)


def _read(project_id: str, unit: str, unit_ids: list[str]) -> dict:
    """``unit_data.usage_for_units`` for one batch, raising when it can't be
    read: a unit missing from the answer has no span left."""
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.topics.store import canonical_unit_id

    deadline = ReadDeadline.start(READ_MS)
    with get_reader() as reader:
        read = (
            reader.usage_by_trace_ids
            if unit == unit_data.TRACES
            else reader.usage_by_session_ids
        )
        found = read(unit_ids, project_id=project_id, deadline=deadline)
    return {canonical_unit_id(key): used for key, used in found.items()}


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
    """Reads the project's units again, newest first, until none is left or
    ``until`` (``time.monotonic``). Returns ``{"read", "left"}``: how many were
    written, and whether some may be left."""
    from tracer.services.topics import analytics

    pid = str(project.pk)
    written = 0
    left = False
    before = None
    try:
        while True:
            if until is not None and time.monotonic() >= until:
                left = True
                break
            units = _unread(project, unit)
            if before is not None:
                units = units.filter(
                    Q(started_at__lt=before[0])
                    | Q(started_at=before[0], pk__lt=before[1])
                )
            batch = list(
                units.order_by("-started_at", "-pk").values_list(
                    "started_at", "pk", "unit_id"
                )[:BATCH]
            )
            if not batch:
                break
            before = (batch[-1][0], batch[-1][1])
            found = _read(pid, unit, [unit_id for _, _, unit_id in batch])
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
    if written:
        analytics.note_moved(project)
        logger.info("topics_usage_read", project_id=pid, units=written, left=left)
    return {"read": written, "left": left}


def refresh_all(seconds: float) -> dict:
    """One scheduled pass over every project whose Topics is on and that has
    not been looked through in the last DONE_S. Returns ``{"projects", "read",
    "left"}``."""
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
    totals = {"projects": len(waiting), "read": 0, "left": 0}
    for index, config in enumerate(waiting):
        # An equal share of what is left of the pass, so that a project with
        # millions of units holds no other one back.
        now = time.monotonic()
        share = max(0.0, until - now) / (len(waiting) - index)
        unit = getattr(config, "unit", None) or unit_data.SESSIONS
        done = refresh(config.project, unit, until=now + share)
        totals["read"] += done["read"]
        totals["left"] += int(done["left"])
        if not done["left"]:
            cache.set(f"{DONE_PREFIX}:{config.project_id}", True, DONE_S)
    return totals
