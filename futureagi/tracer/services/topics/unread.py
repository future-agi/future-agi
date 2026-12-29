"""The units whose reading failed, kept until they are read.

A model call can fail for one unit (a reply that isn't JSON, a provider
error) while the rest of its batch is read. Such a unit is noted in its
project's ``backfill_progress`` under ``unread``, with how often it failed and
when it may be tried again; the sweep hands it to the drain once that time
has come, further apart each time and TRIES times at most, so one no model
can read is never paid for without end. A unit that is read, or turns out to
have nothing to read, leaves the note.

The note keeps the first sort honest: a unit in it is not counted as done
(``tfc.temporal.topics.enable.run_progress``). Turning Topics on again starts
an empty one, and reads every unit that has no reading.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.db import transaction

KEY = "unread"
# How long after its nth failed reading a unit is tried again; after the last
# of them it is left, still noted as unread, until the user writes again.
WAITS = (
    timedelta(minutes=5),
    timedelta(hours=1),
    timedelta(hours=6),
    timedelta(hours=24),
)
TRIES = len(WAITS) + 1
# The note is part of the project's settings row, so it stays small. One with no
# try left makes room for a new one; a unit that doesn't fit even so is reported
# as failed, which holds the sweep where it is.
MAX_UNITS = 1000


def noted(progress) -> dict[str, dict]:
    """{unit id: {"tries", "after"}} of a ``backfill_progress``."""
    note = progress.get(KEY) if isinstance(progress, dict) else None
    return note if isinstance(note, dict) else {}


def _tries(entry) -> int:
    try:
        return int(entry.get("tries") or 0)
    except (AttributeError, TypeError, ValueError):
        return 0


def _after(entry) -> datetime | None:
    try:
        return datetime.fromisoformat(str(entry.get("after")))
    except (AttributeError, ValueError):
        return None


def due(config, now: datetime, limit: int) -> list[str]:
    """The noted units to try again now, the longest waiting first."""
    again = []
    for unit_id, entry in noted(getattr(config, "backfill_progress", None)).items():
        after = _after(entry)
        if _tries(entry) < TRIES and (after is None or after <= now):
            again.append((after.timestamp() if after else 0.0, str(unit_id)))
    return [unit_id for _, unit_id in sorted(again)[:limit]]


def waiting(config, now: datetime) -> set[str]:
    """The noted units whose next try is still to come. One with no try left
    waits for nothing: the user writing again has it read as any other."""
    held = noted(getattr(config, "backfill_progress", None))
    return {
        str(unit_id)
        for unit_id, entry in held.items()
        if _tries(entry) < TRIES
        and (after := _after(entry)) is not None
        and after > now
    }


def settle(config, *, failed, through, now: datetime) -> list[str]:
    """Notes the units whose reading ``failed`` just now and lets go of those
    that got ``through`` (read, or with nothing to read). Returns the failed
    ones there was no room for."""
    from tracer.models.topics import TopicConfig

    failed, through = [str(u) for u in failed], {str(u) for u in through}
    held = noted(getattr(config, "backfill_progress", None))
    if not failed and not through.intersection(held):
        # The usual batch: nothing to note, and nothing noted.
        return []
    with transaction.atomic():
        row = (
            TopicConfig._base_manager.select_for_update()
            .filter(pk=config.pk)
            .values_list("backfill_progress", flat=True)
            .first()
        )
        progress = dict(row or {})
        note = {u: e for u, e in noted(progress).items() if u not in through}
        no_room = []
        for unit_id in failed:
            # One read again after its last try, since the user wrote again,
            # starts over.
            tries = _tries(note.get(unit_id)) % TRIES + 1
            if unit_id not in note and len(note) >= MAX_UNITS:
                spent = [u for u, e in note.items() if _tries(e) >= TRIES]
                if not spent:
                    no_room.append(unit_id)
                    continue
                del note[min(spent, key=lambda u: str(note[u].get("after")))]
            wait = WAITS[min(tries, len(WAITS)) - 1]
            note[unit_id] = {"tries": tries, "after": (now + wait).isoformat()}
        if note:
            progress[KEY] = note
        else:
            progress.pop(KEY, None)
        # Not a change of the settings: updated_at, which cached pages are
        # kept by, stays as it is.
        TopicConfig._base_manager.filter(pk=config.pk).update(
            backfill_progress=progress
        )
    config.backfill_progress = progress
    return no_room
