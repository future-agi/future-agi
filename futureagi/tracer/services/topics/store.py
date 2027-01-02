"""Topics' store of readings (CONTRACT C1, §2.2.1): every read and write of
facts, assignments and centroids goes through here, so a later move of these
tables (to ClickHouse) touches only this module.

A fact is one reading of one unit, keyed ``(project, unit, unit_id)``; the
unit id is canonical (``canonical_unit_id``) whenever it is written or
queried. An assignment places a fact in one lens's topic (null is Other); a
person's move (``assigned_by="human"``) is never replaced by the sorting.

Callers pass a project they already scoped to the request; these queries
filter by that project only (``no_workspace_objects``), so they read the same
in a request and in a Temporal activity.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import cast

import structlog
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Lookup, Max, Q
from django.utils import timezone

from tracer.models.topics import (
    OUTCOME_BUCKET,
    FactOutcome,
    ReadingMode,
    Topic,
    TopicAssignment,
    TopicCentroid,
    TopicConfig,
    TopicConfigStatus,
    TopicMapPoint,
    TopicReadingVerdict,
    TopicSessionFact,
    TopicStatus,
    TopicTaxonomySource,
    TopicTaxonomyVersion,
    TopicUnit,
)
from tracer.services.topics import night

logger = structlog.get_logger(__name__)

Window = tuple[datetime, datetime]

MAP_ONLY_LENS = "did"
OTHER = "Other"
# The key on a unit's reading in a lens that names the suggestion (review
# item) the nightly run grouped it into (``mark_suggestion``).
SUGGESTION_KEY = "suggestion"
OTHER_STATUS = "other"
HUMAN = "human"
SESSIONS = "sessions"
# A merge chain is followed this far at most.
MERGE_HOPS = 10
COVERAGE_DAYS = 7
# The days whose readings say how a project reads (``mostly_read_by_model``):
# what its pages open on, or after a quiet week the month before, and as many
# readings as it takes to say it.
MODE_DAYS = (7, 30)
MODE_UNITS = 30
COVERAGE_TTL_S = 600
COVERAGE_KEPT_S = 3600
OPEN_STATUSES = (TopicStatus.ACTIVE, TopicStatus.CANDIDATE)
# Fields a caller may not set through upsert_fact.
_FACT_KEYS_FIXED = frozenset(
    {"id", "pk", "project", "project_id", "unit", "unit_id", "created_at"}
)
# An update of only these is a merge (a new lens on a stored reading), not a
# new reading, so it does not count as one more read.
_MERGE_ONLY_KEYS = frozenset({"lens_readings", "embeddings", "embed_model"})
# The fact window index (tracer 0171, topic_fact_window_cover_idx) includes
# metrics and signals, and a B-tree index row holds at most 2,704 bytes: a
# fact over it cannot be written. Its other columns take at most about
# 1,130 bytes (a 255-character user id of 4-byte characters), so metrics and
# signals keep within these jsonb bytes (``_within_index_row``); by the same
# estimate a fact's real numbers take about 420, its signals about 180.
FACT_JSON_BUDGET = {"metrics": 1200, "signals": 300}
# A fact's numbers and signals, among them every one the Topics reads use:
# over the budget, every other key goes before these.
FACT_READ_KEYS = {
    "metrics": frozenset(
        {
            "cost_usd",
            "error_count",
            "duration_ms",
            "latency_ms",
            "tokens",
            "traces",
            "turns",
        }
    ),
    "signals": frozenset({"reasked", "corrected", "left_mid", "asked_human"}),
}
_OUTCOME_ALIASES = {"partial": FactOutcome.PARTIALLY_RESOLVED}
# Above this many units, a read narrowed to them sends their ids as one
# value (``unit_id = ANY(...)``, ``_AnyOf``), not one placeholder an id: hub
# filters keep every matching unit, up to hundreds of thousands, and an id
# list that long is slow to send and to plan.
ID_ARRAY_MIN = 1000
_CANONICAL_CHARS = frozenset("0123456789abcdef-")
# A dashed lower-case uuid: what ``canonical_unit_id`` writes back for one.
_CANONICAL_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)


def _pid(project) -> str:
    """A project's id, from the project or its id."""
    return str(getattr(project, "pk", project))


def canonical_unit_id(unit_id) -> str:
    """A unit id as stored: a uuid as its dashed lower-case form, anything
    else as given, without surrounding spaces."""
    if (
        type(unit_id) is str
        and len(unit_id) == 36
        and unit_id[8] == unit_id[13] == unit_id[18] == unit_id[23] == "-"
        and _CANONICAL_CHARS.issuperset(unit_id)
    ):
        # Already canonical (what uuid.UUID would write back), without the
        # parse: a filter's 180,000 ids are checked on every read.
        return unit_id
    text = str(unit_id if unit_id is not None else "").strip()
    try:
        return str(uuid.UUID(text))
    except (ValueError, AttributeError, TypeError):
        return text


def _canonical_ids(unit_ids) -> list[str]:
    if isinstance(unit_ids, set | frozenset) and unit_ids:
        # A hub filter's ids (``scope.matching_unit_ids``) come as a set of
        # canonical uuids, tens of thousands of them, narrowed on every
        # read: checked in one pass at C speed, they are kept as they are
        # (a set holds each once), where one call an id took 0.2 s.
        ids = list(unit_ids)
        try:
            if all(map(_CANONICAL_UUID.fullmatch, ids)):
                return ids
        except TypeError:  # an id that is not a string: one by one below
            pass
    seen: dict[str, None] = {}
    for unit_id in unit_ids or ():
        canonical = canonical_unit_id(unit_id)
        if canonical:
            seen.setdefault(canonical, None)
    return list(seen)


def _narrows(unit_ids, window: Window | None) -> bool:
    """Whether a read over ``window`` must narrow to ``unit_ids``: not when
    they are every unit of a window holding it (``scope.AllUnits``)."""
    held = getattr(unit_ids, "window", None)
    if not held or window is None:
        return True
    return not (held[0] <= window[0] and window[1] <= held[1])


def of_units(qs, unit_ids):
    """``qs`` narrowed to the given units (by ``unit_id``). Up to
    ID_ARRAY_MIN ids are bound one each; more travel as one array
    (``unit_id = ANY(...)``), which Postgres checks with a hash while it
    reads the window's rows, so a filter keeping 180,000 sessions narrows
    in one pass. No ids keep nothing."""
    bound = _bound_ids(unit_ids)
    if isinstance(bound, list) and len(bound) <= ID_ARRAY_MIN:
        return qs.filter(unit_id__in=bound)
    return qs.filter(_AnyOf(F("unit_id"), bound))


def _bound_ids(unit_ids) -> list[str] | str:
    """The ids as a statement binds them (``_AnyOf``): canonical, and past
    ID_ARRAY_MIN joined in one text, but for ids holding a newline. A hub
    filter's set (``scope.UnitIds``) keeps its own, with how many ids it
    was made of: a page narrows some twenty reads to the same 157,000 ids,
    and checking and joining them for each held its other threads up."""
    kept = getattr(unit_ids, "bound", None)
    if isinstance(kept, tuple) and len(kept) == 2 and kept[0] == len(unit_ids):
        found: list[str] | str = kept[1]
        return found
    ids = _canonical_ids(unit_ids)
    bound: list[str] | str = ids
    if len(ids) > ID_ARRAY_MIN and not any("\n" in unit_id for unit_id in ids):
        bound = "\n".join(ids)
    if hasattr(type(unit_ids), "bound"):
        unit_ids.bound = (len(unit_ids), bound)
    return bound


class _AnyOf(Lookup):
    """``<column> = ANY(...)`` over the ids, used as a filter (``of_units``):
    one newline-joined text split on the server (``string_to_array``), which
    read 110,000 ids a third faster than the same ids bound as an array; ids
    holding a newline come as a list and are sent as the array. The column
    is compiled as Django aliases it, so the narrowed queryset reads the same
    inside a subquery."""

    lookup_name = "topics_any_of"
    prepare_rhs = False

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        if not isinstance(self.rhs, str):
            return f"{lhs} = ANY(%s::varchar[])", (*lhs_params, list(self.rhs))
        return (
            f"{lhs} = ANY(string_to_array(%s, %s))",
            (*lhs_params, self.rhs, "\n"),
        )


def of_facts(qs, fact_ids: str):
    """Facts, or assignments, narrowed to the given facts: their ids joined
    by a newline ("" keeps nothing)."""
    column = "id" if qs.model is TopicSessionFact else "fact_id"
    return qs.filter(_AnyFact(F(column), fact_ids))


class _AnyFact(_AnyOf):
    """``_AnyOf`` over the facts' own ids, which are uuids."""

    lookup_name = "topics_any_fact"

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        return (
            f"{lhs} = ANY(string_to_array(%s, %s)::uuid[])",
            (*lhs_params, self.rhs, "\n"),
        )


def _fact_field_names() -> frozenset[str]:
    return (
        frozenset(field.name for field in TopicSessionFact._meta.concrete_fields)
        - _FACT_KEYS_FIXED
    )


def _outcome(value) -> str:
    text = str(value or "").strip().lower()
    text = _OUTCOME_ALIASES.get(text, text)
    return text if text in FactOutcome.values else FactOutcome.UNCLEAR


def _jsonb_bytes(value) -> int:
    """An upper bound of ``value``'s size stored as jsonb, uncompressed: the
    container headers, one 4-byte entry per key and per value, the key and
    string bytes, up to 3 bytes of alignment per value, and a number's
    numeric digits."""
    if isinstance(value, dict):
        return 4 + sum(
            8 + len(str(key).encode()) + 3 + _jsonb_bytes(item)
            for key, item in value.items()
        )
    if isinstance(value, list | tuple):
        return 4 + sum(4 + 3 + _jsonb_bytes(item) for item in value)
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int | float):
        return max(24, 8 + 2 * (len(str(value)) // 4 + 2))
    return len(str(value).encode())


def _stored_jsonb_bytes(value) -> int:
    """``_jsonb_bytes`` as a column value: its 4-byte length header, and a
    lone scalar wrapped in a one-item array."""
    if isinstance(value, dict | list | tuple):
        return 4 + _jsonb_bytes(value)
    return 4 + 4 + 4 + 3 + _jsonb_bytes(value)


def _within_index_row(name: str, value, budget: int, **fact_ids):
    """``value`` (a fact's metrics or signals) cut to ``budget`` jsonb bytes:
    keys the reads don't use go first (their lists and objects, then the
    largest), the reads' own keys (``FACT_READ_KEYS``) last, largest first.
    A non-object over the budget is replaced by ``{}``. Logs the dropped
    keys' names with ``fact_ids`` (the fact's project and unit)."""
    size = _stored_jsonb_bytes(value)
    if size <= budget:
        return value
    if not isinstance(value, dict):
        logger.warning(
            "topics_fact_json_capped", field=name, bytes=size, dropped="*", **fact_ids
        )
        return {}
    kept = dict(value)
    readers = FACT_READ_KEYS.get(name, frozenset())
    order = sorted(
        kept,
        key=lambda key: (
            key in readers,
            not isinstance(kept[key], dict | list | tuple),
            -_jsonb_bytes({key: kept[key]}),
        ),
    )
    dropped = []
    for key in order:
        if _stored_jsonb_bytes(kept) <= budget:
            break
        kept.pop(key)
        dropped.append(str(key)[:64])
    logger.warning(
        "topics_fact_json_capped", field=name, bytes=size, dropped=dropped, **fact_ids
    )
    return kept


def _fact_values(fields: dict, **fact_ids) -> dict:
    """The fields a fact may take, unknown names left out, and its metrics
    and signals kept within the window index's row (``FACT_JSON_BUDGET``);
    ``fact_ids`` names the fact in that cut's warning."""
    allowed = _fact_field_names()
    values = {name: value for name, value in fields.items() if name in allowed}
    if "outcome" in values:
        values["outcome"] = _outcome(values["outcome"])
    for name, budget in FACT_JSON_BUDGET.items():
        if values.get(name) is not None:
            values[name] = _within_index_row(name, values[name], budget, **fact_ids)
    return values


# ─── Writes ──────────────────────────────────────────────────────────────────
def lock_project(project) -> None:
    """Takes the project's row for the caller's transaction, as a source
    delete takes it before anything it removes. A writer that locks topics or
    review items and then places units, or drops what was read from them,
    takes it first, so it and a removal never wait on each other."""
    from tracer.models.project import Project

    list(
        Project._base_manager.using("default")
        .select_for_update(no_key=True)
        .filter(pk=_pid(project))
        .values_list("pk", flat=True)
    )


def _live_facts(project_id: str, fact_ids) -> set:
    """Of these facts, the ones still live, locked for the caller's
    transaction. A removal locks the same rows before it deletes what hangs
    off them, so nothing is placed for a unit removed since it was read."""
    return set(
        TopicSessionFact._base_manager.select_for_update(no_key=True)
        .filter(project_id=project_id, id__in=list(fact_ids), deleted=False)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def lock_for_write(project, config):
    """Fence source deletes and disable/reconfigure operations after model work.

    Lock order is project, config, facts. The generation was captured before
    fetching any source data. A failed comparison must retry the *read*.
    """
    from tracer.models.project import Project

    unchanged = (
        Project._base_manager.using("default")
        .select_for_update(no_key=True)
        .filter(
            pk=project.pk,
            organization_id=project.organization_id,
            analysis_source_generation=project.analysis_source_generation,
            deleted=False,
        )
        .exists()
    )
    if not unchanged:
        raise RuntimeError("The Topics project's source data changed during the read.")
    locked = (
        TopicConfig._base_manager.using("default")
        .select_for_update()
        .filter(
            pk=config.pk,
            project=project,
            deleted=False,
            enabled=True,
            status__in=["live", "backfilling"],
        )
        .first()
    )
    if locked is None or any(
        getattr(locked, key) != getattr(config, key)
        for key in (
            "unit",
            "scope_filters",
            "environment",
            "redact_pii",
            "lenses",
            "basic_only",
            "enabled_at",
        )
    ):
        raise RuntimeError("The Topics configuration changed during the read.")
    return locked


def _new_id(model, ids, attempt: int) -> uuid.UUID:
    """The id of a new row: the first of ``ids`` (``same``) that no row, live
    or deleted, has, else one of its own."""
    if ids and not attempt:
        taken = set(model._base_manager.filter(pk__in=ids).values_list("pk", flat=True))
        for pk in ids:
            if pk not in taken:
                return cast(uuid.UUID, pk)
    return uuid.uuid4()


def upsert_fact(
    project,
    unit: str,
    unit_id: str,
    *,
    replaces: TopicSessionFact | uuid.UUID | None = None,
    ids=(),
    **fields,
) -> TopicSessionFact | None:
    """Writes the unit's reading: updates the live fact (one more read, read
    now) or creates it, under the first free one of ``ids`` when given. An
    update of only ``lens_readings``, ``embeddings`` and ``embed_model``
    merges a new lens into the reading and is not a read. A concurrent first
    write is retried once as an update.

    ``replaces`` is the fact (or its id) the caller loaded before it read the
    unit. When that fact is no longer the unit's live one, the unit was
    removed meanwhile: nothing is written, and None is returned."""
    replaced = getattr(replaces, "pk", replaces)
    pid = _pid(project)
    canonical = canonical_unit_id(unit_id)
    values = _fact_values(fields, project_id=pid, unit=unit, unit_id=canonical)
    for attempt in range(2):
        try:
            with transaction.atomic():
                fact = (
                    TopicSessionFact._base_manager.select_for_update()
                    .filter(project_id=pid, unit=unit, unit_id=canonical, deleted=False)
                    .first()
                )
                if replaced is not None and (fact is None or fact.pk != replaced):
                    return None
                now = timezone.now()
                if fact is not None:
                    began, read_at = fact.started_at, fact.read_at
                    for name, value in values.items():
                        setattr(fact, name, value)
                    changed = set(values)
                    if "reads" not in values and not changed <= _MERGE_ONLY_KEYS:
                        fact.reads = int(fact.reads or 0) + 1
                        changed.add("reads")
                        if "read_at" not in values:
                            fact.read_at = now
                            changed.add("read_at")
                    fact.save(update_fields=sorted(changed | {"updated_at"}))
                    if fact.started_at != began:
                        # Every grouping's row carries its fact's start, also
                        # one this read does not sort again (a person's, or
                        # a grouping with no topic of its vector).
                        TopicAssignment._base_manager.filter(
                            project_id=pid, fact_id=fact.pk, deleted=False
                        ).update(started_at=fact.started_at, updated_at=now)
                    if fact.read_at != read_at:
                        # What people said was of the reading this one replaces.
                        TopicReadingVerdict.objects.filter(fact_id=fact.pk).delete()
                    return fact
                create = dict(values)
                create.setdefault("reads", 1)
                create.setdefault("read_at", now)
                return TopicSessionFact._base_manager.create(
                    id=_new_id(TopicSessionFact, ids, attempt),
                    project_id=pid,
                    unit=unit,
                    unit_id=canonical,
                    **create,
                )
        except IntegrityError:
            if attempt:
                raise
    raise RuntimeError("unreachable")  # pragma: no cover


def assign(
    project,
    lens: str,
    fact: TopicSessionFact,
    topic_id: str | None,
    *,
    sub_topic_id: str | None = None,
    distance: float | None = None,
    assigned_by: str,
    taxonomy_version: int,
    ids=(),
) -> TopicAssignment | None:
    """Places the fact in the lens's topic (None is Other). A person's row is
    replaced only by another person's (``assigned_by="human"``). A new row
    takes the first free one of ``ids`` when given. A fact removed since the
    caller loaded it is placed nowhere: None is returned. One that goes to a
    topic of a nightly run under way waits for its end (``night.spot``)."""
    pid = _pid(project)
    if str(fact.project_id) != pid or fact.deleted:
        raise ValueError("Assignments require a live fact in this project.")
    topic_id, sub_topic_id = night.spot(topic_id, sub_topic_id)
    fields = {
        "topic_id": topic_id,
        "sub_topic_id": sub_topic_id,
        "distance": distance,
        "assigned_by": assigned_by,
        "taxonomy_version": int(taxonomy_version or 0),
        "unit_id": fact.unit_id,
        "started_at": fact.started_at,
    }
    for attempt in range(2):
        try:
            with transaction.atomic():
                if not _live_facts(pid, [fact.pk]):
                    return None
                row = (
                    TopicAssignment._base_manager.select_for_update()
                    .filter(project_id=pid, lens=lens, fact_id=fact.pk, deleted=False)
                    .first()
                )
                if row is not None:
                    if row.assigned_by == HUMAN and assigned_by != HUMAN:
                        return row
                    for name, value in fields.items():
                        setattr(row, name, value)
                    row.save(update_fields=[*fields, "updated_at"])
                    return row
                return TopicAssignment._base_manager.create(
                    id=_new_id(TopicAssignment, ids, attempt),
                    project_id=pid,
                    lens=lens,
                    fact_id=fact.pk,
                    **fields,
                )
        except IntegrityError:
            if attempt:
                raise
    raise RuntimeError("unreachable")  # pragma: no cover


def assign_many(
    project,
    lens: str,
    facts,
    topic_id: str | None,
    *,
    assigned_by: str,
    taxonomy_version: int,
) -> int:
    """Places every fact in one topic of the lens (None is Other), as
    ``assign`` places one, in one update of their rows and one insert of the
    rows they lack, so a move of thousands of units is a few queries. A
    person's row is replaced only by another person's, and a fact removed
    since the caller loaded it is left out. Returns how many facts were
    placed."""
    pid = _pid(project)
    facts = list(facts)
    if any(str(fact.project_id) != pid or fact.deleted for fact in facts):
        raise ValueError("Assignments require live facts in this project.")
    if not facts:
        return 0
    by_id = {fact.pk: fact for fact in facts}
    topic_id, sub_topic_id = night.spot(topic_id)
    fields = {
        "topic_id": topic_id,
        "sub_topic_id": sub_topic_id,
        "distance": None,
        "assigned_by": assigned_by,
        "taxonomy_version": int(taxonomy_version or 0),
    }
    with transaction.atomic():
        live = _live_facts(pid, by_id)
        by_id = {pk: fact for pk, fact in by_id.items() if pk in live}
        rows = TopicAssignment._base_manager.filter(
            project_id=pid, lens=lens, fact_id__in=list(by_id), deleted=False
        )
        held = set(rows.select_for_update().values_list("fact_id", flat=True))
        movable = rows if assigned_by == HUMAN else rows.exclude(assigned_by=HUMAN)
        placed = movable.update(**fields, updated_at=timezone.now())
        new = [
            TopicAssignment(
                project_id=pid,
                lens=lens,
                fact_id=fact_id,
                unit_id=fact.unit_id,
                started_at=fact.started_at,
                **fields,
            )
            for fact_id, fact in by_id.items()
            if fact_id not in held
        ]
        TopicAssignment._base_manager.bulk_create(new, batch_size=1000)
    return placed + len(new)


def write_centroids(
    project, lens: str, taxonomy_version: int, rows, embed_model: str
) -> int:
    """Writes topic centroids into one taxonomy version of a lens: ``rows``
    as ``[{"topic_id", "vector", "member_count"}]``. A topic's centroid of
    that version is replaced. Returns how many were written."""
    pid = _pid(project)
    now = timezone.now()
    written = 0
    with transaction.atomic():
        for row in rows or ():
            topic_id = row.get("topic_id")
            vector = row.get("vector")
            if not topic_id or not isinstance(vector, list | tuple) or not vector:
                continue
            TopicCentroid._base_manager.update_or_create(
                project_id=pid,
                lens=lens,
                taxonomy_version=int(taxonomy_version),
                topic_id=topic_id,
                defaults={
                    "vector": [float(v) for v in vector],
                    "member_count": int(row.get("member_count") or 0),
                    "embed_model": str(embed_model or ""),
                    "frozen_at": now,
                    "deleted": False,
                    "deleted_at": None,
                },
            )
            written += 1
    return written


# ─── What an added topic took ────────────────────────────────────────────────
# A topic a person added keeps a note, in its origin_ref, of where each
# session it took was before: the sessions it was made from, and the ones
# its sorting moved in. Undoing the add, or removing the topic while it
# sorts, puts each session still in it back there and drops the note. The
# note groups sessions by the place they came from and names each once, at
# most MAX_NOTED of them (about 200 KB). The lens's next re-sort drops a
# note older than the undo window, and the topic's page read leaves it out.
TOOK = "took"
TOOK_KEPT = timedelta(hours=24)
# Topic rows are read whole by the lens's reads, so the note stays small: an
# added topic whose note names this many sessions takes no more (the
# re-sort leaves the rest where they are), so its undo stays exact.
MAX_NOTED = 5000
# Placed by: the session had no place in the lens before.
UNPLACED = ""
_RETURN_CHUNK = 1000


def placed_now(rows) -> dict[str, tuple]:
    """{unit id: (topic id, sub-topic id, placed by, distance)} of assignment
    rows as they are; one that a nightly run under way has sorted is where it
    goes in the end (``night.homes``)."""
    rows = list(rows)
    in_none = [row for row in rows if not getattr(row, "topic_id", None)]
    homes = night.homes(getattr(row, "sub_topic_id", None) for row in in_none)
    placed = {}
    for row in rows:
        topic_id = getattr(row, "topic_id", None)
        sub_id = getattr(row, "sub_topic_id", None)
        if not topic_id:
            topic_id, sub_id = homes.get(str(sub_id), (None, None))
        placed[str(row.unit_id)] = (
            str(topic_id) if topic_id else None,
            str(sub_id) if sub_id else None,
            getattr(row, "assigned_by", None) or UNPLACED,
            getattr(row, "distance", None),
        )
    return placed


def took_note(origin_ref) -> dict | None:
    ref = origin_ref if isinstance(origin_ref, dict) else {}
    note = ref.get(TOOK)
    return note if isinstance(note, dict) else None


def note_took(origin_ref, moves: dict, now, *, at_most: int | None = None) -> dict:
    """``origin_ref`` with ``moves`` added to what its topic took: {unit id:
    (topic id, sub-topic id, placed by, distance)} of where each session was
    (placed by UNPLACED: it had no place), of ``at_most`` sessions (MAX_NOTED
    unless given). A session noted already keeps its first place."""
    at_most = MAX_NOTED if at_most is None else at_most
    ref = dict(origin_ref) if isinstance(origin_ref, dict) else {}
    note = took_note(ref) or {}
    groups: list[dict] = [
        {
            "topic": group.get("topic"),
            "sub": group.get("sub"),
            "by": group.get("by") or UNPLACED,
            "units": list(group.get("units") or []),
            "dist": list(group.get("dist") or []),
        }
        for group in note.get("from") or []
        if isinstance(group, dict)
    ]
    seen = {unit_id for group in groups for unit_id in group["units"]}
    index = {(group["topic"], group["sub"], group["by"]): group for group in groups}
    for raw_id, (topic_id, sub_id, by, distance) in moves.items():
        unit_id = str(raw_id)
        if unit_id in seen:
            continue
        if len(seen) >= at_most:
            break
        seen.add(unit_id)
        key = (topic_id or None, sub_id or None, by or UNPLACED)
        group = index.get(key)
        if group is None:
            group = {
                "topic": key[0],
                "sub": key[1],
                "by": key[2],
                "units": [],
                "dist": [],
            }
            index[key] = group
            groups.append(group)
        group["units"].append(unit_id)
        group["dist"].append(None if distance is None else round(float(distance), 6))
    ref[TOOK] = {"at": note.get("at") or now.isoformat(), "from": groups}
    return ref


def note_expired(origin_ref, now: datetime) -> bool:
    """Whether the topic's note is older than the undo window."""
    note = took_note(origin_ref)
    if note is None:
        return False
    try:
        at = datetime.fromisoformat(str(note.get("at")))
    except ValueError:
        return True
    return at < now - TOOK_KEPT


def give_back(project, lens: str, topic_id, note, taxonomy_version: int, now) -> int:
    """Puts each session the topic ``topic_id`` still holds of those its
    ``note`` names back where it was: its topic (None is Other), subtopic,
    placer and distance. One that had no place loses the one it was given.
    Returns how many."""
    pid = _pid(project)
    returned = 0
    for group in (note or {}).get("from") or []:
        if not isinstance(group, dict):
            continue
        home, sub_home = night.spot(group.get("topic"), group.get("sub"))
        units = [str(unit_id) for unit_id in group.get("units") or []]
        distances = dict(zip(units, group.get("dist") or [], strict=False))
        for start in range(0, len(units), _RETURN_CHUNK):
            held = TopicAssignment.no_workspace_objects.filter(
                project_id=pid,
                lens=lens,
                topic_id=topic_id,
                unit_id__in=units[start : start + _RETURN_CHUNK],
            )
            if not group.get("by"):
                returned += held.update(deleted=True, deleted_at=now, updated_at=now)
                continue
            rows = list(held.only("id", "unit_id"))
            for row in rows:
                row.topic_id = home
                row.sub_topic_id = sub_home
                row.assigned_by = group["by"]
                row.distance = distances.get(str(row.unit_id))
                row.taxonomy_version = int(taxonomy_version or 0)
                row.updated_at = now
            TopicAssignment.no_workspace_objects.bulk_update(
                rows,
                [
                    "topic",
                    "sub_topic",
                    "assigned_by",
                    "distance",
                    "taxonomy_version",
                    "updated_at",
                ],
            )
            returned += len(rows)
    return returned


# ─── Reads ───────────────────────────────────────────────────────────────────
def facts(
    project,
    *,
    unit: str | None = None,
    window: Window | None = None,
    unit_ids: set[str] | None = None,
):
    """The project's live facts: of one unit kind, that started in
    ``[start, end)``, and of the given units."""
    qs = TopicSessionFact.no_workspace_objects.filter(project_id=_pid(project))
    if unit:
        qs = qs.filter(unit=unit)
    if window is not None:
        qs = qs.filter(started_at__gte=window[0], started_at__lt=window[1])
    if unit_ids is not None and _narrows(unit_ids, window):
        qs = of_units(qs, unit_ids)
    return qs


def mostly_read_by_model(project) -> bool:
    """Whether most of what the project's pages show was read with the model:
    of the readings of the first of MODE_DAYS that holds MODE_UNITS of them, or
    of its newest MODE_UNITS where none does. How the project reads
    (``TopicConfig.reading_mode``) follows it: the pages of a project read in
    basic mode show errors in place of outcomes, so a few units a failing model
    left to basic mode must not turn them all, after a quiet week either."""
    now = timezone.now()
    for days in MODE_DAYS:
        counted = (
            facts(project)
            .filter(started_at__gte=now - timedelta(days=days))
            .order_by()
            .aggregate(
                every=Count("id"),
                basic=Count("id", filter=Q(reading_mode=ReadingMode.BASIC)),
            )
        )
        if counted["every"] >= MODE_UNITS:
            return bool(2 * counted["basic"] < counted["every"])
    newest = facts(project).order_by("-started_at")
    modes = list(newest.values_list("reading_mode", flat=True)[:MODE_UNITS])
    return 2 * modes.count(ReadingMode.BASIC) < len(modes)


def read_since(project, unit_ids, since: datetime) -> set[str]:
    """Of these units, the ones whose live reading holds nothing read before
    ``since``. A new reading replaces the whole of a unit's older one, but for
    setting a grouping up, which keeps the unit's answers to the others: once
    that was done since, only a reading whose row is new counts."""
    rows = facts(project, unit_ids=set(unit_ids)).filter(read_at__gt=since)
    set_up = TopicTaxonomyVersion._base_manager.filter(
        project_id=_pid(project),
        source=TopicTaxonomySource.SETUP,
        created_at__gt=since,
    )
    if set_up.exists():
        rows = rows.filter(created_at__gt=since)
    return set(rows.values_list("unit_id", flat=True))


def merge_map(project, lens: str | None = None) -> dict[str, str]:
    """``{merged topic id: live target id}`` for the project's merged topics
    (of one lens when given), following merge chains up to MERGE_HOPS."""
    qs = Topic._base_manager.filter(
        project_id=_pid(project),
        status=TopicStatus.MERGED,
        merged_into__isnull=False,
    )
    if lens:
        qs = qs.filter(lens=lens)
    links = {str(a): str(b) for a, b in qs.values_list("id", "merged_into_id")}
    resolved: dict[str, str] = {}
    for start, target in links.items():
        hops = 1
        while target in links and target != start and hops < MERGE_HOPS:
            target = links[target]
            hops += 1
        resolved[start] = target
    return resolved


def _expand_merged(project, lens: str, topic_ids) -> list[str]:
    """The topics and every topic merged into one of them."""
    wanted = {str(t) for t in topic_ids or () if t}
    if not wanted:
        return []
    for merged, target in merge_map(project, lens).items():
        if target in wanted:
            wanted.add(merged)
    return sorted(wanted)


def in_topics(project, lens: str, topic_ids) -> Q:
    """Units in the given topics, as topic or subtopic, with every topic
    merged into them."""
    ids = _expand_merged(project, lens, topic_ids)
    return Q(topic_id__in=ids) | Q(sub_topic_id__in=ids)


def assignments(
    project,
    lens: str,
    *,
    window: Window | None = None,
    topic_ids: list[str] | None = None,
    unit_ids: set[str] | None = None,
    include_other: bool = True,
):
    """The lens's live assignments: of units that started in ``[start,
    end)``, of the given units, and in the given topics (as topic or
    subtopic, with every topic merged into them). ``include_other=False``
    leaves out the units in Other."""
    qs = TopicAssignment.no_workspace_objects.filter(
        project_id=_pid(project), lens=lens
    )
    if window is not None:
        qs = qs.filter(started_at__gte=window[0], started_at__lt=window[1])
    if unit_ids is not None and _narrows(unit_ids, window):
        qs = of_units(qs, unit_ids)
    if topic_ids is not None:
        qs = qs.filter(in_topics(project, lens, topic_ids))
    if not include_other:
        qs = qs.filter(topic__isnull=False)
    return qs


def catch_all_ids(project, lens: str) -> list[str]:
    """The lens's catch-all topics: top level and named "Other" (any case).
    Their units count as Other."""
    rows = Topic.no_workspace_objects.filter(
        project_id=_pid(project), lens=lens, parent__isnull=True, name__iexact=OTHER
    ).values_list("id", "name")
    return [str(pk) for pk, name in rows if name.strip().casefold() == "other"]


def reads_as_other(
    topic: Topic | None, catch_all: Collection[str] = frozenset()
) -> bool:
    """Whether a unit in ``topic`` (already resolved through merges) counts as
    Other: no topic, deleted, hidden, still merged (target gone), or one of
    ``catch_all`` (``catch_all_ids``)."""
    return (
        topic is None
        or bool(topic.deleted)
        or topic.status in (TopicStatus.HIDDEN, TopicStatus.MERGED)
        or str(topic.pk) in catch_all
    )


def mark_suggestion(project, lens: str, fact_ids, review_id) -> int:
    """Notes on each fact's reading in ``lens`` that its unit is one of a
    suggestion's (``review_id``, the units the nightly run grouped into it),
    so a person adding or merging the suggestion takes exactly those units,
    with or without a vector. A fact with no reading in the lens is left as
    it is. Returns how many were noted.

    One update of many facts, in no order of ours: it takes the project
    first, as every writer that locks more than one fact does, so it and a
    batch placing the same units never wait on each other."""
    from django.db.models import JSONField
    from django.db.models.expressions import RawSQL

    ids = [str(pk) for pk in fact_ids or []]
    if not ids:
        return 0
    facts = TopicSessionFact.no_workspace_objects.filter(
        project_id=_pid(project), id__in=ids, lens_readings__has_key=lens
    )
    marked = RawSQL(
        'jsonb_set("lens_readings", %s::text[], %s::jsonb, true)',
        (f"{{{lens},{SUGGESTION_KEY}}}", json.dumps(str(review_id))),
        output_field=JSONField(),
    )
    with transaction.atomic():
        lock_project(project)
        return facts.update(lens_readings=marked)


def suggestion_units(project, lens: str, review_id, *, window: Window | None = None):
    """The lens's assignments of the units marked as the suggestion's
    (``mark_suggestion``) that are still in Other (no topic, or a catch-all
    topic) and were not placed by a person; not those a nightly run under way
    has sorted (``night.unsorted``)."""
    other = night.unsorted(_pid(project), lens)
    other |= Q(topic_id__in=catch_all_ids(project, lens))
    lookup = {f"fact__lens_readings__{lens}__{SUGGESTION_KEY}": str(review_id)}
    # The rows themselves, to update: never a stand-in for ``assignments``.
    qs = TopicAssignment.no_workspace_objects.filter(
        project_id=_pid(project), lens=lens
    )
    if window is not None:
        qs = qs.filter(started_at__gte=window[0], started_at__lt=window[1])
    return qs.filter(other, **lookup).exclude(assigned_by=HUMAN)


def sql_of(qs) -> tuple[str, tuple]:
    """``qs`` as SQL and its parameters, for a read that wraps it in grouped
    SQL of its own (the Topics list's users, Split by, Who is hit hardest
    and its grid). A queryset that can match nothing, as the reads of hub
    filters that keep no unit are (``unit_id IN ()``), compiles to a WHERE
    that is never true, so the read answers its empty result:
    ``query.sql_with_params()`` raises EmptyResultSet there instead."""
    compiled: tuple[str, tuple] = qs.query.get_compiler(
        using=qs.db, elide_empty=False
    ).as_sql()
    return compiled


def with_fact_scope(qs, project, window: Window | None = None):
    """The assignments ``qs`` joined to their facts as ``facts`` reads them:
    of the project, live, and (with a window) started in it. A read of the
    assignments' facts in one join keeps the units that reading their
    facts by id through ``facts`` keeps (a split's units)."""
    qs = qs.filter(fact__project_id=_pid(project), fact__deleted=False)
    if window is not None:
        qs = qs.filter(fact__started_at__gte=window[0], fact__started_at__lt=window[1])
    return qs


def resolve_topic(topic: Topic) -> Topic:
    """The live topic a merged one went into (itself when not merged)."""
    current = topic
    seen = {str(topic.pk)}
    for _ in range(MERGE_HOPS):
        if current.status != TopicStatus.MERGED or not current.merged_into_id:
            return current
        target = Topic._base_manager.filter(pk=current.merged_into_id).first()
        if target is None or str(target.pk) in seen:
            return current
        seen.add(str(target.pk))
        current = target
    return current


def unit_ids_for_topic(
    project, lens: str, topic_id: str, *, window: Window, limit: int = 10000
) -> tuple[list[str], bool]:
    """The units in the topic (or subtopic) that started in the window,
    newest first, at most ``limit``; and whether more were left out."""
    rows = list(
        assignments(
            project, lens, window=window, topic_ids=[topic_id], include_other=False
        )
        .order_by("-started_at", "unit_id")
        .values_list("unit_id", flat=True)[: limit + 1]
    )
    return rows[:limit], len(rows) > limit


def config_for(project) -> TopicConfig | None:
    return TopicConfig.no_workspace_objects.filter(project_id=_pid(project)).first()


def topic_sorting(topic, config_status: str | None = None) -> bool:
    """Whether units are still being sorted into the topic: its own sorting
    has started and not finished, or the project's first sort runs."""
    progress = getattr(topic, "sort_progress", None) or {}
    if not isinstance(progress, dict):
        progress = {}
    started = progress.get("started_at")
    finished = progress.get("finished_at")
    return bool(started and not finished) or (
        config_status == TopicConfigStatus.BACKFILLING
    )


def _other_entry(lens: str) -> dict:
    return {
        "lens": lens,
        "topic_id": None,
        "name": OTHER,
        "status": OTHER_STATUS,
        "sorting": False,
    }


def topics_for_units(
    project, unit_ids: list[str], lenses: list[str] | None = None
) -> dict[str, list[dict]]:
    """``{unit_id: [{lens, topic_id, name, status, sorting}]}`` for units
    with a reading, keyed by canonical id; every lens but the map-only one
    unless ``lenses`` names them. A merged topic reads as its live target; a
    unit in Other or in a hidden topic reads as Other."""
    canonical = _canonical_ids(unit_ids)
    if not canonical:
        return {}
    queryset = TopicAssignment.no_workspace_objects.filter(
        project_id=_pid(project), unit_id__in=canonical
    ).select_related("topic")
    if lenses:
        queryset = queryset.filter(lens__in=list(lenses))
    else:
        queryset = queryset.exclude(lens=MAP_ONLY_LENS)
    rows = list(queryset.order_by("lens"))
    merged = merge_map(project)
    targets = {
        str(topic.pk): topic
        for topic in Topic._base_manager.filter(
            pk__in={merged[str(r.topic_id)] for r in rows if str(r.topic_id) in merged}
        )
    }
    config = config_for(project)
    status = getattr(config, "status", None)
    found: dict[str, list[dict]] = {}
    for row in rows:
        topic = row.topic
        if topic is not None and str(topic.pk) in merged:
            topic = targets.get(merged[str(topic.pk)])
        if topic is None or reads_as_other(topic):
            entry = _other_entry(row.lens)
        else:
            entry = {
                "lens": row.lens,
                "topic_id": str(topic.pk),
                "name": topic.name,
                "status": topic.status,
                "sorting": topic_sorting(topic, status),
            }
        found.setdefault(row.unit_id, []).append(entry)
    return found


def _coverage_total(
    project, config, unit: str, window: Window, read_count: int
) -> int | None:
    """How many units of the scope the live sort reads began in ``window``, of
    which ``read_count`` are read; None when that is not known.

    A session is counted where it began, as every count of a page counts it: a
    long one read before the window, with a turn in it since, is in neither
    number. ``window`` ends at a full hour, so its count holds until the next.
    The source and the worker are independent: it is counted again when some
    that were read are gone since, or when more are read than it holds, and one
    that still holds fewer cannot serve as a denominator.
    """
    identity = json.dumps(
        [
            unit,
            getattr(config, "scope_filters", None),
            getattr(config, "environment", None),
        ],
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha256(identity.encode()).hexdigest()[:24]
    asked = "-".join(str(int(at.timestamp())) for at in window)
    key = f"topics-coverage-started:{_pid(project)}:{digest}:{asked}"
    kept = cache.get(key)
    if isinstance(kept, dict) and kept["read"] <= read_count:
        held: int | None = kept["total"]
        if held is None or held >= read_count:
            return held
    total: int | None = None
    try:
        from tracer.services.topics import session_source
        from tracer.services.topics.sweep import sweep_filters, window_filter

        filters = (
            [window_filter(*window)]
            if config is None
            else sweep_filters(config, *window)
        )
        found = session_source.count_started(_pid(project), unit, filters, window[0])
        total = found if found >= read_count else None
    except Exception:  # noqa: BLE001 - an unknown total is shown as unknown
        logger.warning(
            "topics_coverage_total_unavailable",
            project_id=_pid(project),
            exc_info=True,
        )
    # One that could not be told is not asked for again by every page.
    cache.set(
        key,
        {"total": total, "read": read_count},
        timeout=COVERAGE_TTL_S if total is None else COVERAGE_KEPT_S,
    )
    return total


def _progress(done, total) -> dict | None:
    try:
        done, total = int(done or 0), int(total or 0)
    except (TypeError, ValueError):
        return None
    pct = min(1.0, done / total) if total > 0 else 0.0
    return {"done": done, "total": total, "pct": round(pct, 4)}


def sorting_progress(project, config, lens: str | None = None) -> dict | None:
    """The project's first sort while it backfills; else the re-sort under
    way (of ``lens`` when given). Every topic a re-sort sorts reads the same
    sessions of the lens's last 30 days, so the progress is the one furthest
    behind, never their sum."""
    status = getattr(config, "status", None)
    if status == TopicConfigStatus.BACKFILLING:
        backfill = getattr(config, "backfill_progress", None) or {}
        if isinstance(backfill, dict) and backfill.get("total"):
            return _progress(backfill.get("done"), backfill.get("total"))
        return {"done": 0, "total": 0, "pct": 0.0}
    topics = Topic.no_workspace_objects.filter(
        project_id=_pid(project), status__in=OPEN_STATUSES
    )
    if lens:
        topics = topics.filter(lens=lens)
    behind = None
    for progress in topics.values_list("sort_progress", flat=True):
        if not isinstance(progress, dict):
            continue
        if progress.get("started_at") and not progress.get("finished_at"):
            found = _progress(progress.get("done"), progress.get("total"))
            if found and (behind is None or found["pct"] < behind["pct"]):
                behind = found
    return behind


def coverage(project) -> dict:
    """``{sessions_total, sessions_sorted, last_sorted_at, sorting}`` over
    the last 7 days: the units in scope that began in them, the ones read, when
    the last was read (ISO), and the progress of a sort under way (else None).

    The total is the read ones and those not read that began before this hour:
    one that began since waits to be over, so nothing is missing yet. The 7
    days end on the next whole hour, as the page's reads do, so both count the
    same sessions."""
    config = config_for(project)
    unit = getattr(config, "unit", None) or SESSIONS
    now = timezone.now()
    until = now.replace(minute=0, second=0, microsecond=0)
    ends = until if until == now else until + timedelta(hours=1)
    since = ends - timedelta(days=COVERAGE_DAYS)
    counts = facts(project, unit=unit, window=(since, ends)).aggregate(
        read=Count("id"),
        before=Count("id", filter=Q(started_at__lt=until)),
    )
    total = _coverage_total(project, config, unit, (since, until), counts["before"])
    last = TopicSessionFact.no_workspace_objects.filter(
        project_id=_pid(project)
    ).aggregate(latest=Max("read_at"))["latest"]
    return {
        "sessions_total": (
            None if total is None else counts["read"] + total - counts["before"]
        ),
        "sessions_sorted": counts["read"],
        "last_sorted_at": last.isoformat() if last else None,
        "sorting": sorting_progress(project, config),
    }


def active_centroids(project, lens: str) -> tuple[int, list[TopicCentroid]]:
    """``(taxonomy version, centroids)`` the lens sorts against: the newest
    taxonomy version that has centroid rows (a person's edit makes versions
    without any, which are passed over), and its centroids of open topics,
    those of a nightly run under way among them (``night``). ``(0, [])``
    before the first."""
    pid = _pid(project)
    version = TopicCentroid.no_workspace_objects.filter(
        project_id=pid, lens=lens
    ).aggregate(latest=Max("taxonomy_version"))["latest"]
    if not version:
        return 0, []
    rows = (
        TopicCentroid.no_workspace_objects.filter(
            night.sorted_into("topic__"),
            project_id=pid,
            lens=lens,
            taxonomy_version=version,
            topic__deleted=False,
        )
        .select_related("topic")
        .order_by("topic_id")
    )
    return int(version), list(rows)


# ─── Retention and erasure ───────────────────────────────────────────────────
def _live_of(project_id: str, ids: list[str]):
    """The live facts of these units, of every kind of unit. The kinds are
    named because the index that finds a unit (``topic_fact_unit_unique``)
    begins with them: asked for without, Postgres reads every fact the
    project has, and a removal holds the project meanwhile."""
    return TopicSessionFact._base_manager.filter(
        project_id=project_id,
        unit__in=TopicUnit.values,
        unit_id__in=ids,
        deleted=False,
    )


def tombstone_units(project_id: str, unit_ids: list[str]) -> int:
    """Soft-deletes the facts, assignments and map points of these units, and
    deletes what people said of their readings. Returns the facts it deleted
    (0 when none was left)."""
    from tracer.services.topics.erasure import _spellings

    ids = sorted(_spellings(unit_ids))
    if not ids:
        return 0
    now = timezone.now()
    with transaction.atomic():
        lock_project(project_id)
        # The facts before what hangs off them: a unit being placed right now
        # (``assign``) is waited for, so its new assignment is deleted too.
        fact_ids = list(
            _live_of(project_id, ids)
            .select_for_update(no_key=True)
            .order_by("pk")
            .values_list("id", flat=True)
        )
        TopicAssignment._base_manager.filter(
            Q(fact_id__in=fact_ids) | Q(unit_id__in=ids),
            project_id=project_id,
            deleted=False,
        ).update(deleted=True, deleted_at=now, updated_at=now)
        TopicMapPoint._base_manager.filter(
            Q(fact_id__in=fact_ids) | Q(unit_id__in=ids),
            project_id=project_id,
            deleted=False,
        ).update(deleted=True, deleted_at=now, updated_at=now)
        # What people said of the readings goes for good: it is of no use
        # without them.
        TopicReadingVerdict.objects.filter(fact_id__in=fact_ids).delete()
        changed = TopicSessionFact._base_manager.filter(id__in=fact_ids).update(
            deleted=True,
            deleted_at=now,
            updated_at=now,
            user_id="",
            summary="",
            lens_readings={},
            quotes=[],
            failure_mode="",
            attrs={},
            evals={},
            embeddings={},
            metrics={},
            signals={},
        )
        if changed:
            night.note_removed(project_id)
    return changed


def erase_units(project_id: str, unit_ids: list[str]) -> int:
    """Deletes for good the facts of these units, tombstoned ones included
    (their assignments and map points go with them), and drops the review
    quotes and root-cause evidence citing them. Returns the facts deleted."""
    given = {str(u).strip() for u in unit_ids or () if str(u or "").strip()}
    ids = sorted(given | set(_canonical_ids(given)))
    if not ids:
        return 0
    with transaction.atomic():
        # The tombstoned ones first, before the project is taken: no index
        # finds them by their unit, so this reads all there are, and every
        # writer would wait for it. One tombstoned meanwhile is found among
        # the live ones, which are looked up before them.
        fact_ids = set(_live_of(project_id, ids).values_list("pk", flat=True))
        fact_ids.update(
            TopicSessionFact._base_manager.filter(
                project_id=project_id, unit_id__in=ids, deleted=True
            ).values_list("pk", flat=True)
        )
        lock_project(project_id)
        fact_ids.update(_live_of(project_id, ids).values_list("pk", flat=True))
        rows = TopicSessionFact._base_manager.filter(pk__in=fact_ids)
        # As in ``tombstone_units``: the facts before what hangs off them.
        list(rows.select_for_update().order_by("pk").values_list("pk", flat=True))
        _, per_model = rows.delete()
        if fact_ids:
            night.note_removed(project_id)
        TopicAssignment._base_manager.filter(
            project_id=project_id, unit_id__in=ids
        ).delete()
        TopicMapPoint._base_manager.filter(
            project_id=project_id, unit_id__in=ids
        ).delete()
        try:
            from tracer.services.topics.erasure import scrub_quotes
        except ImportError:
            pass
        else:
            scrub_quotes(project_id, ids)
    return int(per_model.get(TopicSessionFact._meta.label, 0))


# ─── The report bridge ───────────────────────────────────────────────────────
def report_facts(run, lens: str) -> list[dict]:
    """The run's kept units as fact-like rows (the Phase 1 bridge): outcome
    as the API's bucket, the report category as ``topic_id`` and its
    sub-category as ``sub_topic_id``."""
    from tracer.models.insights import InsightUnit

    rows = []
    units = (
        InsightUnit.objects.filter(run=run, included=True)
        .exclude(status="failed")
        .order_by("id")
    )
    for unit in units.iterator(chunk_size=500):
        facets = unit.facets if isinstance(unit.facets, dict) else {}
        metrics = unit.metrics if isinstance(unit.metrics, dict) else {}
        outcome = str(facets.get("outcome") or "").strip().lower()
        sentiment = facets.get("sentiment")
        cost = metrics.get("cost_usd", metrics.get("cost"))
        rows.append(
            {
                "unit_id": unit.unit_id,
                "started_at": unit.time,
                "outcome": OUTCOME_BUCKET.get(
                    _OUTCOME_ALIASES.get(outcome, outcome), "unclear"
                ),
                "sentiment": sentiment
                if isinstance(sentiment, int | float)
                and not isinstance(sentiment, bool)
                else None,
                "feeling": "",
                "failure_present": bool(facets.get("failure_present")),
                "signals": {},
                "metrics": {
                    "cost_usd": cost if isinstance(cost, int | float) else None,
                    "latency_ms": metrics.get("latency_ms")
                    if isinstance(metrics.get("latency_ms"), int | float)
                    else None,
                },
                "attrs": {},
                "evals": {},
                "user_id": unit.user_id or "",
                "topic_id": unit.category_id or None,
                "sub_topic_id": unit.sub_category_id or None,
            }
        )
    return rows
