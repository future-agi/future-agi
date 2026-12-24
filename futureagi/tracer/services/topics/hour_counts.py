"""Topics' hour counts: each lens's units per UTC hour, topic and sub-topic,
with the counts the grouped reads sum (``tracer_topic_hour_count``), and
under the lens "" (``EVERY_UNIT``) every live unit of the hour.

A count is only ever a recount of its hour's units. No write adds to one:
triggers on the assignments and the facts mark the hours a transaction
changed, in that transaction (``tracer_topic_hour_mark``, migration 0175),
and ``roll_up`` recounts the marked hours on a schedule. Until it has, a
marked hour is read from its units. So:

- a read is exact whatever is being written: an hour is read from its
  counts only while nothing has changed since they were counted;
- writers never wait for each other here, nor for a recount: a mark is a
  row of the writer's own, and a recount locks no unit. A recount waits for
  the transactions updating its own project's facts (``_writing``), never
  for another project's;
- there is no backfill to get wrong: an existing project's hours are each
  marked once (``_mark_every_hour``), then recounted as any other;
- without the triggers a change would go unmarked, so ``roll_up`` first
  looks that they are all there and on (``halted``): while one is not,
  nothing is recounted and every project is read from its units. One off
  and on again between two passes is not seen: ``check`` is for that.

The parts:

- ``reading``: how a window is read: its whole, unmarked hours from the
  counts, its other hours and its partial edges from the units;
- ``topic_rows`` / ``day_rows`` / ``group_rows`` / ``unit_sums``: the
  counted hours' sums;
- ``merged`` / ``added``: those sums with the units' own, as one read;
- ``roll_up`` / ``roll_up_all``: the marked hours recounted, newest first,
  of one project or of every one that has some;
- ``halted``: whether a change could go unmarked, and then no count used;
- ``put_back``: the triggers that are gone, made again;
- ``check``: the counts set against a recount, lens-day by lens-day.
"""

from __future__ import annotations

import importlib
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock

import structlog
from django.db import OperationalError, connection, transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate

from tracer.services.topics.measures import NO_PROBLEM_ANSWER

logger = structlog.get_logger(__name__)

# The lens that holds every live unit, whatever it was sorted into.
EVERY_UNIT = ""
# What an hour's counts hold for the grouped reads: their own aggregates
# (``analytics._annotations`` without the users or a measure of its own).
COUNTS = (
    "n",
    "no_tool",
    "silent",
    "errored",
    "hit_error",
    "cost_sum",
    "cost_n",
    "o_resolved",
    "o_partial",
    "o_escalated",
    "o_unresolved",
    "o_unclear",
    "f_satisfied",
    "f_neutral",
    "f_confused",
    "f_frustrated",
    "s_reasked",
    "s_corrected",
    "s_left_mid",
    "s_asked_human",
)
# And for the reads scoped by the units themselves (a topic page's numbers,
# the window totals).
MORE = ("model_read", "erroring", "no_problem", "odd")
# What ``group_rows`` groups by.
GROUP_KEYS = ("unit", "topic_id", "sub_topic_id")
# The counts every derivable rate is read off (``analytics._rate_counts``).
RATE_COUNTS = ("hit_error", *(c for c in COUNTS if c.startswith(("o_", "s_"))))
HOUR = timedelta(hours=1)
# A window with more separate stretches of hours to read from the units than
# this, or with most of its hours to read there, is read there whole: one
# pass over it costs less.
MAX_STRETCHES = 24

# ``roll_up``: at most this many lens-hours are looked at between two waits
# for the writers under way, and this many hours of a lens recounted in one
# transaction: a run of them, broken where more than GAP is not marked.
MARKS_AT_ONCE = 480
HOURS_AT_ONCE = 24
GAP = 2 * HOUR
# How long a pass waits for the transactions writing a project's facts when it
# looked (they are short: a batch of 50 units), and how often it looks.
WRITERS_WAIT_S = 30.0
WRITERS_POLL_S = 0.2
# The advisory lock a fact's update holds, shared, for its project (this, and
# the project id's hash) until its transaction ends: migration 0175.
WRITER_LOCK = 1953460323
# The part of a pass that marks the hours of projects from before the marks:
# the rest recounts, so the newest hours of the first ones marked are not
# behind the marking of them all.
MARKING = 0.5


# ─── Reading ─────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Reading:
    """How a window is read: the hours ``[first, end)`` from the counts,
    except ``marked`` ones, and ``stretches`` (those, and the window's
    partial edge hours) from the units."""

    first: datetime
    end: datetime
    marked: tuple[datetime, ...] = ()
    stretches: tuple[tuple[datetime, datetime], ...] = ()


def _pid(project) -> str:
    return str(getattr(project, "pk", project))


def _floor(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def on_the_hour(moment: datetime) -> bool:
    return _floor(moment) == moment


def whole_hours(window) -> tuple[datetime, datetime] | None:
    """The window's whole UTC hours as ``(first, end)``; None without one."""
    start, end = (moment.astimezone(UTC) for moment in window)
    first = _floor(start)
    if first < start:
        first += HOUR
    last = _floor(end)
    return (first, last) if first < last else None


def _stretches(window, first, end, marked) -> tuple[tuple[datetime, datetime], ...]:
    """What a read takes from the units, adjoining parts as one."""
    start, until = (moment.astimezone(UTC) for moment in window)
    parts = [(start, first)] if start < first else []
    parts += [(hour, hour + HOUR) for hour in marked]
    if end < until:
        parts.append((end, until))
    out: list[tuple[datetime, datetime]] = []
    for since, to in parts:
        if out and out[-1][1] == since:
            out[-1] = (out[-1][0], to)
        else:
            out.append((since, to))
    return tuple(out)


def reading(project, lens: str, window) -> Reading | None:
    """How to read the lens over the window, or None to read its units
    alone: a window with no whole hour, a project whose older hours are not
    marked yet, or one with most of its hours marked.

    The marks are read here, before the counts, so whatever commits between
    the two is either still marked or already recounted: an hour's numbers
    are always those of one moment since this read began."""
    from tracer.models.topics import TopicHourCountState, TopicHourMark

    hours = whole_hours(window)
    if hours is None:
        return None
    first, end = hours
    pid = _pid(project)
    if TopicHourCountState.objects.filter(
        project_id=pid, marked_at__isnull=True
    ).exists():
        return None
    marks = (
        TopicHourMark.objects.filter(
            project_id=pid, lens=lens, hour__gte=first, hour__lt=end
        )
        .values("hour")
        .annotate(marks=Count("id"))
        .order_by("hour")
    )
    marked = tuple(row["hour"].astimezone(UTC) for row in marks)
    stretches = _stretches(window, first, end, marked)
    if 2 * len(marked) > (end - first) / HOUR or len(stretches) > MAX_STRETCHES:
        return None
    return Reading(first=first, end=end, marked=marked, stretches=stretches)


def uncounted(found: Reading) -> Q:
    """The units (assignments or facts) a read takes from the units."""
    q = Q(pk__in=[])
    for since, until in found.stretches:
        q |= Q(started_at__gte=since, started_at__lt=until)
    return q


def _counted(project, lens: str, found: Reading, topic_ids=None, unit=None):
    from tracer.models.topics import TopicHourCount

    qs = TopicHourCount.objects.filter(
        project_id=_pid(project), lens=lens, hour__gte=found.first, hour__lt=found.end
    )
    if found.marked:
        qs = qs.exclude(hour__in=found.marked)
    if unit is not None:
        qs = qs.filter(unit=unit)
    if topic_ids is not None:
        qs = qs.filter(Q(topic_id__in=topic_ids) | Q(sub_topic_id__in=topic_ids))
    return qs.order_by()


def _rows(grouped, fields) -> list[dict]:
    from tracer.models.topics import NO_TOPIC

    rows = []
    for row in grouped.annotate(**{f: Sum(f) for f in fields}):
        if row.get("topic_id") == NO_TOPIC:
            row["topic_id"] = None
        if "cost_sum" in row and not row.get("cost_n"):
            # As SUM over no cost: NULL.
            row["cost_sum"] = None
        rows.append(row)
    return rows


def topic_rows(project, lens: str, found: Reading, topic_ids=None) -> list[dict]:
    """The counted hours by raw topic id (None is Other), as the grouped
    read's rows; ``topic_ids`` keeps the topics (as topic or sub-topic) the
    read keeps, merged ones already added."""
    counted = _counted(project, lens, found, topic_ids)
    return _rows(counted.values("topic_id"), COUNTS)


def day_rows(
    project, lens: str, found: Reading, topic_ids=None, fields=("n",)
) -> list[dict]:
    """The counted hours' ``fields`` by raw topic id and UTC day (a day with
    hours read elsewhere has only the counted ones')."""
    counted = _counted(project, lens, found, topic_ids)
    return _rows(counted.values("topic_id", day=TruncDate("hour", tzinfo=UTC)), fields)


def group_rows(
    project, lens: str, found: Reading, topic_ids=None, include_other: bool = False
) -> list[dict] | None:
    """The counted hours by unit kind, raw topic and sub-topic
    (``GROUP_KEYS``; None is no sub-topic, or Other, left out unless
    ``include_other``), with every count; None when a read of the units' own
    facts would count some of them elsewhere or not at all (``odd``)."""
    from tracer.models.topics import NO_TOPIC

    counted = _counted(project, lens, found, topic_ids)
    if not include_other:
        counted = counted.exclude(topic_id=NO_TOPIC)
    rows = _rows(counted.values(*GROUP_KEYS), (*COUNTS, *MORE))
    if any(row.pop("odd") for row in rows):
        return None
    for row in rows:
        del row["no_problem"]
        if row["sub_topic_id"] == NO_TOPIC:
            row["sub_topic_id"] = None
    return rows


def unit_sums(project, found: Reading, unit: str, days=()) -> dict:
    """Every live unit of the counted hours, summed: each count, and the
    units in each of ``days`` (spans that begin and end on the hour) as
    ``day0``, ``day1``..."""
    # An aggregate named as its field would hide the field from the next.
    totals: dict = {f"sum_{f}": Sum(f) for f in (*COUNTS, *MORE)}
    for index, (since, until) in enumerate(days):
        between = Q(hour__gte=since, hour__lt=until)
        totals[f"sum_day{index}"] = Sum("n", filter=between)
    row = _counted(project, EVERY_UNIT, found, unit=unit).aggregate(**totals)
    out = {key.removeprefix("sum_"): value or 0 for key, value in row.items()}
    if not out["cost_n"]:
        out["cost_sum"] = None
    return out


def added(row: dict, more: dict) -> dict:
    """Two rows of counts added, a None as no value."""
    out = dict(row)
    for field, value in more.items():
        if value is not None:
            out[field] = value if out.get(field) is None else out[field] + value
    return out


def merged(rows: list[dict], more: list[dict], keys=("topic_id",)) -> list[dict]:
    """Rows with the same ``keys``' rows of ``more`` added in."""
    out: dict = {}
    for row in [*rows, *more]:
        key = tuple(row[k] for k in keys)
        held = out.get(key)
        counts = {field: value for field, value in row.items() if field not in keys}
        out[key] = dict(row) if held is None else added(held, counts)
    return list(out.values())


# ─── Recounting ──────────────────────────────────────────────────────────────
NO_TOPIC_SQL = "'00000000-0000-0000-0000-000000000000'::uuid"
_COST = (
    "CASE WHEN jsonb_typeof(r.metrics -> 'cost_usd') = 'number' "
    "THEN (r.metrics ->> 'cost_usd')::double precision ELSE NULL END"
)
_ERRORED = "(r.metrics -> 'error_count') > '0'::jsonb"
# ``measures.error_q``: with no error count stored, a failure.
_HIT_ERROR = (
    f"{_ERRORED} OR (r.failure_present AND ((r.metrics -> 'error_count') IS NULL"
    " OR (r.metrics -> 'error_count') = 'null'::jsonb))"
)


def _if(condition: str) -> str:
    return f"SUM(CASE WHEN {condition} THEN 1 ELSE 0 END)"


def _signal(name: str) -> str:
    return (
        f"(r.signals -> '{name}' = '1'::jsonb OR r.signals -> '{name}' = 'true'::jsonb"
        f" OR r.signals -> '{name}' = '\"1\"'::jsonb)"
    )


# The expressions of the reads of the units (``analytics._annotations``,
# ``topic_detail._summary``) over the facts ``r``, in COUNTS' order, then
# ``model_read`` and ``erroring``.
_SUMS = ",\n  ".join(
    [
        "COUNT(*)",
        _if("r.no_tool"),
        _if("r.silent_failure"),
        _if(_ERRORED),
        _if(_HIT_ERROR),
        "COALESCE(SUM(" + _COST + "), 0)",
        "COUNT(" + _COST + ")",
        _if("r.outcome IN ('resolved')"),
        _if("r.outcome IN ('partially_resolved')"),
        _if("r.outcome IN ('escalated')"),
        _if("r.outcome IN ('unresolved', 'abandoned')"),
        _if("r.outcome IN ('unclear')"),
        _if("r.feeling = 'satisfied'"),
        _if("r.feeling = 'neutral'"),
        _if("r.feeling = 'confused'"),
        _if("r.feeling = 'frustrated'"),
        _if(_signal("reasked")),
        _if(_signal("corrected")),
        _if(_signal("left_mid")),
        _if(_signal("asked_human")),
        _if("NOT (r.reading_mode = 'basic')"),
        _if(f"r.failure_present OR {_ERRORED}"),
    ]
)
_COLUMNS = ", ".join((*COUNTS, *MORE))
_KEY = "project_id, lens, hour, unit, topic_id, sub_topic_id"
_INSERT = f"INSERT INTO tracer_topic_hour_count ({_KEY}, {_COLUMNS})"
_ONE_HOUR = "interval '1 hour'"
# ``measures.no_problem_q``.
_CLEAN = (
    "(r.lens_readings #> '{short,answer}') = '\"\"'::jsonb"
    f" OR UPPER(r.lens_readings #>> '{{short,answer}}') = '{NO_PROBLEM_ANSWER.upper()}'"
)


def _hour_of(moment: str) -> str:
    """The UTC hour of a timestamptz, whatever the session's TimeZone."""
    return f"date_trunc('hour', {moment} AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"


_ODD = (
    "r.deleted OR r.project_id <> a.project_id"
    f" OR {_hour_of('r.started_at')} <> {_hour_of('a.started_at')}"
)
# The lens's units that started in ``[since, until)``, by hour, unit kind,
# topic and sub-topic. ``odd``: see TopicHourCount.
LENS_SQL = f"""
SELECT a.project_id, a.lens, {_hour_of("a.started_at")}, r.unit,
  COALESCE(a.topic_id, {NO_TOPIC_SQL}), COALESCE(a.sub_topic_id, {NO_TOPIC_SQL}),
  {_SUMS},
  0,
  {_if(_ODD)}
FROM tracer_topic_assignment AS a
JOIN tracer_topic_session_fact AS r ON r.id = a.fact_id
WHERE a.project_id = %(project)s AND a.lens = %(lens)s AND NOT a.deleted
  AND a.started_at >= %(since)s::timestamptz AND a.started_at < %(until)s::timestamptz
GROUP BY 1, 2, 3, 4, 5, 6
"""
# Every live unit that started in ``[since, until)``, by hour and unit kind.
UNITS_SQL = f"""
SELECT r.project_id, ''::varchar, {_hour_of("r.started_at")}, r.unit,
  {NO_TOPIC_SQL}, {NO_TOPIC_SQL},
  {_SUMS},
  {_if(_CLEAN)},
  0
FROM tracer_topic_session_fact AS r
WHERE r.project_id = %(project)s AND NOT r.deleted
  AND r.started_at >= %(since)s::timestamptz AND r.started_at < %(until)s::timestamptz
GROUP BY 1, 2, 3, 4
"""


# A project's lenses, off the (project, lens, ...) index: of its assignments,
# and of its counts.
LENSES_SQL = """
WITH RECURSIVE l AS (
  (SELECT lens FROM tracer_topic_assignment WHERE project_id = %(project)s
   ORDER BY lens LIMIT 1)
  UNION ALL
  SELECT (SELECT a.lens FROM tracer_topic_assignment AS a
          WHERE a.project_id = %(project)s AND a.lens > l.lens
          ORDER BY a.lens LIMIT 1)
  FROM l WHERE l.lens IS NOT NULL
)
SELECT lens FROM l WHERE lens IS NOT NULL
"""
COUNTED_LENSES_SQL = LENSES_SQL.replace(
    "tracer_topic_assignment", "tracer_topic_hour_count"
)


def _each_hour(started: str) -> str:
    """The UTC hours that hold any of the rows ``started`` reads the hour of:
    one probe of their window index an hour, not a pass over the rows."""
    return f"""
WITH RECURSIVE h(hour) AS (
  ({started} ORDER BY started_at LIMIT 1)
  UNION ALL
  SELECT ({started} AND started_at >= h.hour + {_ONE_HOUR}
          ORDER BY started_at LIMIT 1)
  FROM h WHERE h.hour IS NOT NULL
)
SELECT hour FROM h WHERE hour IS NOT NULL
"""


LENS_HOURS_SQL = _each_hour(
    f"SELECT {_hour_of('started_at')} FROM tracer_topic_assignment"
    " WHERE project_id = %(project)s AND lens = %(lens)s AND NOT deleted"
)
UNIT_HOURS_SQL = _each_hour(
    f"SELECT {_hour_of('started_at')} FROM tracer_topic_session_fact"
    " WHERE project_id = %(project)s AND NOT deleted"
)
MARK_SQL = """
INSERT INTO tracer_topic_hour_mark (project_id, lens, hour, txid, marked_at)
SELECT %(project)s::uuid, %(lens)s::varchar, w.hour,
  pg_current_xact_id()::text::bigint, transaction_timestamp()
FROM unnest(%(hours)s::timestamptz[]) AS w(hour)
ON CONFLICT (project_id, lens, hour, txid, marked_at) DO NOTHING
"""
# The project's marks made before ``before``, by lens and hour, newest hours
# first (the windows people read).
MARKED_SQL = """
SELECT lens, hour, array_agg(id) FROM tracer_topic_hour_mark
WHERE project_id = %(project)s AND marked_at < %(before)s
GROUP BY lens, hour ORDER BY hour DESC, lens LIMIT %(most)s
"""
# The transactions that have updated facts of these projects and not ended:
# each holds WRITER_LOCK for the project until then. Only looked at: a
# roll-up that asked for the lock itself would have the next writers queue
# behind it. (Two projects whose ids hash alike wait for each other's.)
WRITERS_SQL = """
SELECT p.id, l.virtualtransaction
FROM unnest(%(projects)s::text[]) AS p(id)
JOIN pg_locks AS l ON l.locktype = 'advisory' AND l.objsubid = 2
  AND l.classid = %(lock)s::int::oid AND l.objid = hashtext(p.id::uuid::text)::oid
WHERE l.granted AND l.pid IS DISTINCT FROM pg_backend_pid()
  AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
"""
# The triggers that mark what a write changed, by name with the table each is
# on, and the migration that makes them.
MIGRATION = "tracer.migrations.0175_topic_hour_counts"
TRIGGERS = {
    f"topic_hour_mark_{short}_{event}": table
    for short, table in (
        ("asg", "tracer_topic_assignment"),
        ("fact", "tracer_topic_session_fact"),
    )
    for event in ("ins", "upd", "del")
}
# Those of them that are there, and whether each fires.
THERE_SQL = """
SELECT tgname, tgenabled IN ('O', 'A') FROM pg_trigger
WHERE tgrelid IN ('tracer_topic_assignment'::regclass,
                  'tracer_topic_session_fact'::regclass)
  AND tgname = ANY(%(names)s::text[])
"""
# Lists the projects holding units that have no state row, as not marked (one
# index probe a project).
LIST_SQL = """
INSERT INTO tracer_topic_hour_count_state (project_id)
WITH RECURSIVE p AS (
  (SELECT project_id FROM tracer_topic_session_fact ORDER BY project_id LIMIT 1)
  UNION ALL
  SELECT (SELECT f.project_id FROM tracer_topic_session_fact AS f
          WHERE f.project_id > p.project_id ORDER BY f.project_id LIMIT 1)
  FROM p WHERE p.project_id IS NOT NULL
)
SELECT project_id FROM p WHERE project_id IS NOT NULL
ON CONFLICT (project_id) DO NOTHING
"""


class Busy(Exception):
    """Another roll-up of the project is under way."""


def _fetch(sql: str, **params) -> list[tuple]:
    with connection.cursor() as cursor:
        cursor.execute(sql, params or None)
        return list(cursor.fetchall())


def _lenses(pid: str) -> list[str]:
    """The lenses the project holds units or counts in."""
    held = {row[0] for row in _fetch(LENSES_SQL, project=pid)}
    counted = {row[0] for row in _fetch(COUNTED_LENSES_SQL, project=pid)}
    return sorted({EVERY_UNIT, *held, *counted})


def _held_hours(pid: str, lens: str) -> list[datetime]:
    """The hours the lens holds live units in."""
    if lens == EVERY_UNIT:
        rows = _fetch(UNIT_HOURS_SQL, project=pid)
    else:
        rows = _fetch(LENS_HOURS_SQL, project=pid, lens=lens)
    return [row[0] for row in rows]


def _mark(pid: str, lens: str, hours: Iterable[datetime]) -> None:
    with connection.cursor() as cursor:
        cursor.execute(MARK_SQL, {"project": pid, "lens": lens, "hours": list(hours)})


def mark_units(project_id, started: Iterable[datetime]) -> None:
    """Has the hours these units started in counted again though nothing the
    counts hold of them was written: for counts made by an older rule than
    ``_SUMS`` and ``_CLEAN`` have now, which no trigger can see."""
    hours = {_floor(moment) for moment in started}
    if hours:
        _mark(_pid(project_id), EVERY_UNIT, sorted(hours))


def missing() -> list[str]:
    """The triggers that should mark every change and do not: not there (a
    reversal of their migration that stopped part way) or switched off."""
    there = dict(_fetch(THERE_SQL, names=list(TRIGGERS)))
    return [name for name in TRIGGERS if not there.get(name)]


def gone() -> list[str]:
    """The triggers ``missing`` that are not there at all. The others are
    switched off, by someone, and left for them to switch on again."""
    there = dict(_fetch(THERE_SQL, names=list(TRIGGERS)))
    return [name for name in TRIGGERS if name not in there]


def put_back() -> None:
    """Makes again the triggers that are ``gone``, while the app runs, as
    their migration made them: a table at a time, trying again while a long
    write holds it. What is there already is left as it is, and every project
    is read from its units until its hours are counted again."""
    from django.apps import apps

    migration = importlib.import_module(MIGRATION)
    with connection.schema_editor(atomic=False) as editor:
        migration.install(apps, editor)


def halted() -> list[str]:
    """The triggers ``missing``. When there are any, nothing is to be
    counted, and every project is read from its units from here on, as
    before its hours were marked: its counts may already miss a change. Once
    every change is marked again, a pass marks each of its hours and
    recounts them."""
    from tracer.models.topics import TopicHourCountState

    off = missing()
    if off:
        logger.error("topics_hours_unmarked", triggers=off)
        listed = TopicHourCountState.objects.filter(marked_at__isnull=False)
        listed.update(marked_at=None)
        with connection.cursor() as cursor:
            cursor.execute(LIST_SQL)
    return off


def _mark_every_hour(pid: str) -> None:
    """Marks each hour the project holds units (or counts) in, once: for a
    project that held units before the triggers marked them. The triggers
    mark whatever is written meanwhile."""
    with transaction.atomic():
        state = _locked_state(pid)
        # Looked at under the lock a reversal of the migration needs to have
        # the project read from its units: whichever comes second sees it.
        if state.marked_at is not None or missing():
            return
        for lens in _lenses(pid):
            _mark(pid, lens, {*_held_hours(pid, lens), *_counted_hours(pid, lens)})
        state.marked_at = _now()
        state.save(update_fields=["marked_at"])


def _locked_state(pid: str):
    """The project's state row, locked for the transaction: one roll-up of a
    project works at a time. Raises ``Busy`` while another, or the project's
    deletion, holds it."""
    from tracer.models.topics import TopicHourCountState

    state = TopicHourCountState.objects.filter(project_id=pid)
    try:
        held = state.select_for_update(nowait=True).first()
    except OperationalError as exc:
        raise Busy(pid) from exc
    if held is None:
        raise Busy(pid)
    return held


def _now() -> datetime:
    """The database's clock, which the marks' times are on."""
    now: datetime = _fetch("SELECT clock_timestamp()")[0][0]
    return now


def _writing(pids: Iterable[str]) -> dict[str, set[str]]:
    """The transactions that have updated facts of each project and not
    ended yet.

    A fact's update marks the hours of the assignments it can see. One it
    cannot see (another transaction is just placing the unit) is marked by
    the transaction that places it, whose mark a roll-up can read before the
    fact's new values are there to count. So the roll-up reads the marks,
    then looks here, and recounts a project only once those it found have
    ended: their values are in every recount that starts after, and the
    marks read before are safe to remove. One that is not here yet looks for
    the assignments after it takes its lock, and sees that one."""
    writing: dict[str, set[str]] = {pid: set() for pid in pids}
    for pid, transaction_id in _fetch(
        WRITERS_SQL, projects=list(writing), lock=WRITER_LOCK
    ):
        writing[pid].add(transaction_id)
    return writing


def _recount(pid: str, lens: str, marks: dict[datetime, list[int]]) -> None:
    """Counts the lens's hours again from their units and removes the marks
    this recount answers (``{hour: mark ids}``), in one transaction. A mark
    made since stays, and its hour with it. The hours between them that are
    not marked are counted again too, to the same counts."""
    from tracer.models.topics import TopicHourCount, TopicHourMark

    since, until = min(marks), max(marks) + HOUR
    sql = UNITS_SQL if lens == EVERY_UNIT else LENS_SQL
    with transaction.atomic():
        state = _locked_state(pid)
        answered = [mark for ids in marks.values() for mark in ids]
        TopicHourMark.objects.filter(id__in=answered).delete()
        TopicHourCount.objects.filter(
            project_id=pid, lens=lens, hour__gte=since, hour__lt=until
        ).delete()
        with connection.cursor() as cursor:
            # Compiling a statement this wide costs more than an hour's rows.
            cursor.execute("SET LOCAL jit = off")
            cursor.execute(
                f"{_INSERT} {sql}",
                {"project": pid, "lens": lens, "since": since, "until": until},
            )
        state.rolled_at = _now()
        state.save(update_fields=["rolled_at"])


def _marked(pid: str, before: datetime) -> list[tuple[str, dict]]:
    """The project's hours marked before ``before``, a transaction's worth
    at a time: ``(lens, {hour: mark ids})``, the newest hours of every lens
    before the older ones of any."""
    steps: list[tuple[str, dict[datetime, list[int]]]] = []
    latest: dict[str, dict[datetime, list[int]]] = {}
    for lens, hour, ids in _fetch(
        MARKED_SQL, project=pid, before=before, most=MARKS_AT_ONCE
    ):
        marks = latest.get(lens)
        if (
            marks is None
            or min(marks) - hour > GAP
            or max(marks) - hour >= HOURS_AT_ONCE * HOUR
        ):
            marks = latest[lens] = {}
            steps.append((lens, marks))
        marks[hour] = ids
    # In the order each was begun: its newest hour's.
    return steps


class _Project:
    """One project's part of a pass (``_pass``)."""

    def __init__(self, project_id, note: Callable[[str], None] | None):
        self.pid = str(project_id)
        self.note = note
        self.hours = 0
        self.left: str | None = None
        # What its last look found and is not recounted yet.
        self.steps: list[tuple[str, dict]] = []
        # The transactions that were writing its facts after that look and
        # have not ended (None: not looked for yet), and until when they are
        # waited for.
        self.writers: set[str] | None = None
        self.until = 0.0
        # How long the pass has worked on it.
        self.spent = 0.0

    def begin(self) -> None:
        from tracer.models.topics import TopicHourCountState

        state, _ = TopicHourCountState.objects.get_or_create(
            project_id=self.pid, defaults={"marked_at": _now()}
        )
        if state.marked_at is None:
            _mark_every_hour(self.pid)

    def look(self, before: datetime) -> None:
        self.steps = _marked(self.pid, before)
        self.writers = None

    def recount(self) -> None:
        """The next of what the last look found: a run of one lens's hours."""
        lens, marks = self.steps.pop(0)
        _recount(self.pid, lens, marks)
        self.hours += len(marks)
        if self.note is not None:
            self.note(f"{lens or 'every unit'} {min(marks).isoformat()}")

    def guarded(self, until: float, work: Callable, *args) -> None:
        """One part of the pass, not started past ``until``: a project that
        fails, or that another roll-up holds, stops alone."""
        if self.left is not None:
            return
        began = time.monotonic()
        if began >= until:
            self.left = "time"
            return
        try:
            work(*args)
        except Busy:
            self.left = "busy"
        except Exception:  # noqa: BLE001 - one project never stops the others
            logger.exception("topics_hours_roll_up_failed", project_id=self.pid)
            self.left = "error"
        self.spent += time.monotonic() - began


def _marked_already(projects: list[_Project]) -> set[str]:
    """Those whose every hour is marked when it changes."""
    from tracer.models.topics import TopicHourCountState

    found = TopicHourCountState.objects.filter(
        project_id__in=[p.pid for p in projects], marked_at__isnull=False
    )
    return {str(pid) for pid in found.values_list("project_id", flat=True)}


def _pass(projects: list[_Project], deadline: float) -> None:
    """Recounts the projects' hours marked when this began, until
    ``deadline``. The projects from before the marks have their hours marked
    first, for MARKING of the pass at most; one not reached goes with the
    next pass.

    A run of hours (``_recount``) at a time, each for the project the pass
    has worked on least among those whose own writers are done
    (``_writing``), so weeks of hours to recount in one, or a long
    transaction in another, take nothing from the rest. Only when every
    project left waits for its writers does the pass wait too; one whose
    writers take longer than WRITERS_WAIT_S goes with the next pass.

    Nothing is recounted while a change could go unmarked (``halted``)."""
    if halted():
        for project in projects:
            project.left = "triggers"
        return
    now = time.monotonic()
    marking = now + (deadline - now) * MARKING
    marked = _marked_already(projects)
    for project in projects:
        if project.pid not in marked:
            project.guarded(marking, project.begin)
    before = _now()
    while projects := _with_steps(projects, before, deadline):
        ready = [p for p in projects if not p.writers]
        if ready:
            project = min(ready, key=lambda p: p.spent)
            project.guarded(deadline, project.recount)
            continue
        now = time.monotonic()
        for project in projects:
            if now >= min(project.until, deadline):
                project.left = "writers"
        if any(p.left is None for p in projects):
            time.sleep(WRITERS_POLL_S)


def _with_steps(
    projects: list[_Project], before: datetime, deadline: float
) -> list[_Project]:
    """The projects with hours marked before ``before`` left to recount:
    what each is to recount next is looked up once it has recounted what it
    had, and then who is writing to it, in that order (``_writing``)."""
    for project in projects:
        if not project.steps:
            project.guarded(deadline, project.look, before)
    found = [p for p in projects if p.left is None and p.steps]
    unsure = [p for p in found if p.writers is None or p.writers]
    if unsure:
        writing = _writing(p.pid for p in unsure)
        until = time.monotonic() + WRITERS_WAIT_S
        for project in unsure:
            if project.writers is None:
                project.writers, project.until = writing[project.pid], until
            else:
                project.writers &= writing[project.pid]
    return found


def roll_up(
    project_id,
    *,
    seconds: float | None = None,
    note: Callable[[str], None] | None = None,
) -> dict:
    """Recounts the project's marked hours, newest first, HOURS_AT_ONCE of a
    lens in a transaction, for ``seconds`` at most (None: every hour marked
    when this began). A run that stops leaves the rest marked: the next one
    goes on from there. Returns ``{"hours", "left"}``: the lens-hours
    recounted, and why some are left ("time"; "writers" while a transaction
    that writes facts does not end; "busy" while another roll-up runs;
    "triggers" while a change could go unmarked (``halted``), and "error",
    both logged), or None."""
    began = time.monotonic()
    project = _Project(project_id, note)
    _pass([project], began + seconds if seconds is not None else float("inf"))
    _log(began, [project])
    return {"hours": project.hours, "left": project.left}


def _log(began: float, projects: list[_Project]) -> None:
    done = [p for p in projects if p.hours or p.left]
    if done:
        logger.info(
            "topics_hours_rolled_up",
            projects=len(done),
            hours=sum(p.hours for p in done),
            left={p.pid: p.left for p in done if p.left},
            seconds=round(time.monotonic() - began, 1),
        )


# Projects with hours to recount: marked ones, and those whose older hours
# are not marked yet.
WAITING_SQL = """
WITH RECURSIVE p AS (
  (SELECT project_id FROM tracer_topic_hour_mark ORDER BY project_id LIMIT 1)
  UNION ALL
  SELECT (SELECT m.project_id FROM tracer_topic_hour_mark AS m
          WHERE m.project_id > p.project_id ORDER BY m.project_id LIMIT 1)
  FROM p WHERE p.project_id IS NOT NULL
), waiting AS (
  SELECT project_id FROM p WHERE project_id IS NOT NULL
  UNION
  SELECT project_id FROM tracer_topic_hour_count_state WHERE marked_at IS NULL
)
SELECT w.project_id FROM waiting AS w
LEFT JOIN tracer_topic_hour_count_state AS s ON s.project_id = w.project_id
ORDER BY s.rolled_at NULLS FIRST, w.project_id
"""


def waiting_projects() -> list[str]:
    """The projects with hours to recount, the longest unattended first."""
    return [str(row[0]) for row in _fetch(WAITING_SQL)]


def roll_up_all(seconds: float) -> dict:
    """One scheduled pass over every waiting project (``_pass``): ``seconds``
    are shared equally among those with hours that can be recounted.
    Returns ``{"projects", "hours", "left"}``: how many were looked at, the
    lens-hours recounted, and how many projects have some left."""
    began = time.monotonic()
    projects = [_Project(pid, None) for pid in waiting_projects()]
    _pass(projects, began + seconds)
    _log(began, projects)
    return {
        "projects": len(projects),
        "hours": sum(p.hours for p in projects),
        "left": sum(1 for p in projects if p.left),
    }


# ─── Checking ────────────────────────────────────────────────────────────────
_DIFFER = " OR ".join(
    f"k.{c} IS DISTINCT FROM c.{c}" for c in (*COUNTS, *MORE) if c != "cost_sum"
)
_CHECK_SQL = f"""
WITH marked AS (
  SELECT DISTINCT hour FROM tracer_topic_hour_mark
  WHERE project_id = %(project)s AND lens = %(lens)s
    AND hour >= %(since)s AND hour < %(until)s
), kept AS (
  SELECT {_KEY}, {_COLUMNS} FROM tracer_topic_hour_count
  WHERE project_id = %(project)s AND lens = %(lens)s
    AND hour >= %(since)s AND hour < %(until)s
), counted({_KEY}, {_COLUMNS}) AS (
  %(recount)s
)
SELECT DISTINCT COALESCE(k.hour, c.hour) FROM kept AS k
FULL JOIN counted AS c USING ({_KEY})
WHERE COALESCE(k.hour, c.hour) NOT IN (SELECT hour FROM marked)
  AND ({_DIFFER}
    OR ABS(k.cost_sum - c.cost_sum) > 1e-6 * GREATEST(1, ABS(c.cost_sum)))
"""


def check(
    project_id,
    *,
    repair: bool = True,
    note: Callable[[str], None] | None = None,
) -> list[tuple[str, date, int]]:
    """Sets the project's counts against a recount of its units, one lens's
    UTC day in a statement (one moment of the database), leaving out the
    hours marked at that moment, whose counts no read uses. Returns the
    lens-days that differ, ``(lens, day, hours)``; with ``repair`` their
    hours are marked, so reads leave the counts at once and the next roll-up
    recounts them."""
    pid = str(project_id)
    wrong: list[tuple[str, date, int]] = []
    for lens in _lenses(pid):
        held = {*_held_hours(pid, lens), *_counted_hours(pid, lens)}
        recount = UNITS_SQL if lens == EVERY_UNIT else LENS_SQL
        sql = _CHECK_SQL.replace("%(recount)s", recount)
        for day in sorted({_utc_day(hour) for hour in held}, reverse=True):
            since = datetime.combine(day, clock(), UTC)
            until = since + timedelta(days=1)
            found = _fetch(sql, project=pid, lens=lens, since=since, until=until)
            hours = [row[0] for row in found]
            if hours:
                wrong.append((lens, day, len(hours)))
                logger.error(
                    "topics_hour_counts_differ",
                    project_id=pid,
                    lens=lens,
                    day=day.isoformat(),
                    hours=len(hours),
                    repaired=repair,
                )
                if repair:
                    _mark(pid, lens, hours)
            if note is not None:
                state = f"{len(hours)} hour(s) differ" if hours else "whole"
                note(f"{pid} {lens or 'every unit'} {day.isoformat()} {state}")
    return wrong


def _utc_day(moment: datetime) -> date:
    return moment.astimezone(UTC).date()


def _counted_hours(pid: str, lens: str) -> list[datetime]:
    from tracer.models.topics import TopicHourCount

    return list(
        TopicHourCount.objects.filter(project_id=pid, lens=lens)
        .order_by()
        .values_list("hour", flat=True)
        .distinct()
    )
