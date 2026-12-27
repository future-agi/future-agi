"""What Topics did before with the same text, so equal text is never treated
differently: a model asked twice may word its answer, or sort it, another way.

- ``read_before``: the readings of units whose conversation was the same,
  told by the mark kept beside each reading (``MARK``).
- ``sorted_before``: the topics that equal answers of a lens are sorted into.

Both are found by primary key. The first SLOTS units of a week to hold a
conversation, or to give an answer, get a row whose id is made from it
(``reading_ids``, ``answer_ids``; ``store`` takes the first one free), so a
batch looks its rows up by their keys, whatever the size of the project:
reading through 356,000 readings for them took four seconds and 2.7 GB of
pages a batch. The row itself says whether it still holds: a unit read again
since, with more said, keeps its id and no longer counts, and the next one is
looked at. An id once taken stays taken, so when none of a week's holds any
more the text is new again until the next week; the last WEEKS weeks are
looked at, and a text met again in them is carried into the week it is met.
"""

from __future__ import annotations

import uuid

from django.utils import timezone

from tracer.models.topics import (
    ReadingMode,
    Topic,
    TopicAssignment,
    TopicSessionFact,
)
from tracer.services.topics import night
from tracer.services.topics.store import HUMAN, _pid, resolve_topic

# Beside the lenses' answers in ``lens_readings``; no lens has this id.
MARK = "_same"
SLOTS = 4
WEEKS = 5
WEEK_S = 7 * 24 * 3600
_NAMESPACE = uuid.UUID("0d3c5a52-6f0e-4b8e-9c55-7a1b6f2f4e8d")


def _week() -> int:
    return int(timezone.now().timestamp() // WEEK_S)


def _ids(project, *said: str, weeks: int = 1) -> list[uuid.UUID]:
    """The ids of this week, then those of the ``weeks - 1`` before it."""
    text = "\n".join((_pid(project), *said))
    this = _week()
    return [
        uuid.uuid5(_NAMESPACE, f"{this - back}\n{slot}\n{text}")
        for back in range(weeks)
        for slot in range(SLOTS)
    ]


def reading_ids(project, unit: str, mark: str, *, weeks: int = 1) -> list[uuid.UUID]:
    """The ids the week's first readings with this mark take, [] without one."""
    return _ids(project, "reading", unit, mark, weeks=weeks) if mark else []


def answer_ids(project, lens: str, answer: str, *, weeks: int = 1) -> list[uuid.UUID]:
    """The ids the assignments of the week's first units with this answer in
    the lens take, [] without one."""
    return _ids(project, "answer", lens, answer, weeks=weeks) if answer else []


def read_before(project, unit: str, marks, *, lenses=()) -> dict[str, TopicSessionFact]:
    """{mark: the first reading a model made of a unit with it}, of those
    that hold an answer for every lens in ``lenses``."""
    named = {
        str(mark): reading_ids(project, unit, str(mark), weeks=WEEKS)
        for mark in marks or ()
        if mark
    }
    if not named:
        return {}
    wanted = {MARK, *lenses}
    facts = {
        fact.pk: fact
        for fact in TopicSessionFact._base_manager.filter(
            pk__in=[pk for ids in named.values() for pk in ids],
            project_id=_pid(project),
            deleted=False,
            reading_mode=ReadingMode.MODEL,
        ).defer("embeddings", "attrs", "evals")
        if wanted <= (fact.lens_readings or {}).keys()
    }
    found = {}
    for mark, ids in named.items():
        for pk in ids:
            if pk in facts and facts[pk].lens_readings[MARK] == mark:
                found[mark] = facts[pk]
                break
    return found


def _place_of(row: TopicAssignment, topics: dict) -> tuple | None:
    """(topic id, subtopic id) of a row, (None, None) in Other; None when its
    topic was closed since."""
    if row.topic_id is None:
        return None, None
    if row.topic_id not in topics:
        return None
    topic = topics[row.topic_id]
    sub_id = str(row.sub_topic_id) if row.sub_topic_id else None
    into = night.goes_to(topic)
    if into is not None:
        # Put there by the nightly run under way: where it goes in the end.
        topic, sub_id = topics.get(uuid.UUID(into[0])), into[1]
        if topic is None:
            return None
    topic = resolve_topic(topic)
    if not night.is_sorted_into(topic):
        return None
    return str(topic.pk), sub_id


def sorted_before(project, answers: dict[str, set[str]]) -> dict[str, dict]:
    """``{lens: {answer: (topic id, subtopic id)}}``: where units with exactly
    these ``answers`` (a lens's label and answer as one line) are sorted now.
    The one sorted first counts. A person's placement is of that unit alone
    and never does; neither does a topic closed since, nor a unit that is in
    no topic because the question does not apply to it. ``(None, None)`` is
    Other. An answer no unit has given yet is left out."""
    from ee.agenthub.topics.assign import takes_part
    from ee.agenthub.topics.choose import statement

    named = {
        (lens, answer): answer_ids(project, lens, answer, weeks=WEEKS)
        for lens, given in answers.items()
        for answer in given
        if answer
    }
    if not named:
        return {}
    rows = {
        row.pk: row
        for row in TopicAssignment._base_manager.filter(
            pk__in=[pk for ids in named.values() for pk in ids],
            project_id=_pid(project),
            deleted=False,
            fact__deleted=False,
        )
        .exclude(assigned_by=HUMAN)
        .select_related("fact")
        .only(
            "lens",
            "topic_id",
            "sub_topic_id",
            "fact__lens_readings",
            "fact__failure_present",
        )
    }
    topics = Topic._base_manager.in_bulk(
        {row.topic_id for row in rows.values() if row.topic_id}
    )
    goals = {into[0] for topic in topics.values() if (into := night.goes_to(topic))}
    if goals:
        topics.update(Topic._base_manager.in_bulk(goals))
    found: dict[str, dict] = {}
    for (lens, answer), ids in named.items():
        for row in (rows[pk] for pk in ids if pk in rows):
            reading = (row.fact.lens_readings or {}).get(lens) or {}
            said = str(reading.get("answer") or "")
            if statement(reading) != answer or not takes_part(
                lens, said, bool(row.fact.failure_present)
            ):
                continue
            place = _place_of(row, topics)
            if place is not None:
                found.setdefault(lens, {})[answer] = place
                break
    return found
