"""Delete a project's traces: the core behind the public API and the Observe UI.

Postgres-backed traces get the trace-tree soft delete; traces that exist only
in ClickHouse (collector ingest writes no Postgres row) get ``is_deleted``
tombstones through the span writer's insert primitive. Nothing is hard
deleted, so the hard-erase guard is never reached. Every read and write is
scoped to one project; an id from another project is simply not found.

``delete_traces`` takes the caller's identity explicitly (``actor``,
``source`` and, for an API key, ``api_key``) so the one audit entry names the
person who deleted, whichever surface they used.
"""

from __future__ import annotations

import uuid

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from tfc.constants.roles import OrganizationRoles
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2 import collector_tombstones

logger = structlog.get_logger(__name__)

# One delete request may touch at most this many live spans (Postgres and
# ClickHouse-only together); a larger request is refused with 413 before
# anything is deleted. Override with a Django setting of the same name.
MAX_DELETE_SPANS_SETTING = "PUBLIC_TRACE_DELETE_MAX_SPANS"
DEFAULT_MAX_DELETE_SPANS = 50_000

# The server cap of the live span count, which runs while the request's
# Postgres trace rows are locked: the cap the public tag route gives the same
# read (``trace_tags._TAG_READ_TIMEOUT_MS``). A count the server stops is
# DeleteUnavailable (503), or, on the recount after a give-up, every id failed.
LIVE_SPAN_READ_CAP_MS = 5_000

SOURCE_PUBLIC_API = "public_api"
SOURCE_OBSERVE_UI = "observe_ui"


class DeleteTooLarge(Exception):
    """The request would delete more live spans than one request may."""


class DeleteUnavailable(Exception):
    """ClickHouse could not be read or written; nothing is silently skipped."""


def can_delete_traces(user, project) -> bool:
    """Whether ``user`` may delete ``project``'s traces from the Observe UI.

    The person needs a live organization membership that is not Viewer and,
    when the project belongs to a workspace, write access there (an
    organization Owner or Admin, or a Workspace Admin or Member). Viewers
    read traces but never delete them.

    The organization role is read live, exactly as API-key admission reads it
    (``api_key_policy.live_membership`` and ``membership_role``), so this rule
    and the public API's write admission cannot drift apart. The workspace
    level uses ``User.can_write_to_workspace``, the check session writes go
    through; key admission has no workspace-level rule to share.
    """
    try:
        from accounts.api_key_policy import live_membership, membership_role
    except ImportError:
        from accounts.models.organization_membership import OrganizationMembership

        def live_membership(user_id, organization_id):
            uid = getattr(user_id, "pk", user_id)
            if uid is None:
                return None
            return OrganizationMembership.no_workspace_objects.filter(
                user_id=uid,
                organization_id=organization_id,
                is_active=True,
            ).first()

        def membership_role(membership):  # type: ignore[misc]
            if membership is None:
                return None
            return getattr(membership, "role", None) or OrganizationRoles.MEMBER

    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
        return False
    membership = live_membership(user.pk, project.organization_id)
    if membership is None:
        return False
    if membership_role(membership) == OrganizationRoles.MEMBER_VIEW_ONLY:
        return False
    workspace = project.workspace
    return workspace is None or user.can_write_to_workspace(workspace)


def max_delete_spans() -> int:
    return int(getattr(settings, MAX_DELETE_SPANS_SETTING, DEFAULT_MAX_DELETE_SPANS))


def audit_deletion(
    project,
    deleted: list[str],
    *,
    actor,
    source: str,
    api_key=None,
    action: str = getattr(AuditAction, "TRACES_DELETED", "traces.deleted"),
) -> None:
    AuditLog.objects.create(
        organization_id=project.organization_id,
        actor=actor,
        action=action,
        scope=AuditScope.WORKSPACE,
        target_id=project.id,
        metadata={
            "source": source,
            "project_id": str(project.id),
            "workspace_id": (
                str(project.workspace_id) if project.workspace_id else None
            ),
            "api_key_id": str(api_key.pk) if api_key is not None else None,
            "trace_ids": deleted,
            "count": len(deleted),
        },
    )


def _tombstone_ch_traces(
    project, ch_ids, expected: int, cap: int, collect=None
) -> bool:
    """Tombstone the live spans of CH-only traces; True when all were written.

    The tombstone count is compared with the live count read earlier. A
    shortfall (spans that appeared after the count, a replica that lagged) is
    retried like a failed write; the retry reads only spans still live, so the
    counts accumulate. After the last attempt the call gives up.
    """
    written = 0

    def step() -> bool:
        nonlocal written
        written += collector_tombstones.tombstone_spans(
            project.id, ch_ids, limit=cap, collect=collect
        )
        return written >= expected

    for attempt in range(3):
        try:
            if step():
                return True
        except Exception as exc:  # noqa: BLE001 - retry best-effort CH tombstone
            logger.warning(
                "collector_spans_tombstone_retry",
                attempt=attempt + 1,
                error_type=type(exc).__name__,
            )
    return False


def _still_live(project, ch_ids) -> set[str]:
    """The ids among ``ch_ids`` that still have a live span after a give-up.

    A write that fails partway has already tombstoned the chunks before it,
    which the running count never saw, so the count alone cannot say whether
    a trace is gone. The live count can: an id with no live span left is
    deleted. When ClickHouse cannot be read, every id counts as live.
    """
    try:
        return set(
            collector_tombstones.live_span_counts(
                project.id, ch_ids, server_execution_cap_ms=LIVE_SPAN_READ_CAP_MS
            )
        )
    except Exception as exc:  # noqa: BLE001 - treat ClickHouse recount failure as still live
        logger.warning(
            "public_trace_delete_recount_failed",
            project_id=str(project.id),
            error_type=type(exc).__name__,
        )
        return set(ch_ids)


def _retire_ch_only_dependents(
    project, ch_ids: list[str], *, cutoff=None, span_ids=()
) -> None:
    """Retire what points at deleted ClickHouse-only traces.

    ``EvalLogger.trace``, ``Score.trace`` and ``TraceAnnotation.trace`` carry
    no DB constraint, so eval tasks and annotations write rows for collector
    traces that have no Postgres ``Trace`` row. They follow the trace as in
    the Postgres soft delete; analysis copies, the Observe comments on the
    traces and their spans, and the traces' ClickHouse ``traces`` rows are
    retired too.

    A collector trace id is client-chosen and only proven live in this
    project, so every match is scoped to it: eval results by the project's
    eval tasks, scores by organization and tracer project, annotations by a
    label of this project. A row with no project of its own is kept: it could
    belong to another project's trace that reuses the id.

    ``cutoff`` (the deletion time) limits the cascade to rows created at or
    before it, so a retry never retires what a re-sent trace wrote after the
    deletion. ``span_ids`` are the spans of these traces: a score kept on a
    span (its trace left empty) is retired with them.
    """
    from model_hub.models.score import Score
    from tracer.models.eval_task import EvalTask
    from tracer.models.observation_span import EvalLogger
    from tracer.models.trace_annotation import TraceAnnotation
    from tracer.services.analysis_retention import retire_analysis_sources
    from tracer.services.eval_tasks.entries import soft_delete_eval_results

    now = timezone.now()
    until = {"created_at__lte": cutoff} if cutoff is not None else {}
    span_ids = list(span_ids)
    with transaction.atomic():
        task_ids = [
            str(task_id)
            for task_id in EvalTask.no_workspace_objects.filter(
                project_id=project.id
            ).values_list("id", flat=True)
        ]
        soft_delete_eval_results(
            EvalLogger.no_workspace_objects.filter(
                trace_id__in=ch_ids, eval_task_id__in=task_ids, **until
            )
        )
        # updated_at moves too, so the public scores listing by update time
        # sees the delete.
        Score.no_workspace_objects.filter(
            Q(trace_id__in=ch_ids) | Q(observation_span_id__in=span_ids),
            tracer_project_id=project.id,
            organization_id=project.organization_id,
            deleted=False,
            **until,
        ).update(deleted=True, deleted_at=now, updated_at=now)
        TraceAnnotation.no_workspace_objects.filter(
            annotation_label__project_id=project.id,
            trace_id__in=ch_ids,
            annotation_label__organization_id=project.organization_id,
            deleted=False,
            **until,
        ).update(deleted=True, deleted_at=now)
        retire_analysis_sources(project_id=project.id, trace_ids=ch_ids)
        # In the cascade, so a failure here is retried with the rest.
        _retire_comments(project, ch_ids, span_ids=span_ids, cutoff=cutoff)
    # Last, once the Postgres rows are committed: the traces' own rows in
    # ClickHouse ``traces``, which the span tombstones do not touch.
    collector_tombstones.tombstone_trace_rows(project.id, ch_ids, written_before=cutoff)


def _retire_ch_only_dependents_logged(
    project, ch_ids: list[str], *, cutoff=None, span_ids=()
) -> None:
    """The cascade after the deletion is final: a failure is logged, never
    raised, so the response and the audit entry still go out. The cascade is
    idempotent and is retried durably by a queued task, because a repeated
    DELETE no longer finds the ids and would never run it again."""
    try:
        _retire_ch_only_dependents(project, ch_ids, cutoff=cutoff, span_ids=span_ids)
    except Exception as exc:  # noqa: BLE001 - post-delete cascade is best-effort; log and queue durable retry
        logger.error(
            "public_trace_delete_ch_cascade_failed",
            project_id=str(project.id),
            n_traces=len(ch_ids),
            error_type=type(exc).__name__,
        )
        _queue_cascade_retry(project, ch_ids, cutoff=cutoff, span_ids=span_ids)


def _queue_cascade_retry(
    project, ch_ids: list[str], *, cutoff=None, span_ids=()
) -> None:
    from tracer.tasks.trace_delete_cascade import retire_ch_only_dependents_task

    ids = list(ch_ids)
    extra = {}
    if cutoff is not None:
        extra["cutoff"] = cutoff.isoformat()
    if span_ids:
        extra["span_ids"] = sorted(span_ids)

    def queue() -> None:
        try:
            retire_ch_only_dependents_task.delay(str(project.id), ids, **extra)
        except Exception as exc:  # noqa: BLE001 - best-effort cascade retry enqueue on commit
            logger.error(
                "public_trace_delete_ch_cascade_retry_not_queued",
                project_id=str(project.id),
                n_traces=len(ids),
                error_type=type(exc).__name__,
            )

    transaction.on_commit(queue)


def _trace_id_spellings(trace_ids) -> list[str]:
    """Each id as given and, for a UUID, its lowercase and uppercase
    hyphenated and 32-hex spellings: Observe UI comments used to store their
    target id as sent."""
    spellings = []
    for value in trace_ids:
        value = str(value)
        spellings.append(value)
        try:
            parsed = uuid.UUID(value)
        except ValueError:
            continue
        canonical = str(parsed)
        spellings += [canonical, canonical.upper(), parsed.hex, parsed.hex.upper()]
    return list(dict.fromkeys(spellings))


def _retire_comments(project, trace_ids, *, span_ids=(), cutoff=None) -> int:
    """Soft-delete the Observe comments on deleted traces and on their spans.

    A comment is addressed by ``(project, target_type, target_id)``, so every
    match is pinned to the project (and its organization): the same id in
    another project is another trace. A trace id matches in every spelling
    of ``_trace_id_spellings``. ``span_ids`` may be a list or a subquery of
    span ids. ``cutoff`` limits it to comments made at or before the
    deletion, as for the collector cascade. Comments on a session stay: a
    session may still hold live traces (collector-only ones are not known
    here without another ClickHouse read). Only live comments are touched,
    so a retry is harmless.
    """
    from tracer.models.observe_comment import ObserveComment

    if not trace_ids:
        return 0
    now = timezone.now()
    until = {"created_at__lte": cutoff} if cutoff is not None else {}
    return ObserveComment._base_manager.filter(
        Q(target_type="trace", target_id__in=_trace_id_spellings(trace_ids))
        | Q(target_type="span", target_id__in=span_ids),
        project_id=project.id,
        organization_id=project.organization_id,
        deleted=False,
        **until,
    ).update(deleted=True, deleted_at=now, updated_at=now)


def retire_trace_comments(project, trace_ids) -> int:
    """Retire the comments on ``project``'s Postgres traces just deleted by
    ``_soft_delete_trace_tree``, and on every span they had. Call it in the
    same transaction as the tree delete."""
    if not trace_ids:
        return 0
    trace_ids = [str(t) for t in trace_ids]
    return _retire_comments(
        project,
        trace_ids,
        span_ids=ObservationSpan._base_manager.filter(
            project_id=project.id, trace_id__in=trace_ids
        ).values("id"),
    )


_PG_SOFT_DELETE_CHUNK = 1000


def _parse_uuids(values) -> list[uuid.UUID]:
    parsed: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for raw in values or ():
        if isinstance(raw, uuid.UUID):
            parsed_id = raw
        else:
            try:
                parsed_id = uuid.UUID(str(raw))
            except (ValueError, TypeError, AttributeError):
                continue
        if parsed_id not in seen:
            seen.add(parsed_id)
            parsed.append(parsed_id)
    return parsed


def soft_delete_project_traces(
    project_id,
    *,
    trace_ids=(),
    session_ids=(),
    now=None,
    queue_ch_tombstones: bool = False,
) -> list[str]:
    """Soft-delete live Postgres traces of ``project_id`` matching ``trace_ids``
    or ``session_ids``, with their same-project descendants.

    Non-UUID values are ignored so callers carrying only collector-style ids
    skip Postgres without querying. Set ``queue_ch_tombstones=False`` when the
    caller is already tombstoning the ClickHouse spans for these traces.
    """
    from tracer.models.trace_annotation import TraceAnnotation
    from tracer.services.analysis_retention import retire_analysis_sources
    from tracer.services.attachments.retention import tombstone_deleted_traces
    from tracer.services.eval_tasks.entries import soft_delete_eval_results

    project_uuids = _parse_uuids([project_id])
    if not project_uuids:
        return []
    project_uuid = project_uuids[0]
    trace_uuids = _parse_uuids(trace_ids)
    session_uuids = _parse_uuids(session_ids)
    if not trace_uuids and not session_uuids:
        return []

    deleted_at = now or timezone.now()
    deleted_ids: list[str] = []
    trace_chunks: list[list[uuid.UUID]] = [
        trace_uuids[start : start + _PG_SOFT_DELETE_CHUNK]
        for start in range(0, len(trace_uuids), _PG_SOFT_DELETE_CHUNK)
    ] or [[]]

    for index, trace_chunk in enumerate(trace_chunks):
        chunk_session_uuids = session_uuids if index == 0 else []
        match = Q()
        if trace_chunk:
            match |= Q(id__in=trace_chunk)
        if chunk_session_uuids:
            match |= Q(session_id__in=chunk_session_uuids)

        while True:
            with transaction.atomic(using="default"):
                project = (
                    Project._base_manager.using("default")
                    .select_for_update(no_key=True)
                    .filter(pk=project_uuid)
                    .only("id", "organization_id")
                    .first()
                )
                if project is None:
                    return deleted_ids
                traces = list(
                    Trace.no_workspace_objects.using("default")
                    .select_for_update(of=("self",))
                    .filter(match, project_id=project_uuid, deleted=False)
                    .order_by("pk")
                    .only("id", "project_id", "session_id")[:_PG_SOFT_DELETE_CHUNK]
                )
                if not traces:
                    break

                found_ids = [trace.id for trace in traces]
                found_session_ids = list(
                    {trace.session_id for trace in traces if trace.session_id}
                    | set(chunk_session_uuids)
                )

                span_ids = list(
                    ObservationSpan.no_workspace_objects.using("default")
                    .filter(
                        project_id=project_uuid,
                        trace_id__in=found_ids,
                        deleted=False,
                    )
                    .select_for_update(of=("self",))
                    .order_by("pk")
                    .values_list("pk", flat=True)
                )
                if span_ids:
                    ObservationSpan.no_workspace_objects.using("default").filter(
                        pk__in=span_ids,
                        project_id=project_uuid,
                    ).update(deleted=True, deleted_at=deleted_at)

                retire_analysis_sources(
                    project_id=project_uuid,
                    trace_ids=found_ids,
                    session_ids=found_session_ids,
                )

                config_scope = Q(custom_eval_config__isnull=True) | Q(
                    custom_eval_config__project_id=project_uuid,
                )
                pg_span = ObservationSpan._base_manager.using("default").filter(
                    pk=OuterRef("observation_span_id")
                )
                owned_span = pg_span.filter(
                    project_id=project_uuid, trace_id=OuterRef("trace_id")
                )
                soft_delete_eval_results(
                    EvalLogger.no_workspace_objects.using("default")
                    .filter(
                        config_scope,
                        ~Exists(pg_span) | Exists(owned_span),
                        trace_id__in=found_ids,
                        trace__project_id=project_uuid,
                    )
                    .order_by("pk")
                )

                try:
                    with transaction.atomic(using="default"):
                        TraceAnnotation.no_workspace_objects.using("default").filter(
                            Q(annotation_label__project_id=project_uuid)
                            | Q(
                                annotation_label__project__isnull=True,
                                annotation_label__organization_id=project.organization_id,
                            ),
                            trace_id__in=found_ids,
                            deleted=False,
                        ).update(deleted=True, deleted_at=deleted_at)
                except Exception:
                    logger.warning(
                        "trace_annotation_soft_delete_failed",
                        project_id=str(project_uuid),
                        n_traces=len(found_ids),
                    )

                Trace.no_workspace_objects.using("default").filter(
                    id__in=found_ids,
                    project_id=project_uuid,
                    deleted=False,
                ).update(deleted=True, deleted_at=deleted_at)

                retire_trace_comments(project, found_ids)
                tombstone_deleted_traces(traces)

                if queue_ch_tombstones:
                    from tracer.services.clickhouse.v2 import span_writer

                    span_writer.retire_trace_spans_on_commit(project_uuid, found_ids)

                deleted_ids.extend(str(trace_id) for trace_id in found_ids)

            if len(found_ids) < _PG_SOFT_DELETE_CHUNK:
                break

    return deleted_ids


def delete_traces(
    project, trace_ids: list[str], *, actor, source: str, api_key=None
) -> tuple[list[str], list[str]]:
    """Soft-delete the project's live traces among ``trace_ids``.

    Traces with a Postgres row use the Observe UI's trace-tree soft delete
    (spans, eval results and annotations follow the trace; ClickHouse gets
    tombstones on commit, retried). Traces that exist only in ClickHouse
    (collector ingest writes no Postgres row) get ``is_deleted`` tombstones
    for their live spans, scoped to the project, read and written in pages.
    Their eval results, scores and annotations reference the trace id
    without a DB constraint, so they exist for CH-only traces too; they are
    soft-deleted, and analysis copies retired, once the tombstones are
    written. One audit entry carries the deleted ids only, with ``actor``
    (the person) and ``source`` (``public_api`` or ``observe_ui``); an API
    key caller also names its key. Ids that could not be deleted get their
    own entry (``TRACES_DELETE_FAILED``).

    Raises ``DeleteTooLarge`` before anything is deleted when the live spans
    exceed the per-request cap, and ``DeleteUnavailable`` when ClickHouse
    cannot be read to find CH-only traces. When the ClickHouse tombstones of
    CH-only traces cannot be written (or fall short of the live count) after
    the bounded retries, the live count is read again: an id with no live
    span left is deleted (and audited); the rest come back in ``failed``. The
    Postgres deletions stay committed and listed in ``deleted``, so a client
    never loses track of what was deleted. A request refused with
    ``DeleteUnavailable`` records its requested ids as failed, too.
    Returns ``(deleted, failed)``.
    """
    if not trace_ids:
        return [], []
    try:
        return _delete_traces(
            project, trace_ids, actor=actor, source=source, api_key=api_key
        )
    except DeleteUnavailable:
        # Refused before anything was attempted (the transaction rolled back):
        # record the requested ids, outside it, so the request leaves a trail.
        # The ids are the caller's (validated, not necessarily existing).
        try:
            audit_deletion(
                project,
                list(trace_ids),
                actor=actor,
                source=source,
                api_key=api_key,
                action=AuditAction.TRACES_DELETE_FAILED,
            )
        except Exception as exc:  # noqa: BLE001 - best-effort failure audit; preserve DeleteUnavailable 503
            # The caller still gets the 503, never a 500.
            logger.error(
                "trace_delete_failed_audit_not_written",
                project_id=str(project.id),
                error_type=type(exc).__name__,
            )
        raise


def _delete_traces(
    project, trace_ids: list[str], *, actor, source: str, api_key=None
) -> tuple[list[str], list[str]]:
    from tracer.views.trace import _soft_delete_trace_tree

    cap = max_delete_spans()
    ch_counts: dict[str, int] = {}
    with transaction.atomic():
        traces = list(
            Trace.no_workspace_objects.select_for_update(of=("self",))
            .filter(project=project, id__in=trace_ids, deleted=False)
            .order_by("pk")
            .only("id", "project_id", "session_id")
        )
        found = {str(trace.id) for trace in traces}
        total = ObservationSpan.no_workspace_objects.filter(
            trace_id__in=[trace.id for trace in traces], deleted=False
        ).count()
        missing = [t for t in trace_ids if t not in found]
        if missing and collector_tombstones.clickhouse_reads_enabled():
            try:
                ch_counts = collector_tombstones.live_span_counts(
                    project.id, missing, server_execution_cap_ms=LIVE_SPAN_READ_CAP_MS
                )
            except Exception as exc:
                logger.warning(
                    "public_trace_delete_ch_lookup_failed",
                    project_id=str(project.id),
                    error_type=type(exc).__name__,
                )
                raise DeleteUnavailable from exc
            total += sum(ch_counts.values())
        if total > cap:
            raise DeleteTooLarge
        deleted = [str(t) for t in _soft_delete_trace_tree(traces)]
        retire_trace_comments(project, deleted)
    ch_ids = [t for t in missing if t in ch_counts]
    failed: list[str] = []
    gone: list[str] = []
    cutoff = timezone.now()
    spans_of: dict[str, set[str]] = {}
    if ch_ids:
        expected = sum(ch_counts[t] for t in ch_ids)
        if _tombstone_ch_traces(project, ch_ids, expected, cap, spans_of):
            gone = ch_ids
        else:
            live = _still_live(project, ch_ids)
            gone = [t for t in ch_ids if t not in live]
            failed = [t for t in ch_ids if t in live]
        deleted.extend(gone)
    if deleted:
        audit_deletion(project, deleted, actor=actor, source=source, api_key=api_key)
    if failed:
        # The traces stay live; a durable, content-free record of the attempt.
        audit_deletion(
            project,
            failed,
            actor=actor,
            source=source,
            api_key=api_key,
            action=AuditAction.TRACES_DELETE_FAILED,
        )
    if gone:
        _retire_ch_only_dependents_logged(
            project,
            gone,
            cutoff=cutoff,
            span_ids=sorted({s for t in gone for s in spans_of.get(t, ())}),
        )
    logger.info(
        "public_trace_delete",
        project_id=str(project.id),
        source=source,
        requested=len(trace_ids),
        deleted=len(deleted),
        failed=len(failed),
    )
    return deleted, failed
