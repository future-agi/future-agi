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
import uuid
from datetime import datetime, timedelta

import structlog
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Max, Q
from django.utils import timezone

from tracer.models.topics import (
    OUTCOME_BUCKET,
    FactOutcome,
    Topic,
    TopicAssignment,
    TopicCentroid,
    TopicConfig,
    TopicConfigStatus,
    TopicMapPoint,
    TopicSessionFact,
    TopicStatus,
    TopicTaxonomySource,
    TopicTaxonomyVersion,
)

logger = structlog.get_logger(__name__)

Window = tuple[datetime, datetime]

MAP_ONLY_LENS = "did"
OTHER = "Other"
OTHER_STATUS = "other"
HUMAN = "human"
SESSIONS = "sessions"
# A merge chain is followed this far at most.
MERGE_HOPS = 10
COVERAGE_DAYS = 7
COVERAGE_TTL_S = 600
OPEN_STATUSES = (TopicStatus.ACTIVE, TopicStatus.CANDIDATE)
# Fields a caller may not set through upsert_fact.
_FACT_KEYS_FIXED = frozenset(
    {"id", "pk", "project", "project_id", "unit", "unit_id", "created_at"}
)
# An update of only these is a merge (a new lens on a stored reading), not a
# new reading, so it does not count as one more read.
_MERGE_ONLY_KEYS = frozenset({"lens_readings", "embeddings", "embed_model"})
_OUTCOME_ALIASES = {"partial": FactOutcome.PARTIALLY_RESOLVED}


def _pid(project) -> str:
    """A project's id, from the project or its id."""
    return str(getattr(project, "pk", project))


def canonical_unit_id(unit_id) -> str:
    """A unit id as stored: a uuid as its dashed lower-case form, anything
    else as given, without surrounding spaces."""
    text = str(unit_id if unit_id is not None else "").strip()
    try:
        return str(uuid.UUID(text))
    except (ValueError, AttributeError, TypeError):
        return text


def _canonical_ids(unit_ids) -> list[str]:
    seen: dict[str, None] = {}
    for unit_id in unit_ids or ():
        canonical = canonical_unit_id(unit_id)
        if canonical:
            seen.setdefault(canonical, None)
    return list(seen)


def _fact_field_names() -> frozenset[str]:
    return (
        frozenset(field.name for field in TopicSessionFact._meta.concrete_fields)
        - _FACT_KEYS_FIXED
    )


def _outcome(value) -> str:
    text = str(value or "").strip().lower()
    text = _OUTCOME_ALIASES.get(text, text)
    return text if text in FactOutcome.values else FactOutcome.UNCLEAR


def _fact_values(fields: dict) -> dict:
    """The fields a fact may take, unknown names left out."""
    allowed = _fact_field_names()
    values = {name: value for name, value in fields.items() if name in allowed}
    if "outcome" in values:
        values["outcome"] = _outcome(values["outcome"])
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


def upsert_fact(
    project,
    unit: str,
    unit_id: str,
    *,
    replaces: TopicSessionFact | uuid.UUID | None = None,
    **fields,
) -> TopicSessionFact | None:
    """Writes the unit's reading: updates the live fact (one more read, read
    now) or creates it. An update of only ``lens_readings``, ``embeddings``
    and ``embed_model`` merges a new lens into the reading and is not a
    read. A concurrent first write is retried once as an update.

    ``replaces`` is the fact (or its id) the caller loaded before it read the
    unit. When that fact is no longer the unit's live one, the unit was
    removed meanwhile: nothing is written, and None is returned."""
    replaced = getattr(replaces, "pk", replaces)
    pid = _pid(project)
    canonical = canonical_unit_id(unit_id)
    values = _fact_values(fields)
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
                    return fact
                create = dict(values)
                create.setdefault("reads", 1)
                create.setdefault("read_at", now)
                return TopicSessionFact._base_manager.create(
                    project_id=pid, unit=unit, unit_id=canonical, **create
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
) -> TopicAssignment | None:
    """Places the fact in the lens's topic (None is Other). A person's row is
    replaced only by another person's (``assigned_by="human"``). A fact
    removed since the caller loaded it is placed nowhere: None is returned."""
    pid = _pid(project)
    if str(fact.project_id) != pid or fact.deleted:
        raise ValueError("Assignments require a live fact in this project.")
    fields = {
        "topic_id": topic_id or None,
        "sub_topic_id": sub_topic_id or None,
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
                    project_id=pid, lens=lens, fact_id=fact.pk, **fields
                )
        except IntegrityError:
            if attempt:
                raise
    raise RuntimeError("unreachable")  # pragma: no cover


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
    if unit_ids is not None:
        qs = qs.filter(unit_id__in=_canonical_ids(unit_ids))
    return qs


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
    if unit_ids is not None:
        qs = qs.filter(unit_id__in=_canonical_ids(unit_ids))
    if topic_ids is not None:
        ids = _expand_merged(project, lens, topic_ids)
        qs = qs.filter(Q(topic_id__in=ids) | Q(sub_topic_id__in=ids))
    if not include_other:
        qs = qs.filter(topic__isnull=False)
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
        if (
            topic is None
            or topic.deleted
            or topic.status in (TopicStatus.HIDDEN, TopicStatus.MERGED)
        ):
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
    project, config, unit: str, window: Window, sorted_count: int
) -> int | None:
    """Count only the matching scope and refresh when the sorted count moves.

    The source and the worker are independent. A stale or incomplete count
    cannot serve as a denominator for the later worker snapshot.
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
    key = f"topics-coverage-total:{_pid(project)}:{digest}:{sorted_count}"
    cached = cache.get(key)
    if isinstance(cached, int) and cached >= sorted_count:
        return cached
    try:
        from ee.agenthub.topics.discover import scope_with_window
        from tracer.services import instant_eval_rows as rows
        from tracer.services.topics.sweep import environment_scope

        scope = list(getattr(config, "scope_filters", None) or [])
        scope += environment_scope(getattr(config, "environment", "") or "")
        population = rows.count_population(
            _pid(project), unit, scope_with_window(scope, window)
        )
        total = int(population.count)
        if total < sorted_count or getattr(population, "lower_bound", False):
            return None
    except Exception:  # noqa: BLE001 - an unknown total is shown as unknown
        logger.warning("topics_coverage_total_unavailable", project_id=_pid(project))
        return None
    cache.set(key, total, timeout=COVERAGE_TTL_S)
    return total


def _progress(done, total) -> dict | None:
    try:
        done, total = int(done or 0), int(total or 0)
    except (TypeError, ValueError):
        return None
    pct = min(1.0, done / total) if total > 0 else 0.0
    return {"done": done, "total": total, "pct": round(pct, 4)}


def sorting_progress(project, config) -> dict | None:
    status = getattr(config, "status", None)
    if status == TopicConfigStatus.BACKFILLING:
        backfill = getattr(config, "backfill_progress", None) or {}
        if isinstance(backfill, dict) and backfill.get("total"):
            return _progress(backfill.get("done"), backfill.get("total"))
        return {"done": 0, "total": 0, "pct": 0.0}
    done = total = 0
    sorting = False
    for progress in Topic.no_workspace_objects.filter(
        project_id=_pid(project), status__in=OPEN_STATUSES
    ).values_list("sort_progress", flat=True):
        if not isinstance(progress, dict):
            continue
        if progress.get("started_at") and not progress.get("finished_at"):
            sorting = True
            done += int(progress.get("done") or 0)
            total += int(progress.get("total") or 0)
    return _progress(done, total) if sorting else None


def coverage(project) -> dict:
    """``{sessions_total, sessions_sorted, last_sorted_at, sorting}`` over
    the last 7 days: the units in scope, the ones read, when the last was
    read (ISO), and the progress of a sort under way (else None)."""
    config = config_for(project)
    unit = getattr(config, "unit", None) or SESSIONS
    now = timezone.now()
    window = (now - timedelta(days=COVERAGE_DAYS), now)
    sorted_count = facts(project, unit=unit, window=window).count()
    last = TopicSessionFact.no_workspace_objects.filter(
        project_id=_pid(project)
    ).aggregate(latest=Max("read_at"))["latest"]
    return {
        "sessions_total": _coverage_total(project, config, unit, window, sorted_count),
        "sessions_sorted": sorted_count,
        "last_sorted_at": last.isoformat() if last else None,
        "sorting": sorting_progress(project, config),
    }


def active_centroids(project, lens: str) -> tuple[int, list[TopicCentroid]]:
    """``(taxonomy version, centroids)`` the lens sorts against: the newest
    taxonomy version that has centroid rows (a person's edit makes versions
    without any, which are passed over), and its centroids of open topics.
    ``(0, [])`` before the first."""
    pid = _pid(project)
    version = TopicCentroid.no_workspace_objects.filter(
        project_id=pid, lens=lens
    ).aggregate(latest=Max("taxonomy_version"))["latest"]
    if not version:
        return 0, []
    rows = (
        TopicCentroid.no_workspace_objects.filter(
            project_id=pid,
            lens=lens,
            taxonomy_version=version,
            topic__deleted=False,
            topic__status__in=OPEN_STATUSES,
        )
        .select_related("topic")
        .order_by("topic_id")
    )
    return int(version), list(rows)


# ─── Retention and erasure ───────────────────────────────────────────────────
def tombstone_units(project_id: str, unit_ids: list[str]) -> int:
    """Soft-deletes the facts, assignments and map points of these units.
    Returns the facts it deleted (0 when none was left)."""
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
            TopicSessionFact._base_manager.select_for_update(no_key=True)
            .filter(project_id=project_id, unit_id__in=ids, deleted=False)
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
        lock_project(project_id)
        rows = TopicSessionFact._base_manager.filter(
            project_id=project_id, unit_id__in=ids
        )
        # As in ``tombstone_units``: the facts before what hangs off them.
        list(rows.select_for_update().order_by("pk").values_list("pk", flat=True))
        _, per_model = rows.delete()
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
