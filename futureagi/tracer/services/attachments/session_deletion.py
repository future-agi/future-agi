"""Attachment fences for the existing PG and collector-session delete paths.

The durable PG deletion marker wins over a stale/live ClickHouse span. Reads
check it synchronously; cleanup retries bounded batches until bytes are erased.
No PG Trace is synthesized for collector data.
"""

from uuid import UUID

from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from tracer.models.attachment import AttachmentOccurrence, AttachmentScope
from tracer.models.trace_session import TraceSession, TraceSessionOverlay
from tracer.services.postgres_read_policy import application_postgres_reads

BATCH = 100
# Deleted-session ids one read may exclude. The driver inlines a bound list
# into the statement, and ClickHouse parses at most max_query_size (256 KiB)
# of one; span_reader binds 2,500 ids at a time for the same reason.
EXCLUDED_SESSIONS_LIMIT = 2500


def deleted_sessions(project_id, session_ids=None):
    filters = {"project_id": project_id, "deleted": True}
    overlays = TraceSessionOverlay._base_manager.using("default").filter(**filters)
    sessions = TraceSession._base_manager.using("default").filter(**filters)
    if session_ids is not None:
        overlays = overlays.filter(trace_session_id__in=session_ids)
        sessions = sessions.filter(id__in=session_ids)
    return overlays, sessions


def deleted_session_ids(project_id, session_ids, reader):
    """Honor the same bounded remap groups as the product session reader."""
    ids = {str(UUID(str(value))) for value in session_ids if value}
    if not ids:
        return set()
    groups = reader.remap_groups("trace_session_id_remap", ids)
    overlays, sessions = deleted_sessions(project_id, ids | set(groups))
    deleted = {
        str(value) for value in overlays.values_list("trace_session_id", flat=True)
    } | {str(value) for value in sessions.values_list("id", flat=True)}
    survivors = {groups.get(value, value) for value in deleted}
    return {value for value in ids if groups.get(value, value) in survivors}


def recent_deleted_overlay_session_ids(project_id, limit=EXCLUDED_SESSIONS_LIMIT):
    """The project's CH-only deleted session ids, newest deletion first.

    For a read that cannot see the deletion any other way: the insert-only
    session rollup never subtracts tombstoned spans. One indexed read of the
    (small) overlay table, at most ``limit`` ids. The ids are the markers'
    own (the survivor id a CH-only delete writes); no remap group is widened
    and PG ``TraceSession`` markers are not read.
    """
    markers = TraceSessionOverlay._base_manager.using("default").filter(
        project_id=project_id, deleted=True
    )
    newest = markers.order_by(
        F("deleted_at").desc(nulls_last=True), "trace_session_id"
    ).values_list("trace_session_id", flat=True)
    return [str(UUID(str(value))) for value in newest[: max(0, int(limit))]]


def recent_deleted_pg_session_ids(project_id, limit=EXCLUDED_SESSIONS_LIMIT):
    """The project's deleted Postgres session ids, newest deletion first.

    The other half of ``recent_deleted_overlay_session_ids``, for the same
    read: a session with a Postgres row is marked there, not in the overlay.
    At most ``limit`` ids; no remap group is widened.
    """
    markers = TraceSession._base_manager.using("default").filter(
        project_id=project_id, deleted=True
    )
    newest = markers.order_by(F("deleted_at").desc(nulls_last=True), "id")
    ids = newest.values_list("id", flat=True)[: max(0, int(limit))]
    return [str(value) for value in ids]


def deleted_survivor_ids(project_ids, session_ids, *, deadline=None) -> set[str]:
    """The ids among ``session_ids`` whose session was deleted.

    For a picker over the curated ``trace_sessions`` rows, which cannot tell:
    a Postgres session delete never marks its row there, and a collector
    session that gets one more span is written live again. ``session_ids`` are
    survivor ids, as the pickers return them. Both deletion markers are kept
    under that id, so no remap group is read. ``deadline`` is checked before
    each read.
    """
    ids = {str(UUID(str(value))) for value in session_ids if value}
    if not ids:
        return set()
    projects = list(project_ids)
    with application_postgres_reads(
        connection=connection,
        atomic=transaction.atomic,
        check_request=deadline.remaining_ms if deadline is not None else None,
        read_only=True,
    ):
        overlays = list(
            TraceSessionOverlay._base_manager.using("default")
            .filter(trace_session_id__in=ids, project_id__in=projects, deleted=True)
            .values_list("trace_session_id", flat=True)
        )
        sessions = list(
            TraceSession._base_manager.using("default")
            .filter(id__in=ids, project_id__in=projects, deleted=True)
            .values_list("id", flat=True)
        )
    return {str(value) for value in (*overlays, *sessions)}


def session_deleted(project_id, session_id):
    if not session_id:
        return False
    try:
        key = UUID(str(session_id))
    except (ValueError, TypeError):
        return True  # Unknown source identity cannot authorize media.
    overlays, sessions = deleted_sessions(project_id, [key])
    if overlays.exists() or sessions.exists():
        return True
    overlays, sessions = deleted_sessions(project_id)
    if not overlays.exists() and not sessions.exists():
        return False
    from tracer.services.clickhouse.v2 import get_reader

    # A marker may use a pre-cutover/survivor id while the span holds a new id.
    # A remap read failure propagates to LiveAuthority's fail-closed boundary.
    return bool(deleted_session_ids(project_id, [key], get_reader()))


def sweep_deleted_sessions(*, project_id, occurrence_ids=None):
    """One fair, bounded pass, also called immediately after a session delete.

    The session marker survives a CH outage, and LiveAuthority denies reads
    independently of this cleanup. Only exact project/trace/span membership
    read from CH can select an occurrence for erasure. A failed CH read leaves
    the batch unmodified for the next scheduled sweep.
    """
    from tracer.services.attachments.retention import _tombstone_rows
    from tracer.services.clickhouse.v2 import get_reader

    overlays, sessions = deleted_sessions(project_id)
    if not overlays.exists() and not sessions.exists():
        return 0
    scope = AttachmentScope.objects.filter(project_id=project_id).first()
    if scope is None:
        return 0
    candidates = AttachmentOccurrence.objects.filter(
        scope=scope, deleted_at__isnull=True
    )
    if occurrence_ids is not None:
        # The orphan scanner shares this cursor: its selected rows must also
        # check session markers, or its cursor advances can starve this sweep.
        candidates = candidates.filter(pk__in=occurrence_ids)
    rows = list(
        candidates.order_by(F("source_checked_at").asc(nulls_first=True), "id")[:BATCH]
    )
    if not rows:
        return 0
    reader = get_reader()
    spans = reader.list_by_ids(
        [row.span_id for row in rows],
        include_heavy=False,
        project_id=str(project_id),
        columns=["id", "project_id", "trace_id", "trace_session_id"],
    )
    parents = {
        (str(span["trace_id"]), str(span["id"])): span.get("trace_session_id")
        for span in spans
        if str(span.get("project_id")) == str(project_id)
    }
    session_ids = {value for value in parents.values() if value}
    deleted = deleted_session_ids(project_id, session_ids, reader)
    selected = [
        row.pk
        for row in rows
        if str(parents.get((str(row.trace_id), row.span_id))) in deleted
    ]
    with transaction.atomic():
        scope = AttachmentScope.objects.select_for_update().get(pk=scope.pk)
        # Tombstones take asset-before-occurrence locks; stamp the scan cursor
        # only afterward, never acquire an asset lock below a cursor row lock.
        changed = _tombstone_rows(
            scope,
            list(
                AttachmentOccurrence.objects.filter(
                    scope=scope, pk__in=selected, deleted_at__isnull=True
                )
            ),
            reason="requested",
        )
        checked_ids, checked_at = [row.pk for row in rows], timezone.now()
        transaction.on_commit(
            lambda: AttachmentOccurrence.objects.filter(
                scope_id=scope.pk, pk__in=checked_ids, deleted_at__isnull=True
            ).update(source_checked_at=checked_at)
        )
        return changed
