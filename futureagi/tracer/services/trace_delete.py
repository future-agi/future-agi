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
from datetime import datetime
from typing import TYPE_CHECKING

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from tfc.constants.roles import OrganizationRoles
from tfc.routers import primary_required
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2 import collector_tombstones
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)

if TYPE_CHECKING:
    from model_hub.models.score import Score

logger = structlog.get_logger(__name__)

# One delete request may touch at most this many live spans (Postgres and
# ClickHouse-only together); a larger request is refused with 413 before
# anything is deleted. Override with a Django setting of the same name.
MAX_DELETE_SPANS_SETTING = "PUBLIC_TRACE_DELETE_MAX_SPANS"
DEFAULT_MAX_DELETE_SPANS = 50_000

# The server cap of the live span count, which the request waits for: the cap
# the public tag route gives the same read
# (``trace_tags._TAG_READ_TIMEOUT_MS``). A count the server stops is
# DeleteUnavailable (503), or, on the recount after a give-up, every id failed.
LIVE_SPAN_READ_CAP_MS = 5_000

# Traces of a session asked of ClickHouse at a time while its eval results are
# removed: as many as a public thread delete takes at a time.
_RESULTS_TRACES = 1000
# Those results that go in one transaction, which holds the project. As many
# scores go in one, too.
_RESULTS_BATCH = 2000
# Span ids of those traces read at a time, for the scores that name only a span,
# and the time one such read may take: as long as the tombstones' own reads.
_SCORED_SPANS = 2000
_SCORED_SPANS_TIMEOUT_MS = 10_000

SOURCE_PUBLIC_API = "public_api"
SOURCE_OBSERVE_UI = "observe_ui"


class DeleteTooLarge(Exception):
    """The request would delete more live spans than one request may."""


class DeleteUnavailable(Exception):
    """ClickHouse could not be read or written; nothing is silently skipped."""


def can_delete_traces(user, project) -> bool:
    """Whether ``user`` may delete ``project``'s traces from the Observe UI.

    The person needs a live organization membership. For a project in a
    workspace, the workspace write check decides: an organization Owner or
    Admin, or a Workspace Admin or Member whatever the organization level, may
    delete; a Workspace Viewer or a non-member may not. For a project with no
    workspace, an organization Viewer is refused.

    The organization membership and role are read live, exactly as API-key
    admission reads them (``api_key_policy.live_membership`` and
    ``membership_role``). The workspace level uses
    ``User.can_write_to_workspace``, the check session writes go through.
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
    workspace = project.workspace
    allowed: bool
    if workspace is not None:
        allowed = bool(user.can_write_to_workspace(workspace))
    else:
        allowed = membership_role(membership) != OrganizationRoles.MEMBER_VIEW_ONLY
    return allowed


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


def _hold_project(project_id) -> None:
    """Take the project for the caller's transaction, before anything it
    removes, as every removal does."""
    from tracer.models.project import Project

    list(
        Project._base_manager.using("default")
        .select_for_update(no_key=True)
        .filter(pk=project_id)
        .values_list("pk", flat=True)
    )


def _results_of(project_id, of: Q, *, cutoff: datetime | None) -> QuerySet[EvalLogger]:
    """The live eval results ``of`` deleted traces or sessions that go with
    them, by id: the order in which a delete locks results.

    An id is client-chosen, so only what the project's own eval tasks stored
    is matched. ``cutoff`` is as in ``_retire_ch_only_dependents``.
    """
    from tracer.models.eval_task import EvalTask
    from tracer.services.analysis_retention import _uuids

    # Of the project's tasks, those with one of these results, deleted ones
    # too: an Ask run ended by an earlier delete, or earlier in this one, still
    # has its results on what is deleted only now.
    results = EvalLogger.no_workspace_objects.filter(of)
    stored_by = results.order_by().values_list("eval_task_id", flat=True)
    tasks = EvalTask._base_manager.filter(
        project_id=project_id, id__in=_uuids(stored_by.distinct())
    )
    task_ids = [str(pk) for pk in tasks.values_list("id", flat=True)]
    results = results.filter(eval_task_id__in=task_ids)
    if cutoff is not None:
        # However new, what a run that has ended stored is of the old spans.
        # Only a task that goes on, or one made since, can have read the
        # trace sent again.
        ended = tasks.filter(deleted=True, created_at__lte=cutoff)
        ended_ids = [str(pk) for pk in ended.values_list("id", flat=True)]
        results = results.filter(
            Q(created_at__lte=cutoff) | Q(eval_task_id__in=ended_ids)
        )
    return results.order_by("pk")


def _sweep_results(project_id, of: Q, *, cutoff: datetime | None) -> None:
    """Soft-delete the eval results ``of`` deleted traces or sessions
    (``_results_of``). The caller holds the project and has ended the Ask runs
    that read them."""
    from tracer.services.eval_tasks.entries import soft_delete_eval_results

    soft_delete_eval_results(_results_of(project_id, of, cutoff=cutoff))


def _sweep_results_alone(project_id, of: Q, *, cutoff: datetime) -> None:
    """``_sweep_results`` once the delete has committed, in transactions of its
    own. A trace, or a session, can have any number of results, so each
    transaction takes at most ``_RESULTS_BATCH`` of them and holds the project
    for those alone. One that fails undoes only itself: a repeat finds what is
    left."""
    from tracer.services.eval_tasks.entries import soft_delete_eval_results

    results = _results_of(project_id, of, cutoff=cutoff)
    # Unordered: for the first few by id, Postgres may read the whole table in
    # id order until it has met enough of them.
    left = results.order_by().values_list("pk", flat=True)
    while True:
        batch = list(left[:_RESULTS_BATCH])
        if batch:
            with transaction.atomic():
                _hold_project(project_id)
                soft_delete_eval_results(
                    EvalLogger.no_workspace_objects.filter(pk__in=batch).order_by("pk")
                )
        if len(batch) < _RESULTS_BATCH:
            return


def session_scores(project_id, organization_id, session_ids) -> QuerySet[Score]:
    """The live scores on these sessions as a whole, under every id they are
    stored by. A session belongs to one project, so one written before scores
    named their project is among them."""
    from model_hub.models.score import Score

    return Score.no_workspace_objects.filter(
        Q(tracer_project_id=project_id) | Q(tracer_project_id__isnull=True),
        trace_session_id__in=session_ids,
        organization_id=organization_id,
    )


def _retire_scores_alone(
    project_id, scores: QuerySet[Score], *, cutoff: datetime
) -> None:
    """Soft-delete these ``scores`` given by ``cutoff``, once the delete has
    committed, a batch at a time as ``_sweep_results_alone`` does. The writer
    gate of the scores is taken before the project, as in every delete."""
    from model_hub.models.score import Score

    # Unordered, as there.
    left = scores.filter(created_at__lte=cutoff).order_by()
    while True:
        batch = list(left.values_list("pk", flat=True)[:_RESULTS_BATCH])
        if batch:
            with cooperative_pg_response_writer(), transaction.atomic():
                _hold_project(project_id)
                now = timezone.now()
                # updated_at moves too, as in retire_trace_scores.
                Score.no_workspace_objects.filter(pk__in=batch).update(
                    deleted=True, deleted_at=now, updated_at=now
                )
        if len(batch) < _RESULTS_BATCH:
            return


def _span_ids_of_traces(project_id, trace_ids, *, after: str) -> list[str]:
    """Up to ``_SCORED_SPANS`` ids, in order from ``after``, of the spans the
    project ever stored of these traces, deleted ones too. Raises when
    ClickHouse can't say."""
    rows = (
        V2AnalyticsQueryService()
        .execute_ch_query(
            """
        SELECT DISTINCT id
        FROM spans
        PREWHERE project_id = %(project_id)s
        WHERE trace_id IN %(trace_ids)s
          AND id > %(after)s
        ORDER BY id
        LIMIT %(limit)s
        """,
            {
                "project_id": str(project_id),
                "trace_ids": tuple(trace_ids),
                "after": after,
                "limit": _SCORED_SPANS,
            },
            timeout_ms=_SCORED_SPANS_TIMEOUT_MS,
            settings={"max_threads": 1},
            server_execution_cap_ms=_SCORED_SPANS_TIMEOUT_MS,
        )
        .data
    )
    return [str(row["id"]) for row in rows]


def _live_span_ids(project_id, span_ids) -> set[str]:
    """Those of ``span_ids`` that a live span of the project has, in any
    trace. Raises when ClickHouse can't say."""
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        rows = reader.list_by_ids(
            sorted(span_ids),
            include_heavy=False,
            project_id=str(project_id),
            columns=["id"],
        )
    return {str(row["id"]) for row in rows}


def _retire_scores_of_traces(
    project_id, organization_id, trace_ids: list[str], *, cutoff: datetime
) -> None:
    """Soft-delete the scores on these deleted ClickHouse-only traces and on
    their spans. As in ``_retire_ch_only_dependents``, a trace id is
    client-chosen, so a score that names no project is kept.

    A span's score names its trace too, and goes with that trace only: another
    trace of the project can hold a span of the same id. One that names no
    trace is found by the ids of the traces' spans, which ClickHouse is asked
    for only when the project has such a score. It is kept while a live span
    has its id, since it may be of that one."""
    from model_hub.models.score import Score
    from tracer.services.analysis_retention import _uuids

    scores = Score.no_workspace_objects.filter(
        tracer_project_id=project_id, organization_id=organization_id
    )
    _retire_scores_alone(
        project_id, scores.filter(trace_id__in=_uuids(trace_ids)), cutoff=cutoff
    )
    of_spans = scores.filter(
        trace_id__isnull=True,
        observation_span_id__isnull=False,
        created_at__lte=cutoff,
    )
    if not of_spans.exists():
        return
    span_ids: list[str] = []
    while True:
        span_ids = _span_ids_of_traces(
            project_id, trace_ids, after=span_ids[-1] if span_ids else ""
        )
        scored = set(
            of_spans.filter(observation_span_id__in=span_ids).values_list(
                "observation_span_id", flat=True
            )
        )
        if scored:
            gone = scored - _live_span_ids(project_id, scored)
            _retire_scores_alone(
                project_id,
                of_spans.filter(observation_span_id__in=gone),
                cutoff=cutoff,
            )
        if len(span_ids) < _SCORED_SPANS:
            return


@primary_required
def retire_results_of_sessions(project_id, session_ids, *, cutoff: datetime) -> None:
    """Soft-delete the eval results and the scores of sessions the app deleted
    that have no Postgres row, and of their traces, once no span of theirs is
    live (``span_writer.tombstone_session_spans``), as the Postgres session
    delete does in its own transaction. The delete itself has removed the
    scores on the sessions under the ids it knew.

    The delete has fenced the project and ended the Ask runs that read them,
    so nothing is fenced again and the work begun since goes on. ``cutoff`` is
    when the spans were gone: what was stored of a session since is of one
    sent again. The traces are read back from their tombstones, however many
    were written before this runs. Every failure raises, and a repeat finds
    what is left.
    """
    from tracer.models.project import Project
    from tracer.services.analysis_retention import _uuids, equivalent_session_ids

    organization_id = (
        Project._base_manager.using("default")
        .filter(pk=project_id)
        .values_list("organization_id", flat=True)
        .first()
    )
    ids = _uuids(equivalent_session_ids(session_ids))
    _sweep_results_alone(project_id, Q(trace_session_id__in=ids), cutoff=cutoff)
    _retire_scores_alone(
        project_id, session_scores(project_id, organization_id, ids), cutoff=cutoff
    )
    page: list[str] = []
    while True:
        # Before the read: a trace sent again since can be scored again, and
        # keeps that result and that score.
        cutoff = timezone.now()
        page = collector_tombstones.deleted_traces_of_sessions(
            project_id, ids, after=page[-1] if page else "", limit=_RESULTS_TRACES
        )
        if page:
            of_traces = Q(trace_id__in=_uuids(page))
            _sweep_results_alone(project_id, of_traces, cutoff=cutoff)
            _retire_scores_of_traces(project_id, organization_id, page, cutoff=cutoff)
        if len(page) < _RESULTS_TRACES:
            return


def _any_trace_left(project, session_id) -> bool:
    """Whether a trace is left in the session. One that Postgres has marked
    deleted is not, though the tombstones of its spans may only be queued."""
    from tracer.services.analysis_retention import deleted_source_ids
    from tracer.services.public_query.session_traces import live_session_trace_ids

    limit = _RESULTS_TRACES
    while True:
        found = live_session_trace_ids(project, session_id, limit)
        deleted, _ = deleted_source_ids(project.id, found)
        if not deleted.issuperset(found):
            return True
        if len(found) < limit:
            return False
        # As many as were asked for, all of them deleted: look past them.
        limit *= 10


@primary_required
def retire_results_of_thread(project, session_id, *, cutoff: datetime) -> None:
    """Soft-delete what was scored by ``cutoff`` of a session as a whole, once
    the public API has deleted every trace of it (each trace's own results
    went with the trace).

    A thread is one stored session id. When the session was merged with others,
    its results can be stored under another id of the group: those go too, but
    only when no trace is left under any other id. The thread's own is not
    asked about: its traces are deleted, and one sent again by the time of a
    repeat is newer than ``cutoff``. ClickHouse is asked for the group, after
    what needs no answer has gone: with none this raises, and a repeat
    finishes it.
    """
    from tracer.services.analysis_retention import _uuids, equivalent_session_ids

    own = _uuids([session_id])
    _sweep_results_alone(project.id, Q(trace_session_id__in=own), cutoff=cutoff)
    others = [of for of in _uuids(equivalent_session_ids(own)) if of not in own]
    if not others or any(_any_trace_left(project, of) for of in others):
        return
    _sweep_results_alone(project.id, Q(trace_session_id__in=others), cutoff=cutoff)


def retire_thread_results(project, session_id) -> None:
    """``retire_results_of_thread`` for the request that deleted the thread. The
    delete has committed, so a failure is logged and left to a queued retry,
    never raised."""
    from tracer.tasks.trace_delete_cascade import retire_thread_results_task

    cutoff = timezone.now()
    try:
        retire_results_of_thread(project, session_id, cutoff=cutoff)
    except Exception as exc:  # noqa: BLE001 - the delete has committed; log and queue the rest
        logger.error(
            "public_session_delete_results_failed",
            project_id=str(project.id),
            error_type=type(exc).__name__,
        )
        try:
            retire_thread_results_task.delay(
                str(project.id), str(session_id), cutoff.isoformat()
            )
        except Exception as error:  # noqa: BLE001 - never a 500 after the delete
            logger.error(
                "public_session_delete_results_retry_not_queued",
                project_id=str(project.id),
                error_type=type(error).__name__,
            )


@primary_required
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

    ``cutoff`` (the deletion time, once the spans are gone) limits the cascade
    to rows created at or before it, so a retry never retires what a re-sent
    trace wrote after the deletion; the results of an Ask run made by then go
    whenever they were stored, once it has ended, here or before. ``span_ids``
    are the spans of these traces: a score kept on a span (its trace left
    empty) is retired with them.

    The traces' own ClickHouse rows, and what was read from the traces'
    sessions, as in the Postgres soft delete, go in a step of their own
    (``finish_ch_only_cascade``) once everything Postgres finds by trace id
    has been retired: it needs ClickHouse, which may not answer. It is then
    queued alone, since everything above has committed, and running that again
    would end the work begun in the project since. When it can't be queued
    either, that raises, and the caller has the whole cascade run again rather
    than lose it.
    """
    from tracer.models.trace_annotation import TraceAnnotation
    from tracer.services.analysis_retention import retire_analysis_sources
    from tracer.tasks.trace_delete_cascade import retire_ch_only_session_copies_task

    now = timezone.now()
    until = {"created_at__lte": cutoff} if cutoff is not None else {}
    span_ids = list(span_ids)
    # The scores go in this transaction, and their writer gate is taken before
    # any row: the project first and the gate after it could deadlock with a
    # Postgres trace delete.
    with cooperative_pg_response_writer(), transaction.atomic():
        _hold_project(project.id)
        # The Ask runs end before their results are swept, as in the Postgres
        # delete: a result being stored is waited for and swept with the rest,
        # and none is stored after it.
        retire_analysis_sources(project_id=project.id, trace_ids=ch_ids, cutoff=cutoff)
        _sweep_results(project.id, Q(trace_id__in=ch_ids), cutoff=cutoff)
        retire_trace_scores(
            project.id,
            project.organization_id,
            ch_ids,
            span_ids=span_ids,
            cutoff=cutoff,
        )
        TraceAnnotation.no_workspace_objects.filter(
            annotation_label__project_id=project.id,
            trace_id__in=ch_ids,
            annotation_label__organization_id=project.organization_id,
            deleted=False,
            **until,
        ).update(deleted=True, deleted_at=now)
        # In the cascade, so a failure here is retried with the rest.
        _retire_comments(project, ch_ids, span_ids=span_ids, cutoff=cutoff)
    fenced_at = timezone.now()
    cutoff = cutoff or fenced_at
    try:
        finish_ch_only_cascade(project.id, ch_ids, cutoff=cutoff, fenced_at=fenced_at)
    except Exception as exc:  # noqa: BLE001 - what Postgres finds by trace is gone; log and queue the rest
        logger.error(
            "trace_delete_session_copies_failed",
            project_id=str(project.id),
            n_traces=len(ch_ids),
            error_type=type(exc).__name__,
        )
        retire_ch_only_session_copies_task.delay(
            str(project.id), list(ch_ids), cutoff.isoformat(), fenced_at.isoformat()
        )


def finish_ch_only_cascade(
    project_id, ch_ids: list[str], *, cutoff: datetime, fenced_at: datetime
) -> None:
    """What ``_retire_ch_only_dependents`` needs ClickHouse for, once the
    Postgres rows are committed: the traces' own rows in ClickHouse
    ``traces``, which the span tombstones do not touch, and what was read
    from their sessions (``retire_sessions_of_ch_traces``).

    Neither waits for the other: when the first fails the second still runs.
    Any failure raises, and a repeat does what is left; it leaves alone a
    trace row written since ``cutoff``."""
    try:
        collector_tombstones.tombstone_trace_rows(
            project_id, ch_ids, written_before=cutoff
        )
    finally:
        retire_sessions_of_ch_traces(
            project_id, ch_ids, cutoff=cutoff, fenced_at=fenced_at
        )


def retire_sessions_of_ch_traces(
    project_id, ch_ids: list[str], *, cutoff: datetime, fenced_at: datetime
) -> None:
    """Retire what was read from the sessions these deleted ClickHouse-only
    traces were in (``retire_session_copies``, for ``cutoff`` and
    ``fenced_at`` too), once ``_retire_ch_only_dependents`` has retired what
    is found by trace id.

    Which sessions those are, and the ids they were merged with, is asked of
    ClickHouse: with no answer it raises and nothing is retired."""
    from tracer.services.analysis_retention import (
        equivalent_session_ids,
        retire_session_copies,
    )

    # Both reads before the transaction: the project is never locked for them.
    session_ids = collector_tombstones.session_ids_of_traces(project_id, ch_ids)
    if session_ids:
        retire_session_copies(
            project_id=project_id,
            session_ids=equivalent_session_ids(session_ids),
            cutoff=cutoff,
            fenced_at=fenced_at,
        )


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


def retire_merged_copies_later(project_id, session_ids, *, whole: bool = False) -> None:
    """Queue, once the caller's delete commits, the removal of what was read
    from these sessions under the ids they were merged with, which ClickHouse
    could not name (``analysis_retention.merged_ids``). The delete itself has
    removed what is stored under the ids it knows. ``whole`` says the sessions
    were deleted whole, as for ``retire_session_copies``."""
    from tracer.tasks.trace_delete_cascade import retire_merged_session_copies_task

    ids = [str(session_id) for session_id in session_ids]
    if not ids:
        return

    def queue() -> None:
        try:
            # The time of the commit: no read since sees the deleted source.
            retire_merged_session_copies_task.delay(
                str(project_id), ids, timezone.now().isoformat(), whole
            )
        except Exception as exc:  # noqa: BLE001 - the delete has committed; log what is left
            logger.error(
                "merged_session_copies_retry_not_queued",
                project_id=str(project_id),
                n_sessions=len(ids),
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


def retire_trace_scores(
    project_id,
    organization_id,
    trace_ids,
    *,
    span_ids=(),
    match_unstamped: bool = False,
    cutoff=None,
) -> int:
    """Soft-delete ``Score`` rows owned by deleted traces or their spans.

    Another trace of the project can hold a span of the same id, so a score
    that names a trace goes with that trace only; ``span_ids`` finds those that
    name none.

    ``span_ids`` may be a list or a lazy Django ``QuerySet``; its truthiness is
    never evaluated so a ``QuerySet`` stays an inline SQL subquery. When
    ``match_unstamped`` is True (Postgres-backed traces proven owned by
    ``project_id``), scores whose ``tracer_project_id`` is ``NULL`` within the
    same organization are retired alongside project-stamped rows.
    """
    from model_hub.models.score import Score

    now = timezone.now()
    until = {"created_at__lte": cutoff} if cutoff is not None else {}
    owner = Q(trace_id__in=trace_ids) | Q(
        trace_id__isnull=True, observation_span_id__in=span_ids
    )
    project = Q(tracer_project_id=project_id)
    if match_unstamped:
        project |= Q(tracer_project_id__isnull=True)
    # updated_at moves too, so the public scores listing by update time
    # sees the delete.
    return Score.no_workspace_objects.filter(
        project & owner,
        organization_id=organization_id,
        deleted=False,
        **until,
    ).update(deleted=True, deleted_at=now, updated_at=now)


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
        # Refused before anything was changed: record the requested ids, so the
        # request leaves a trail. The ids are the caller's (validated, not
        # necessarily existing).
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


def _ch_only_counts(project, trace_ids: list[str]) -> dict[str, int]:
    """The live ClickHouse spans of these traces, which have no Postgres row:
    a trace with none is absent. Raises ``DeleteUnavailable`` when ClickHouse
    can't say."""
    if not trace_ids or not collector_tombstones.clickhouse_reads_enabled():
        return {}
    try:
        return collector_tombstones.live_span_counts(
            project.id, trace_ids, server_execution_cap_ms=LIVE_SPAN_READ_CAP_MS
        )
    except Exception as exc:
        logger.warning(
            "public_trace_delete_ch_lookup_failed",
            project_id=str(project.id),
            error_type=type(exc).__name__,
        )
        raise DeleteUnavailable from exc


def _over_cap(project, found, missing, ch_counts: dict[str, int], cap: int) -> bool:
    """Whether the project's live spans of the traces ``found`` in Postgres and
    of those ``missing`` there, as ClickHouse counted them, are more than
    ``cap``. Postgres counts one span over it at most, however many there are."""
    spans = ObservationSpan.no_workspace_objects.using("default").filter(
        project_id=project.id, trace_id__in=found, deleted=False
    )
    in_postgres = spans.order_by().values("pk")[: cap + 1].count()
    return in_postgres + sum(ch_counts.get(t, 0) for t in missing) > cap


def _delete_traces(
    project, trace_ids: list[str], *, actor, source: str, api_key=None
) -> tuple[list[str], list[str]]:
    from tracer.services.analysis_retention import read_session_aliases
    from tracer.views.trace import _soft_delete_trace_tree

    cap = max_delete_spans()
    # A ClickHouse read, so before anything is locked. A trace that joins a
    # session after it leaves that session to the queued retry.
    session_ids = list(
        Trace.no_workspace_objects.using("default")
        .filter(project=project, id__in=trace_ids, session_id__isnull=False)
        .order_by()
        .values_list("session_id", flat=True)
        .distinct()
    )
    session_aliases = read_session_aliases(session_ids)
    rows = Trace.no_workspace_objects.filter(
        project=project, id__in=trace_ids, deleted=False
    )
    found = {str(pk) for pk in rows.using("default").values_list("pk", flat=True)}
    missing = [t for t in trace_ids if t not in found]
    asked: set[str] = set()
    ch_counts: dict[str, int] = {}
    while True:
        # ClickHouse is asked before anything is locked, too.
        ch_counts.update(
            _ch_only_counts(project, [t for t in missing if t not in asked])
        )
        asked.update(missing)
        # So are the Postgres spans counted: a request over the cap is refused
        # here, and nobody waits for the project meanwhile. What arrives after
        # this is counted under the lock.
        if _over_cap(project, found, missing, ch_counts, cap):
            raise DeleteTooLarge
        with cooperative_pg_response_writer(), transaction.atomic():
            # The project before its traces, as every other removal takes them,
            # and the gate of the score writers before either.
            _hold_project(project.id)
            traces = list(
                rows.select_for_update(of=("self",))
                .order_by("pk")
                .only("id", "project_id", "session_id")
            )
            found = {str(trace.id) for trace in traces}
            missing = [t for t in trace_ids if t not in found]
            if asked.issuperset(missing):
                if _over_cap(project, found, missing, ch_counts, cap):
                    raise DeleteTooLarge
                tree = _soft_delete_trace_tree(traces, session_aliases=session_aliases)
                deleted = [str(t) for t in tree]
                retire_trace_comments(project, deleted)
                break
        # A trace lost its Postgres row since ClickHouse was asked, and may
        # still be live there. Nothing has changed yet: that one is asked
        # about as well (each only once, so this ends), and the delete starts
        # over with what it knows now.
    ch_ids = [t for t in missing if t in ch_counts]
    failed: list[str] = []
    gone: list[str] = []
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
    # After the tombstones: nothing begun from here on reads the deleted spans.
    cutoff = timezone.now()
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
