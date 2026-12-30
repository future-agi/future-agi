"""Tag edits on traces, and the tags a trace shows.

An edit is stored in ``saved_tags`` (``writers.tags``): every reader shows a
trace's saved tags in place of those it was ingested with. ``tag_traces``, the
core of the public bulk tag route, also edits the Postgres row of a trace that
has one; a trace that came through the collector has none.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

import structlog
from django.db import connection, transaction

from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.writers import deletes
from tracer.services.trajectdb.writers.adapter import trace_key
from tracer.services.trajectdb.writers.tags import (
    ENTITY_TRACE,
    SavedTagsError,
    normalize_tag_items,
    parse_ingested_tags,
    read_saved_tags,
    write_saved_tags_batch,
)
from tracer.services.trajectdb.writers.traces import (
    live_trace_rows,
    store_traces_on_commit,
)

logger = structlog.get_logger(__name__)

# A project scope larger than this is a caller's mistake.
_MAX_PROJECTS = 4096


class TraceTagsNotFound(LookupError):
    """No unambiguous live trace exists in the caller's project scope."""


def _live_projects(trace_id, project_ids) -> list[str]:
    """Those of ``project_ids`` that hold a live span of the trace."""
    projects = list(dict.fromkeys(str(value) for value in project_ids))
    if not projects:
        return []
    if len(projects) > _MAX_PROJECTS:
        raise ValueError("Trace tag project scope is too large")
    rows = (
        get_trajectdb_client()
        .query(
            """
            SELECT DISTINCT project_id
            FROM spans
            WHERE project_id IN {project_ids:Array(String)}
              AND trace_id = {trace_id:String}
            """,
            {"project_ids": projects, "trace_id": trace_key(trace_id)},
            timeout_seconds=_TAG_READ_TIMEOUT_MS / 1000,
        )
        .rows
    )
    return [str(row[0]) for row in rows]


def _read_trace_rows(_analytics, *, trace_id, project_ids, projection=None):
    """A row per project that holds the trace; ``views/trace.py`` asks only
    whether there is one. Goes when the view asks TrajectDB itself."""
    return [
        {"project_id": project_id}
        for project_id in _live_projects(trace_id, project_ids)
    ]


def ingested_trace_tags(project_id, trace_ids) -> dict[str, list]:
    """``{trace id: tags}`` the traces were stored with, before any edit.

    The trace's own row (``curated_traces``) when it has one, else the tags of
    all its spans, each once, in the spans' order: an SDK can set a trace's tags
    on any of them. A trace with neither is absent.
    """
    ids = list(dict.fromkeys(trace_key(trace_id) for trace_id in trace_ids))
    if not ids:
        return {}
    timeout = _TAG_READ_TIMEOUT_MS / 1000
    found: dict[str, list] = {
        row["trace_id"]: parse_ingested_tags(row["tags"])
        for row in live_trace_rows(
            [project_id], ids, columns=("trace_id", "tags"), timeout_seconds=timeout
        )
    }
    without_row = [trace_id for trace_id in ids if trace_id not in found]
    if without_row:
        rows = (
            get_trajectdb_client()
            .query(
                """
                SELECT trace_id, tags
                FROM spans
                WHERE project_id = {project_id:String}
                  AND trace_id IN {trace_ids:Array(String)}
                  AND notEmpty(tags)
                ORDER BY start_ns, span_id
                """,
                {"project_id": str(project_id), "trace_ids": without_row},
                timeout_seconds=timeout,
            )
            .rows
        )
        for trace_id, tags in rows:
            known = found.setdefault(str(trace_id), [])
            known.extend(tag for tag in tags if tag not in known)
    return found


def update_collector_trace_tags(*, trace_id, project_ids, tags, updated_by=None):
    """Replace the tags of a trace that has no Postgres row."""
    from tracer.models.project import Project

    # A producer-controlled trace id need not be unique across projects. Never
    # choose an arbitrary project; the caller can pin it via project_id instead.
    projects = _live_projects(trace_id, project_ids)
    if len(projects) != 1:
        raise TraceTagsNotFound
    project = Project.no_workspace_objects.filter(id=projects[0]).first()
    if project is None:
        raise TraceTagsNotFound
    _save_trace_tags(project, {trace_key(trace_id): list(tags)}, updated_by)
    return {"id": trace_key(trace_id), "tags": [_tag_name(tag) for tag in tags]}


def read_collector_trace_tags(_analytics=None, *, trace_id, project_id):
    """The tags the trace shows: the saved ones, an empty list included, else
    the ingested ones. None when the project has no live span of it."""
    key = trace_key(trace_id)
    saved = _saved_trace_tags(project_id, [key])
    if key in saved:
        return saved[key]
    if not _live_projects(key, [project_id]):
        return None
    return ingested_trace_tags(project_id, [key]).get(key, [])


def collector_trace_tag_names(project_id, trace_ids) -> dict[str, list[str]]:
    """``{trace id: tag names}`` these traces show; one without a tag is absent.

    For a producer that sends a stored trace again: its spans replace the
    stored ones whole, so a tag it is not given is lost.
    """
    ids = [trace_key(trace_id) for trace_id in trace_ids]
    if not ids:
        return {}
    shown = {
        **ingested_trace_tags(project_id, ids),
        **_saved_trace_tags(project_id, ids),
    }
    names = {trace_id: _names(tags) for trace_id, tags in shown.items()}
    return {trace_id: found for trace_id, found in names.items() if found}


def _names(tags: Iterable) -> list[str]:
    names = (_tag_name(tag) for tag in tags)
    return [name for name in names if isinstance(name, str) and name]


# ---------------------------------------------------------------------------
# add and remove (the public bulk tag route)
# ---------------------------------------------------------------------------


def _tag_name(tag):
    return tag.get("name") if isinstance(tag, dict) else tag


def merge_tags(old, add, remove):
    """``(old + add) - remove`` by tag name, each name once.

    Old tags come first and keep their shape (the UI's ``{name, color}``
    objects stay objects); added names follow in ``add`` order. A tag whose
    name is not a string is kept as it is.
    """
    removed = set(remove)
    merged, seen = [], set()
    for tag in [*old, *add]:
        name = _tag_name(tag)
        if not isinstance(name, str):
            merged.append(tag)
            continue
        if name in removed or name in seen:
            continue
        seen.add(name)
        merged.append(tag)
    return merged


# Each read of tags or live spans answers within this budget, or is cancelled.
_TAG_READ_TIMEOUT_MS = 5000
# A call waits at most this long for another public tag call on the project;
# then Postgres raises OperationalError and the collector ids are ``failed``.
_SET_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


def _saved_trace_tags(
    project_id, trace_ids, *, entity_type: str = ENTITY_TRACE
) -> dict[str, list]:
    """``{trace id: saved tags}`` of the traces (or spans, with ``entity_type``)
    with a live saved row. Raises ``SavedTagsError`` when the read fails: an
    edit that started from any other list would drop the saved tags."""
    return read_saved_tags(
        project_id=project_id,
        entity_type=entity_type,
        entity_ids=trace_ids,
        timeout_seconds=_TAG_READ_TIMEOUT_MS / 1000,
    )


def _savable_tags(tags):
    """``tags`` as a saved row holds them: names and ``{name, color}`` objects."""
    items = []
    for tag in tags:
        name = _tag_name(tag)
        if not isinstance(name, str) or not name:
            continue
        color = tag.get("color") if isinstance(tag, dict) else None
        items.append({"name": name, "color": color} if isinstance(color, str) else name)
    return items


def _save_trace_tags(project, edited, updated_by):
    """Save the new tags of the ``edited`` traces. Raises ``SavedTagsError``."""
    write_saved_tags_batch(
        project_id=project.id,
        entity_type=ENTITY_TRACE,
        tags_by_entity={
            trace_id: _savable_tags(tags) for trace_id, tags in edited.items()
        },
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        updated_by=updated_by,
    )


def _lock_project_collector_tags(project_id):
    """Serialize public tag calls on one project until the transaction ends.

    One transaction-scoped advisory lock per call, keyed on the project: a
    call of any size takes one slot of Postgres's shared lock table, never one
    per trace. Public tag calls on one project read and write one after the
    other; calls on different projects do not wait on each other.

    Gap: the Observe UI's tag edit and the automation tag action
    (``update_collector_trace_tags``) do not take this lock, so they can still
    race a public call on the same trace.
    """
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        # Lasts until the transaction ends; this is its only lock wait.
        cursor.execute(_SET_LOCK_TIMEOUT)
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            [f"trace_tags:{project_id}"],
        )


def _tag_collector_traces(project, trace_ids, add, remove, outcome, updated_by):
    """Tag the collector-only traces among ``trace_ids``; record each in ``outcome``.

    At most three reads and one insert. Ids with no live span (never ingested,
    deleted, or of another project) are not found. The first TrajectDB error
    ends the work of the call: the ids it left undone are ``failed``.
    """
    project_id = str(project.id)
    if not trace_ids:
        return
    try:
        live = deletes.live_span_counts(
            project_id, trace_ids, timeout_ms=_TAG_READ_TIMEOUT_MS
        )
    except Exception as exc:  # noqa: BLE001 - reported per id in ``failed``
        _failed(outcome, trace_ids, project_id, "live_spans", exc)
        return
    candidates = [trace_id for trace_id in trace_ids if live.get(trace_id)]
    if not candidates:
        return
    stage = "lock"
    edited: dict[str, list] = {}
    unchanged: list[str] = []
    try:
        with transaction.atomic():
            # Taken before the tags are read and held through the insert.
            _lock_project_collector_tags(project_id)
            stage = "read"
            saved = _saved_trace_tags(project_id, candidates)
            ingested = ingested_trace_tags(
                project_id, [t for t in candidates if t not in saved]
            )
            for trace_id in candidates:
                old = saved.get(trace_id, ingested.get(trace_id, []))
                merged = merge_tags(old, add, remove)
                if merged == old:
                    unchanged.append(trace_id)
                else:
                    edited[trace_id] = merged
            stage = "write"
            _save_trace_tags(project, edited, updated_by)
    except Exception as exc:  # noqa: BLE001 - reported per id in ``failed``
        if stage != "write":
            # A lock wait that timed out, or a read.
            _failed(outcome, candidates, project_id, stage, exc)
            return
        _failed(outcome, list(edited), project_id, stage, exc)
        outcome.update(dict.fromkeys(unchanged, "unchanged"))
        return
    outcome.update(dict.fromkeys(unchanged, "unchanged"))
    outcome.update(dict.fromkeys(edited, "updated"))


def _failed(outcome, trace_ids, project_id, stage, exc):
    logger.warning(
        "collector_trace_tags_failed",
        project_id=str(project_id),
        stage=stage,
        n_traces=len(trace_ids),
        error_type=type(exc).__name__,
    )
    outcome.update(dict.fromkeys(trace_ids, "failed"))


@dataclass
class TagTracesResult:
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _result(trace_ids, outcome) -> TagTracesResult:
    result = TagTracesResult()
    for trace_id in trace_ids:
        state = outcome.get(trace_id)
        if state is not None:
            getattr(result, state).append(trace_id)
    return result


def tag_traces(
    project, trace_ids, *, add, remove, on_done=None, updated_by=None
) -> TagTracesResult:
    """Add and remove tags on ``project``'s live traces among ``trace_ids``.

    ``trace_ids`` are distinct canonical UUID strings. A trace with a Postgres
    row in the project is edited there, and its ``curated_traces`` row once that
    commits, as the Observe UI's tag edit does; a deleted one is not found
    and never looked up in TrajectDB. Any other id is looked up in TrajectDB,
    scoped to this project only (see ``_tag_collector_traces``). An id found in
    neither is in none of the result's lists. Each list keeps the order of
    ``trace_ids``.

    ``on_done(result)`` runs once with what was done, also when a later step
    raises, so Postgres changes that committed are always reported (audited).

    ``add`` takes only the names saved tags accept (``InvalidTagsError``
    otherwise, before anything is read), and a trace whose saved row cannot be
    read or written is ``failed`` and unchanged in Postgres. ``updated_by`` is
    recorded on the saved rows.
    """
    from tracer.models.trace import Trace

    add = normalize_tag_items(list(add))
    outcome: dict[str, str | None] = {}
    try:
        postgres: dict[str, str | None] = {}
        live: list[str] = []
        edited: dict[str, list] = {}
        try:
            with transaction.atomic():
                # Every row of the project, deleted ones too: a deleted trace is
                # not found here and must not fall through to TrajectDB.
                traces = list(
                    Trace._base_manager.select_for_update(of=("self",))
                    .filter(project=project, id__in=trace_ids)
                    .order_by("id")
                )
                postgres.update((str(t.id), None) for t in traces if t.deleted)
                live = [str(t.id) for t in traces if not t.deleted]
                saved = _saved_trace_tags(project.id, live)
                for trace in traces:
                    trace_id = str(trace.id)
                    if trace.deleted:
                        continue
                    old = saved.get(trace_id)
                    if old is None:
                        old = trace.tags if isinstance(trace.tags, list) else []
                    merged = merge_tags(old, add, remove)
                    if merged == old:
                        postgres[trace_id] = "unchanged"
                        continue
                    trace.tags = merged
                    trace.save(update_fields=["tags", "updated_at"])
                    postgres[trace_id] = "updated"
                    edited[trace_id] = merged
                _save_trace_tags(project, edited, updated_by)
        except SavedTagsError as exc:
            # Rolled back. A failed write undid the edits; a failed read came
            # before any of them.
            _failed(postgres, list(edited) or live, project.id, "saved_tags", exc)
        # Recorded only once committed.
        outcome.update(postgres)
        store_traces_on_commit(
            trace_id for trace_id, state in postgres.items() if state == "updated"
        )
        _tag_collector_traces(
            project,
            [trace_id for trace_id in trace_ids if trace_id not in outcome],
            add,
            remove,
            outcome,
            updated_by,
        )
    finally:
        result = _result(trace_ids, outcome)
        if on_done is not None:
            on_done(result)
    return result


def audit_tagging(project, updated, *, actor, source, add, remove, api_key=None):
    """One audit entry for the traces whose tags changed; none when none did."""
    if not updated:
        return
    from accounts.models.audit_log import AuditAction, AuditLog, AuditScope

    AuditLog.objects.create(
        organization_id=project.organization_id,
        actor=actor,
        action=AuditAction.TRACES_TAGGED,
        scope=AuditScope.WORKSPACE,
        target_id=project.id,
        metadata={
            "source": source,
            "project_id": str(project.id),
            "workspace_id": (
                str(project.workspace_id) if project.workspace_id else None
            ),
            "api_key_id": str(api_key.pk) if api_key is not None else None,
            "trace_ids": list(updated),
            "count": len(updated),
            "add": list(add),
            "remove": list(remove),
        },
    )
