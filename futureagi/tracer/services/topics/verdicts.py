"""What people say of the readings: that one is right, or that it is wrong and
then, where they say so, that nothing broke or the turn where it really broke.

A verdict belongs to one reading of one unit in one lens (``read_at``): it
goes when the unit is read again (``store.upsert_fact``), until somebody says
it of the new reading. Of several people's words the newest one stands for the
reading. Everybody who can read the project sees them. No count, chart or
report reads them, and a reading itself never changes by one.

A row goes with its fact too: ``store.tombstone_units`` deletes it, and every
erasure takes it with the fact it points at.

Callers pass a project they already scoped to the request.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from tracer.models.topics import ReadingVerdict, TopicReadingVerdict, TopicSessionFact
from tracer.services.topics import store

# The verdicts sent of one reading, newest first; the asking person's own is
# always among them.
SHOWN = 20
READ_BY_MODEL = "model"


class NoReading(LookupError):
    """There is no reading of the unit that anybody could judge."""


class ReadAgain(ValueError):
    """The unit was read again since the reading the person has before them."""


def _said(project, lens: str):
    """People's words in one of the project's groupings."""
    return TopicReadingVerdict.objects.filter(project_id=store._pid(project), lens=lens)


def _item(row: TopicReadingVerdict, viewer) -> dict:
    who = row.actor
    return {
        "verdict": row.verdict,
        "nothing_broke": row.nothing_broke,
        "turn": row.broke_turn,
        "by": {"id": str(who.pk), "name": who.name or ""} if who else None,
        "mine": who is not None and who.pk == viewer.pk,
        "at": row.at.isoformat(),
    }


def of_reading(project, lens: str, fact, viewer) -> list[dict]:
    """What people say of this reading, the newest word first."""
    said = (
        _said(project, lens)
        .filter(fact_id=fact.pk, read_at=fact.read_at)
        .select_related("actor")
        .order_by("-at", "-id")
    )
    rows = list(said[: SHOWN + 1])
    if len(rows) > SHOWN:
        rows = rows[:SHOWN]
        if all(row.actor_id != viewer.pk for row in rows):
            rows += said.filter(actor_id=viewer.pk)[:1]
    return [_item(row, viewer) for row in rows]


def newest(project, lens: str, facts, viewer) -> dict:
    """The newest word on each of these readings that has one, by the fact's
    id: one query for all of them."""
    ids = [fact.pk for fact in facts]
    if not ids:
        return {}
    rows = (
        _said(project, lens)
        .filter(fact_id__in=ids, read_at=F("fact__read_at"))
        .select_related("actor")
        .order_by("fact_id", "-at", "-id")
        .distinct("fact_id")
    )
    return {row.fact_id: _item(row, viewer) for row in rows}


def checked(project, lens: str, assignments, unit_ids=None) -> dict:
    """How many of these assignments' units somebody has checked, and of how
    many the newest word is that the reading is right. ``unit_ids``: only of
    these units (a hub filter's).

    It starts from what was said, each word a press of a person, and looks the
    units up by it: a topic may hold hundreds of thousands of them, and a
    filter keep as many, which are compared here and not sent again."""
    said = dict(
        _said(project, lens)
        .order_by("fact_id", "-at", "-id")
        .distinct("fact_id")
        .values_list("fact_id", "verdict")
    )
    if not said:
        return {"total": 0, "right": 0}
    found = store.of_facts(assignments.order_by(), "\n".join(map(str, said)))
    among = None if unit_ids is None else set(store._canonical_ids(unit_ids))
    words = Counter(
        said[fact_id]
        for fact_id, unit_id in found.values_list("fact_id", "unit_id")
        if among is None or unit_id in among
    )
    return {"total": sum(words.values()), "right": words[ReadingVerdict.RIGHT]}


def _hold(project, unit: str, unit_id: str, read_at: datetime) -> TopicSessionFact:
    """The unit's fact, locked for the caller's transaction as a removal locks
    it (``store.tombstone_units``), so that nothing is said of a unit removed
    meanwhile. NoReading where no model read it, ReadAgain when its reading is
    another one than of ``read_at``."""
    fact = (
        TopicSessionFact._base_manager.select_for_update(no_key=True)
        .filter(
            project_id=store._pid(project),
            unit=unit,
            unit_id=store.canonical_unit_id(unit_id),
            deleted=False,
        )
        .only("pk", "read_at", "reading_mode")
        .first()
    )
    if fact is None or fact.reading_mode != READ_BY_MODEL:
        raise NoReading("There is no AI reading to check.")
    if fact.read_at != read_at:
        raise ReadAgain("It was read again since.")
    return fact


def say(
    project,
    unit: str,
    unit_id: str,
    lens: str,
    person,
    *,
    read_at: datetime,
    verdict: str | None,
    nothing_broke: bool = False,
    turn: int | None = None,
) -> TopicSessionFact:
    """Keeps this person's word on the reading of ``read_at``, in the place of
    the one they gave before; ``verdict=None`` takes it back. Saying the same
    twice changes nothing but its time. Returns the fact it belongs to."""
    with transaction.atomic():
        fact = _hold(project, unit, unit_id, read_at)
        if verdict is None:
            TopicReadingVerdict.objects.filter(
                fact_id=fact.pk, lens=lens, actor_id=person.pk
            ).delete()
            return fact
        TopicReadingVerdict.objects.update_or_create(
            fact_id=fact.pk,
            lens=lens,
            actor_id=person.pk,
            defaults={
                "project_id": store._pid(project),
                "verdict": verdict,
                "nothing_broke": nothing_broke,
                "broke_turn": turn,
                "read_at": fact.read_at,
                "at": timezone.now(),
            },
        )
    return fact
