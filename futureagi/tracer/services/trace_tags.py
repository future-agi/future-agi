"""Tag updates for collector traces whose authoritative row lives in CH25.

Also the core of the public bulk tag route: ``tag_traces`` adds and removes
tags on one project's traces, through the Postgres row when the trace has one
and through the ClickHouse ``traces`` row (the same read and insert as the
Observe UI's tag edit) when it is collector-only. While saved tags are on, the
edit starts from the trace's saved tags and is saved there too, because every
reader shows those in place of the others.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

import structlog
from django.db import connection, transaction

from tracer.services.clickhouse.v2 import collector_tombstones, trace_writer
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_enabled
from tracer.services.clickhouse.v2.saved_tags_guard import read_saved_tags_tolerant
from tracer.services.clickhouse.v2.saved_tags_overlay import (
    build_saved_tags_query,
    saved_tags_from_rows,
)
from tracer.services.clickhouse.v2.saved_tags_writer import (
    ENTITY_TRACE,
    SavedTagsError,
    normalize_tag_items,
    write_saved_tags_batch,
)

logger = structlog.get_logger(__name__)


class TraceTagsNotFound(LookupError):
    """No unambiguous live trace exists in the caller's project scope."""


def _read_trace_rows(analytics, *, trace_id, project_ids, projection):
    project_ids = tuple(dict.fromkeys(str(value) for value in project_ids))
    if not project_ids:
        return []
    if len(project_ids) > 4096:
        raise ValueError("Trace tag project scope is too large")
    return analytics.execute_ch_query(
        f"""
        SELECT {projection}
        FROM traces
        PREWHERE project_id IN %(tag_project_ids)s
          AND id = %(tag_trace_id)s
        GROUP BY project_id, id
        HAVING argMax(is_deleted, _version) = 0
        LIMIT 2
        """,
        {
            "tag_project_ids": project_ids,
            "tag_trace_id": str(trace_id),
        },
        timeout_ms=5000,
        settings={"max_threads": 1},
    ).data


def _read_collector_trace_row(*, trace_id, project_ids):
    """The trace's latest live row, as a column dict; one row or not found.

    Use a tuple so nullable columns come from the *same* latest row, including
    NULL values.
    """
    columns = trace_writer._TRACE_COLUMNS
    rows = _read_trace_rows(
        V2AnalyticsQueryService(),
        trace_id=str(UUID(str(trace_id))),
        project_ids=project_ids,
        projection=f"argMax(tuple({', '.join(columns)}), _version) AS trace_row",
    )
    # A producer-controlled trace id need not be unique across projects. Never
    # choose an arbitrary project; the caller can pin it via project_id instead.
    if len(rows) != 1:
        raise TraceTagsNotFound
    return dict(zip(columns, rows[0]["trace_row"], strict=True))


def _with_tags(row, tag_names):
    """``row`` with ``tag_names`` and a newer version, ready to insert again.

    Keep created_at unchanged: it is the CH partition key. The existing list's
    argMax(tags, _version) sees this write without dictionary lag.
    """
    row["tags"] = json.dumps(tag_names, ensure_ascii=False)
    row["updated_at"] = datetime.now(UTC)
    row["_version"] = max(time.time_ns(), int(row["_version"]) + 1)
    return row


def _insert_trace_rows(rows):
    """Insert whole ``traces`` rows in one insert.

    This is the authoritative edit, not best-effort PG mirroring. Do not
    acknowledge success until the existing CH write client accepts the rows.
    """
    columns = trace_writer._TRACE_COLUMNS
    try:
        trace_writer._get_client().insert(
            "traces",
            [[row[column] for column in columns] for row in rows],
            column_names=list(columns),
        )
    except Exception:
        trace_writer._reset_client()
        raise


def _write_collector_trace_tags(row, tag_names):
    """Insert ``row`` again with ``tag_names`` and a newer version."""
    _insert_trace_rows([_with_tags(row, tag_names)])


def update_collector_trace_tags(*, trace_id, project_ids, tags):
    """Replace tags without fabricating PG metadata or rewriting span content."""
    row = _read_collector_trace_row(trace_id=trace_id, project_ids=project_ids)
    # CH consumers expect tag names, not PG's rich objects. The UI derives
    # colors from names when reading legacy/string tags.
    tag_names = [tag["name"] if isinstance(tag, dict) else tag for tag in tags]
    _write_collector_trace_tags(row, tag_names)
    return {"id": str(row["id"]), "tags": tag_names}


def read_collector_trace_tags(analytics, *, trace_id, project_id):
    """Use the list's trace-level tag source; None means no live trace row.

    An empty list is an explicit clear and must not fall back to root-span tags.
    The caller has already proven this project's trace identity via scoped spans.
    """
    rows = _read_trace_rows(
        analytics,
        trace_id=trace_id,
        project_ids=[project_id],
        projection="argMax(tags, _version) AS tags",
    )
    if not rows:
        return None
    return json.loads(rows[0]["tags"] or "[]")


def collector_trace_tag_names(project_id, trace_ids) -> dict[str, list[str]]:
    """``{trace id: tag names}`` of the project's live tagged ``traces`` rows.

    For a producer that sends a stored trace again: the collector writes the
    ``traces`` row whole, so a tag it is not given is lost. A trace with no
    row or no tag is absent. Reads the tags only, never the trace's content.
    """
    if not trace_ids:
        return {}
    rows = (
        V2AnalyticsQueryService()
        .execute_ch_query(
            """
        SELECT toString(id) AS trace_id, argMax(tags, _version) AS latest_tags
        FROM traces
        PREWHERE project_id = %(tag_project_id)s
          AND id IN %(tag_trace_ids)s
        GROUP BY project_id, id
        HAVING argMax(is_deleted, _version) = 0
        """,
            {"tag_project_id": str(project_id), "tag_trace_ids": tuple(trace_ids)},
            timeout_ms=_TAG_READ_TIMEOUT_MS,
            settings={"max_threads": 1},
            server_execution_cap_ms=_TAG_READ_TIMEOUT_MS,
        )
        .data
    )
    found: dict[str, list[str]] = {}
    for row in rows or []:
        trace_id = str(row["trace_id"])
        tags = _collector_tags({"id": trace_id, "tags": row["latest_tags"]})
        names = [_tag_name(tag) for tag in tags]
        kept = [name for name in names if isinstance(name, str) and name]
        if kept:
            found[trace_id] = kept
    return found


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


# The one batched read of collector rows answers within this budget; the
# server aborts it after the same time (``max_execution_time``). The live span
# count read before it has the same server cap.
_TAG_READ_TIMEOUT_MS = 5000
# A call waits at most this long for another public tag call on the project;
# then Postgres raises OperationalError and the collector ids are ``failed``.
_SET_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


def _collector_tags(row):
    """The tag list of a ``traces`` row; unreadable tags read as empty."""
    tags = row.get("tags")
    if isinstance(tags, list):
        return tags
    try:
        tags = json.loads(tags or "[]")
    except (TypeError, ValueError):
        tags = None
    if not isinstance(tags, list):
        logger.warning("collector_trace_tags_unreadable", trace_id=str(row["id"]))
        return []
    return tags


def _saved_trace_tags(
    project_id, trace_ids, *, entity_type: str = ENTITY_TRACE
) -> dict[str, list]:
    """``{trace id: saved tags}`` of the traces (or spans, with ``entity_type``)
    with a live saved row; empty while saved tags are off.

    Raises ``SavedTagsError`` when the read fails: an edit that started from
    any other list would drop the saved tags.
    """
    if not trace_ids or not saved_tags_enabled():
        return {}
    query, params = build_saved_tags_query(
        project_id=project_id, entity_type=entity_type, entity_ids=trace_ids
    )

    def read():
        return (
            V2AnalyticsQueryService()
            .execute_ch_query(
                query,
                params,
                timeout_ms=_TAG_READ_TIMEOUT_MS,
                settings={"max_threads": 1},
                server_execution_cap_ms=_TAG_READ_TIMEOUT_MS,
            )
            .data
        )

    try:
        rows: list[dict] = read_saved_tags_tolerant(read, default=[])
    except Exception as exc:
        raise SavedTagsError("saved tags could not be read") from exc
    return saved_tags_from_rows((row["entity_id"], row["latest_tags"]) for row in rows)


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
    """Save the new tags of the ``edited`` traces, while saved tags are on."""
    if not edited or not saved_tags_enabled():
        return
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


def _read_collector_trace_rows(*, project_id, trace_ids) -> dict[str, dict]:
    """``{trace id: latest live row}`` of the project's ``traces`` rows, one query.

    The same row read as ``_read_collector_trace_row`` (a tuple, so nullable
    columns come from the same latest row), for many ids of one project.
    """
    columns = trace_writer._TRACE_COLUMNS
    column_list = ", ".join(columns)
    rows = (
        V2AnalyticsQueryService()
        .execute_ch_query(
            f"""
        SELECT argMax(tuple({column_list}), _version) AS trace_row
        FROM traces
        PREWHERE project_id = %(tag_project_id)s
          AND id IN %(tag_trace_ids)s
        GROUP BY project_id, id
        HAVING argMax(is_deleted, _version) = 0
        """,
            {"tag_project_id": str(project_id), "tag_trace_ids": tuple(trace_ids)},
            timeout_ms=_TAG_READ_TIMEOUT_MS,
            settings={"max_threads": 1},
            server_execution_cap_ms=_TAG_READ_TIMEOUT_MS,
        )
        .data
    )
    found = {}
    for item in rows:
        row = dict(zip(columns, item["trace_row"], strict=True))
        found[str(row["id"])] = row
    return found


def _lock_project_collector_tags(project_id):
    """Serialize public tag calls on one project until the transaction ends.

    One transaction-scoped advisory lock per call, keyed on the project: a
    call of any size takes one slot of Postgres's shared lock table, never one
    per trace. Public tag calls on one project read and write one after the
    other; calls on different projects do not wait on each other.

    Gaps: the Observe UI's tag edit and the automation tag action
    (``update_collector_trace_tags``) do not take this lock, so they can still
    race a public call on the same trace. The re-insert of the whole row can
    also race with collector ingest writing the same trace.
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

    At most one span read, one row read and one insert, and one more read and
    insert while saved tags are on. Ids with no live span (never ingested,
    deleted, or of another project) and ids with no ``traces`` row are not
    found. The first ClickHouse error ends the ClickHouse work of the call:
    the ids it left undone are ``failed``.
    """
    project_id = str(project.id)
    if not trace_ids or not collector_tombstones.clickhouse_reads_enabled():
        # Without ClickHouse there are no collector-only traces to find.
        return
    try:
        live = collector_tombstones.live_span_counts(
            project_id, trace_ids, server_execution_cap_ms=_TAG_READ_TIMEOUT_MS
        )
    except Exception as exc:  # noqa: BLE001 - reported per id in ``failed``
        _failed(outcome, trace_ids, project_id, "live_spans", exc)
        return
    candidates = [trace_id for trace_id in trace_ids if live.get(trace_id)]
    if not candidates:
        return
    rows = None
    stage = "lock"
    changed, unchanged = [], []
    try:
        with transaction.atomic():
            # Taken before the rows read and held through the insert.
            _lock_project_collector_tags(project_id)
            stage = "read"
            saved = _saved_trace_tags(project_id, candidates)
            rows = _read_collector_trace_rows(
                project_id=project_id, trace_ids=candidates
            )
            edited = {}
            for trace_id in candidates:
                row = rows.get(trace_id)
                if row is None:
                    continue
                old = saved.get(trace_id)
                if old is None:
                    old = _collector_tags(row)
                merged = merge_tags(old, add, remove)
                if merged == old:
                    unchanged.append(trace_id)
                    continue
                edited[trace_id] = merged
                # CH consumers expect tag names, not PG's rich objects.
                changed.append(
                    (trace_id, _with_tags(row, [_tag_name(tag) for tag in merged]))
                )
            if changed:
                _insert_trace_rows([row for _, row in changed])
                _save_trace_tags(project, edited, updated_by)
    except Exception as exc:  # noqa: BLE001 - reported per id in ``failed``
        if rows is None:
            # A lock wait that timed out, or the rows read.
            _failed(outcome, candidates, project_id, stage, exc)
            return
        failed_ids = [trace_id for trace_id, _ in changed]
        _failed(outcome, failed_ids, project_id, "write", exc)
        outcome.update(dict.fromkeys(unchanged, "unchanged"))
        return
    outcome.update(dict.fromkeys(unchanged, "unchanged"))
    outcome.update(dict.fromkeys((trace_id for trace_id, _ in changed), "updated"))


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
    row in the project is edited there, and copied to ClickHouse ``traces`` once
    committed, as the Observe UI's tag edit does; a deleted one is not found
    and never looked up in ClickHouse. Any other id is looked up in ClickHouse,
    scoped to this project only (see ``_tag_collector_traces``). An id found in
    neither is in none of the result's lists. Each list keeps the order of
    ``trace_ids``.

    ``on_done(result)`` runs once with what was done, also when a later step
    raises, so Postgres changes that committed are always reported (audited).

    While saved tags are on, ``add`` takes only the names they accept
    (``InvalidTagsError`` otherwise, before anything is read), and a trace
    whose saved row cannot be read or written is ``failed`` and unchanged in
    Postgres. ``updated_by`` is recorded on the saved rows.
    """
    from tracer.models.trace import Trace

    if saved_tags_enabled():
        add = normalize_tag_items(list(add))
    outcome: dict[str, str | None] = {}
    try:
        postgres: dict[str, str | None] = {}
        live: list[str] = []
        edited: dict[str, list] = {}
        try:
            with transaction.atomic():
                # Every row of the project, deleted ones too: a deleted trace is
                # not found here and must not fall through to ClickHouse.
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
        trace_writer.mirror_traces_on_commit(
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
