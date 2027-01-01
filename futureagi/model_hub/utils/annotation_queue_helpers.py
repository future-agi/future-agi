import math
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, TypedDict

import structlog
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import DatabaseError
from django.db.models import DateTimeField, Exists, F, FloatField, OuterRef, Q
from django.db.models.functions import Cast

from model_hub.constants import ANNOTATION_LABEL_VALUE_KEYS
from model_hub.models.choices import (
    AnnotatorRole,
    AutomationRuleTriggerFrequency,
    QueueItemSourceType,
)
from simulate.selectors.call_transcripts import with_speakers
from simulate.serializers import CallTranscriptSerializer
from simulate.services.call_provider import public_provider_call_data
from simulate.utils.stored_transcript_roles import get_displayable_transcript_roles

if TYPE_CHECKING:
    from model_hub.models.annotation_queues import AutomationRule

logger = structlog.get_logger(__name__)

# The whole metadata of a default queue's item that nobody added: an answer in
# the trace or session screen made it. Without an answer it is no work to do.
MADE_BY_ANSWER = {"from_answer": True}

# Maps source_type to (app_label.ModelName, fk_field_name)
SOURCE_MODEL_MAP = {
    QueueItemSourceType.DATASET_ROW.value: ("model_hub.Row", "dataset_row"),
    QueueItemSourceType.TRACE.value: ("tracer.Trace", "trace"),
    QueueItemSourceType.OBSERVATION_SPAN.value: (
        "tracer.ObservationSpan",
        "observation_span",
    ),
    QueueItemSourceType.PROTOTYPE_RUN.value: (
        "model_hub.RunPrompter",
        "prototype_run",
    ),
    QueueItemSourceType.CALL_EXECUTION.value: (
        "simulate.CallExecution",
        "call_execution",
    ),
    QueueItemSourceType.TRACE_SESSION.value: (
        "tracer.TraceSession",
        "trace_session",
    ),
}

# Tracer-owned sources live only in ClickHouse (the tracer app is CH-native; the
# legacy PG tables are gone). Annotation reads of these resolve/render/filter from
# CH, never PG. The remaining source types stay PG-backed.
_CH_NATIVE_SOURCE_TYPES = frozenset(
    {
        QueueItemSourceType.TRACE.value,
        QueueItemSourceType.OBSERVATION_SPAN.value,
        QueueItemSourceType.TRACE_SESSION.value,
    }
)

FILTER_MODE_SOURCE_TYPES = {
    QueueItemSourceType.DATASET_ROW.value,
    QueueItemSourceType.TRACE.value,
    QueueItemSourceType.OBSERVATION_SPAN.value,
    QueueItemSourceType.TRACE_SESSION.value,
    QueueItemSourceType.CALL_EXECUTION.value,
}

AUTOMATION_RULE_FILTER_ERROR_MESSAGE = (
    "Rule evaluation failed while applying filters. Check the selected fields "
    "and values, then try again."
)
AUTOMATION_RULE_TIME_LIMIT_ERROR = (
    "This run reached its time limit, so nothing was added or sent. The next run "
    "starts again. If this happens every time, narrow the filters or shorten the "
    "time range."
)
AUTOMATION_RULE_CONTINUES_ERROR = (
    "This run reached its time limit before it had read the whole project, so "
    "nothing was added or sent yet. The next run, by schedule or with Run now, "
    "goes on where this one stopped."
)
AUTOMATION_RULE_RUN_FAILED_ERROR = (
    "Rule run failed unexpectedly. Please retry; contact support if it persists."
)
AUTOMATION_RULE_SCOPE_ERROR = (
    "Automation rule source is outside the queue workspace or unavailable."
)
AUTOMATION_RULE_SCOPE_CODE = "automation_rule_scope_unavailable"
AUTOMATION_RULE_ACTOR_CODE = "automation_rule_actor_unavailable"
AUTOMATION_RULE_ACTOR_ERROR = (
    "Automation rule actor is unavailable or no longer authorized."
)
AUTOMATION_RULE_DISABLED_ERROR = "Rule is disabled. Enable it before running."
AUTOMATION_RULE_ENTITLEMENT_CODE = "automation_rule_entitlement_refused"
AUTOMATION_RULE_ENTITLEMENT_ERROR = (
    "Automation rules are unavailable under the organization's current entitlement."
)
TRACE_IN_PROGRESS_ADD_ERROR = (
    "Trace is still in progress and can't be added to an annotation queue yet."
)

# Statuses that by themselves say a trace's root span has finished.
_TERMINAL_SPAN_STATUSES = frozenset({"OK", "ERROR"})


def _is_finished_root_span(root_span):
    """Whether a trace's root span has finished (the trace is complete, addable)."""
    status = getattr(root_span, "status", None)
    if (status or "").upper() in _TERMINAL_SPAN_STATUSES:
        return True
    # UNSET is the OpenTelemetry default, so a finished span may keep it. A span
    # sent without an end can be stored as ending in 1970: compare with the start.
    start_time = getattr(root_span, "start_time", None)
    end_time = getattr(root_span, "end_time", None)
    return bool(start_time and end_time and end_time > start_time)


def _automation_rule_filter_error_message(exc):
    """Return a short public error while full exception details stay in logs."""
    from model_hub.services.bulk_selection import read_ran_out_of_budget
    from tracer.services.clickhouse.query_builders.filters import (
        FilterTranslationError,
    )

    if isinstance(exc, FilterTranslationError):
        return "One or more filter conditions are unsupported or invalid."
    if read_ran_out_of_budget(exc):
        return AUTOMATION_RULE_TIME_LIMIT_ERROR
    message = str(exc).strip()
    if isinstance(exc, ValueError) and message and "\n" not in message:
        return message[:240]
    return AUTOMATION_RULE_FILTER_ERROR_MESSAGE


def _call_execution_metric_payload(call):
    avg_agent_latency_ms = getattr(call, "avg_agent_latency_ms", None)
    payload = {
        "response_time_ms": getattr(call, "response_time_ms", None),
        "latency_ms": avg_agent_latency_ms,
        "avg_agent_latency_ms": avg_agent_latency_ms,
    }
    return {key: value for key, value in payload.items() if value is not None}


def _call_transcript_turns(call: Any) -> list[dict[str, Any]]:
    if not call:
        return []
    try:
        rows = getattr(call, "_displayable_transcripts", None)
        if rows is None:
            rows = list(
                with_speakers(
                    call.transcripts.filter(
                        speaker_role__in=get_displayable_transcript_roles()
                    )
                ).order_by("start_time_ms")
            )
        return list(CallTranscriptSerializer(rows, many=True).data)
    except (ObjectDoesNotExist, AttributeError, DatabaseError) as exc:
        logger.warning(
            "call_transcript_fetch_failed", call_id=str(call.id), error=str(exc)
        )
        return []


def get_source_model(source_type):
    """Return the Django model class for a given source_type."""
    from django.apps import apps

    model_path, _ = SOURCE_MODEL_MAP.get(source_type, (None, None))
    if not model_path:
        return None
    app_label, model_name = model_path.rsplit(".", 1)
    try:
        return apps.get_model(app_label, model_name)
    except LookupError:
        logger.warning("source_model_not_found", source_type=source_type)
        return None


def get_fk_field_name(source_type):
    """Return the FK field name on QueueItem for a given source_type."""
    _, fk_field = SOURCE_MODEL_MAP.get(source_type, (None, None))
    return fk_field


def _trace_project_workspace_filter(workspace):
    if getattr(workspace, "is_default", False):
        return Q(project__workspace=workspace) | Q(project__workspace__isnull=True)
    return Q(project__workspace=workspace)


def is_source_available_for_annotation(source_type, source_obj):
    """Return ``(is_available, reason)`` for a single queue add-item.

    CH-native: a trace is in progress until its CH root span has finished (see
    :func:`_is_finished_root_span`); then it's addable. ``source_obj`` is the
    duck-typed :class:`_CHTraceSource` the resolver already built, so its
    ``root_span`` is in hand — no extra CH read. A source with no resolvable root
    never reaches here (the resolver returns ``None`` first); defensively, a
    missing root reads as available. Never query PG.
    """
    if source_type != QueueItemSourceType.TRACE.value:
        return True, None
    root_span = getattr(source_obj, "root_span", None)
    if root_span is None or _is_finished_root_span(root_span):
        return True, None
    return False, TRACE_IN_PROGRESS_ADD_ERROR


def filter_available_source_ids_for_annotation(
    source_type,
    source_ids,
    *,
    organization=None,
    workspace=None,
    project_id=None,
    deadline=None,
):
    """Split resolved filter-mode trace IDs into available / unavailable.

    CH-native mirror of :func:`is_source_available_for_annotation` for the bulk
    filter path: a trace is in progress until its CH root span has finished.
    Reads the roots LEAN in one batched call (OOM-safe) via
    :func:`_batch_ch_trace_roots`, scoped by ``project_id`` (the filter selection is
    per-project). A trace with no CH root reads as available (it was never resolvable
    as in-progress). FAIL OPEN on a CH error — a transient read must not silently
    drop every add; a caller with a ``deadline`` must check it again afterwards,
    because a read stopped by it fails open too. ``organization`` / ``workspace``
    are already applied upstream by ``resolve_filtered_trace_ids``. Returns
    ``(available_ids, unavailable_count, unavailable_message, previews_by_id)``
    preserving input order. Never query PG.

    ``previews_by_id`` ({trace_id: payload}) hands the caller the grid preview built
    from the roots this function already read, so the add path can persist
    ``QueueItem.source_preview`` without a second CH read (TH-7211). Empty for
    non-trace types and whenever the roots could not be read.
    """
    ordered_ids = [str(source_id) for source_id in source_ids]
    if source_type != QueueItemSourceType.TRACE.value or not ordered_ids:
        return ordered_ids, 0, None, {}

    roots_by_trace = _batch_ch_trace_roots(
        ordered_ids,
        project_id=str(project_id) if project_id else None,
        caller="add_items",
        deadline=deadline,
    )

    def _available(trace_id):
        root = roots_by_trace.get(trace_id)
        # No CH root → available (matches the single-add no-root branch); else
        # addable only once the root span has finished.
        return root is None or _is_finished_root_span(root)

    available_ids = [sid for sid in ordered_ids if _available(sid)]
    previews_by_id = {}
    for trace_id, root in roots_by_trace.items():
        if root is None:
            continue
        previews_by_id[trace_id] = _trace_preview_payload(root)
    unavailable_count = len(ordered_ids) - len(available_ids)
    if unavailable_count <= 0:
        return available_ids, 0, None, previews_by_id

    if unavailable_count == 1:
        message = (
            "1 trace is still in progress and was not added to the annotation queue."
        )
    else:
        message = (
            f"{unavailable_count} traces are still in progress and "
            "were not added to the annotation queue."
        )
    return available_ids, unavailable_count, message, previews_by_id


def _organization_pk(value):
    if value is None:
        return None
    return getattr(value, "pk", None) or getattr(value, "id", None) or value


def _object_organization(obj):
    if obj is None:
        return None
    org_id = getattr(obj, "organization_id", None)
    if org_id is not None:
        return org_id
    return getattr(obj, "organization", None)


def _matches_organization(actual_org, expected_org) -> bool:
    actual_id = _organization_pk(actual_org)
    expected_id = _organization_pk(expected_org)
    if actual_id is None or expected_id is None:
        return False
    return str(actual_id) == str(expected_id)


def source_project(source_obj, organization=None):
    """Return the PG ``Project`` for *source_obj*, or ``None``.

    A tracer source resolves CH-native and duck-types (``_CHTraceSource`` /
    :class:`CHSpan` / ``_CHTraceSessionSource``) — it carries only ``project_id``,
    not a ``.project`` relation. Resolve the Project row directly (org-scoped when
    given, fail-closed): the default-queue scope row lives in PG, which is not a
    tracer table, and cross-store FK joins aren't possible. A PG-backed source
    (dataset_row / call_execution) still exposes ``.project`` and short-circuits.
    """
    project = getattr(source_obj, "project", None)
    if project is not None:
        if organization is not None:
            project_org = _object_organization(project)
            if not _matches_organization(project_org, organization):
                return None
        return project
    project_id = getattr(source_obj, "project_id", None)
    if not project_id or organization is None:
        return None
    from tracer.models.project import Project

    return Project.objects.filter(id=project_id, organization=organization).first()


_TRACER_SOURCE_TYPES = frozenset(
    {
        QueueItemSourceType.TRACE.value,
        QueueItemSourceType.OBSERVATION_SPAN.value,
        QueueItemSourceType.TRACE_SESSION.value,
    }
)


def resolve_source_organization_and_workspace(
    source_type, source_obj, organization=None
):
    """Return ``(organization, workspace)`` for a PG or CH source object."""
    source_org = _get_source_organization(source_obj)
    source_workspace = _get_source_workspace(source_obj)
    if source_org is None and source_type in _TRACER_SOURCE_TYPES:
        project = source_project(source_obj, organization)
        if project is not None:
            source_org = getattr(project, "organization", None)
            if source_workspace is None:
                source_workspace = getattr(project, "workspace", None)
    return source_org, source_workspace


def tracer_project_id_for_source(source_type, source_obj):
    """Denormalized ``tracer.Project`` id for a Score on *source_obj*, or ``None``.

    Only tracer sources (trace/observation_span/trace_session) carry a tracer
    project; other source types return ``None``. Reads ``project_id`` straight
    off the source object (no DB hit) so it's safe on the hot write path.
    """
    if source_type not in _TRACER_SOURCE_TYPES:
        return None
    project_id = getattr(source_obj, "project_id", None)
    if project_id is not None:
        return project_id
    project = getattr(source_obj, "project", None)
    return getattr(project, "id", None) if project is not None else None


# Every column a Score can name its source project through. tracer_project_id
# and QueueItem.project are bare ids (no DB constraint), so nothing on write
# stops one from pointing at another organization's project.
_SCORE_SOURCE_PROJECT_FIELDS = (
    "tracer_project_id",
    "queue_item__project_id",
    "queue_item__queue__project_id",
)


def scores_in_their_own_organization(queryset):
    """Exclude scores whose source project belongs to another organization.

    Shared by the public score list, score analytics and the dataset score
    ACL, so all three read the same tenant boundary. A NULL project passes:
    the correlated EXISTS finds no row to exclude.
    """
    from tracer.models.project import Project

    return queryset.filter(
        *(
            ~Exists(
                # _base_manager: no default-manager filter (soft delete,
                # workspace) may hide a foreign project from this check.
                Project._base_manager.filter(pk=OuterRef(field)).exclude(
                    organization_id=OuterRef("organization_id")
                )
            )
            for field in _SCORE_SOURCE_PROJECT_FIELDS
        )
    )


def _valid_uuid_str(value) -> str | None:
    if value is None:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def span_source_trace_id(source_type, source_obj) -> str | None:
    """Valid-UUID ``trace_id`` of an ``observation_span`` source, else ``None``.

    Stamped as a denormalized locator on span ``Score`` rows so span scores
    roll up to their trace in reads (including CH-only spans with no PG row)."""
    if source_type != QueueItemSourceType.OBSERVATION_SPAN.value or source_obj is None:
        return None
    return _valid_uuid_str(getattr(source_obj, "trace_id", None))


def span_locators_for_queue_item(
    item, *, source_obj=None, organization=None, workspace=None
) -> tuple[str | None, Any]:
    """Resolve ``(trace_id, tracer_project_id)`` for a ``QueueItem``.

    For ``observation_span`` items, prefers an already-resolved ``source_obj``
    and cached ``source_preview`` / ``metadata`` fields (zero extra queries),
    falling back to source resolution and a tenant-scoped Postgres lookup for
    legacy items. This lookup never fails the score write."""
    if item is None:
        return None, None
    tracer_project_id = getattr(
        item, "project_id", None
    ) or tracer_project_id_for_source(item.source_type, source_obj)
    if item.source_type != QueueItemSourceType.OBSERVATION_SPAN.value:
        return None, tracer_project_id
    if not item.observation_span_id:
        return None, tracer_project_id

    trace_id = span_source_trace_id(item.source_type, source_obj)
    if not trace_id:
        for container in (
            getattr(item, "source_preview", None),
            getattr(item, "metadata", None),
        ):
            if isinstance(container, dict):
                cached = _valid_uuid_str(container.get("trace_id"))
                if cached:
                    trace_id = cached
                    break

    if trace_id and tracer_project_id:
        return trace_id, tracer_project_id

    org = organization or getattr(item, "organization", None)
    ws = workspace or getattr(item, "workspace", None)
    resolved = resolve_source_object(
        QueueItemSourceType.OBSERVATION_SPAN.value,
        item.observation_span_id,
        organization=org,
        workspace=ws,
        project_id=tracer_project_id,
        caller="span_locators",
    )
    if resolved is not None:
        trace_id = trace_id or span_source_trace_id(item.source_type, resolved)
        tracer_project_id = tracer_project_id or tracer_project_id_for_source(
            item.source_type, resolved
        )
        if trace_id and tracer_project_id:
            return trace_id, tracer_project_id

    org_id = getattr(org, "pk", None) or getattr(item, "organization_id", None)
    if org_id is not None and (not trace_id or not tracer_project_id):
        from tracer.models.observation_span import ObservationSpan

        # A span id can repeat across projects, so the legacy Postgres row is
        # used only when it belongs to the item's project (when known) or, for
        # items without a project, to a project in the item's workspace.
        # ``ObservationSpan.id`` is the primary key, so at most one row matches.
        rows = ObservationSpan.no_workspace_objects.filter(
            pk=item.observation_span_id,
            project__organization_id=org_id,
        )
        if tracer_project_id:
            rows = rows.filter(project_id=tracer_project_id)
        elif ws is not None:
            workspace_q = Q(project__workspace=ws)
            if getattr(ws, "is_default", False):
                workspace_q |= Q(project__workspace__isnull=True)
            rows = rows.filter(workspace_q)
        else:
            rows = rows.none()
        row = rows.values_list("trace_id", "project_id").first()
        if row is not None:
            pg_trace_id = _valid_uuid_str(row[0])
            pg_project_id = row[1]
            # Never pair a cached trace_id with another trace's project.
            if not trace_id or trace_id == pg_trace_id:
                trace_id = trace_id or pg_trace_id
                tracer_project_id = tracer_project_id or pg_project_id
    return trace_id, tracer_project_id


def span_trace_id_for_queue_item(
    item, *, source_obj=None, organization=None, workspace=None
) -> str | None:
    """Resolve the denormalized ``trace_id`` for an ``observation_span`` QueueItem."""
    trace_id, _ = span_locators_for_queue_item(
        item,
        source_obj=source_obj,
        organization=organization,
        workspace=workspace,
    )
    return trace_id


def _resolve_default_queue_scope(source_type, source_obj, organization=None):
    """Return ``(lookup_kwargs, scope_name)`` identifying the default-queue
    scope for *source_obj*, or ``(None, None)`` if the source has no
    resolvable scope (e.g. a prototype_run without a develop project).

    Default queues are scoped per project / dataset / agent definition —
    they're not per-row. This helper centralises the mapping so the scores
    endpoints and the explicit ``get-or-create-default`` endpoint agree on
    what counts as "the default queue" for a given source.
    """
    if source_type in (
        QueueItemSourceType.TRACE.value,
        QueueItemSourceType.OBSERVATION_SPAN.value,
        QueueItemSourceType.TRACE_SESSION.value,
    ):
        project = source_project(source_obj, organization)
        if not project:
            return None, None
        scope_name = (
            getattr(project, "name", None)
            or getattr(project, "agent_name", None)
            or str(project)
        )
        return {"project": project}, scope_name
    if source_type == QueueItemSourceType.DATASET_ROW.value:
        dataset = getattr(source_obj, "dataset", None)
        if not dataset:
            return None, None
        if organization is not None:
            dataset_org = _object_organization(dataset)
            if not _matches_organization(dataset_org, organization):
                return None, None
        return {"dataset": dataset}, getattr(dataset, "name", None) or str(dataset)
    if source_type == QueueItemSourceType.CALL_EXECUTION.value:
        if organization is not None:
            source_org = _get_source_organization(source_obj)
            if not _matches_organization(source_org, organization):
                return None, None
        agent_def = getattr(
            getattr(source_obj, "test_execution", None), "agent_definition", None
        )
        if not agent_def:
            return None, None
        if organization is not None:
            agent_org = _object_organization(agent_def)
            if not _matches_organization(agent_org, organization):
                return None, None
        scope_name = (
            getattr(agent_def, "name", None)
            or getattr(agent_def, "agent_name", None)
            or str(agent_def)
        )
        return {"agent_definition": agent_def}, scope_name
    return None, None


DEFAULT_QUEUE_ARCHIVED_MESSAGE = (
    "This source's default annotation queue is archived. "
    "A queue manager can restore it."
)


class DefaultQueueArchived(Exception):
    """The source's default queue is archived and the caller may not restore it."""

    def __init__(self, queue=None):
        super().__init__(DEFAULT_QUEUE_ARCHIVED_MESSAGE)
        self.queue = queue


_DEFAULT_QUEUE_NAME_PREFIX = "Default - "
_DEFAULT_QUEUE_NAME_MAX_LENGTH = 255


def default_queue_name(scope_name: str | None) -> str:
    """Build a default annotation queue name that fits within 255 characters."""
    name = scope_name or ""
    return f"{_DEFAULT_QUEUE_NAME_PREFIX}{name}"[:_DEFAULT_QUEUE_NAME_MAX_LENGTH]


def create_default_queue_atomic(
    *,
    lookup: dict[str, Any],
    organization: Any,
    workspace: Any,
    scope_name: str | None,
    created_by: Any,
) -> tuple[Any, bool]:
    """Create the default queue for *lookup* inside a savepoint, or fetch the winner.

    Returns ``(queue, created)``. The ``AnnotationQueue.objects.create`` runs
    inside a nested ``transaction.atomic()`` savepoint so an ``IntegrityError``
    from a concurrent creator hitting ``unique_default_queue_per_*`` rolls back
    only the savepoint without poisoning an outer transaction (e.g. bulk score
    writes). Re-raises ``IntegrityError`` if no active default queue exists for
    the scope after the collision.
    """
    from django.db import IntegrityError, transaction

    from model_hub.models.annotation_queues import (
        AnnotationQueue,
        AnnotationQueueStatusChoices,
    )

    try:
        with transaction.atomic():
            queue = AnnotationQueue.objects.create(
                is_default=True,
                name=default_queue_name(scope_name),
                description=f"Default annotation queue for {scope_name}",
                status=AnnotationQueueStatusChoices.ACTIVE.value,
                organization=organization,
                workspace=workspace,
                created_by=created_by,
                **lookup,
            )
            return queue, True
    except IntegrityError:
        existing = AnnotationQueue.objects.filter(
            **lookup,
            is_default=True,
            deleted=False,
            organization=organization,
        ).first()
        if existing is None:
            raise
        return existing, False


def resolve_default_queue_for_source(
    source_type, source_obj, organization, user, *, request=None
):
    """Return the active default ``AnnotationQueue`` for *source_obj*, creating
    one if neither an active nor an archived default exists for the scope.

    Returns ``None`` when the source has no resolvable scope (e.g. an
    orphaned ``prototype_run`` not linked to a project) so callers can
    decide whether to attribute the score elsewhere or skip queue scoping.

    An archived default queue is restored when *request* comes from a
    workspace writer: annotating a source brings its queue back. Without a
    request (backfill commands), or for anyone else, it is neither restored
    nor replaced and :class:`DefaultQueueArchived` is raised. Reusing or
    restoring a default queue adds the user as an annotator only; the creator
    of a new default queue is its manager.

    NOTE: this is the single source of truth for "what queue does an
    inline/auto-created score belong to". Score writes from
    ``/scores/`` and ``/scores/bulk/`` route through here so every Score
    row has a non-null queue_item — matching the new per-queue uniqueness.
    """
    from model_hub.models.annotation_queues import AnnotationQueue

    if organization is None:
        return None

    source_org, source_workspace = resolve_source_organization_and_workspace(
        source_type, source_obj, organization=organization
    )
    if not _matches_organization(source_org, organization):
        logger.warning(
            "default_queue_source_org_mismatch",
            source_type=source_type,
            expected_org=str(_organization_pk(organization)),
            actual_org=str(_organization_pk(source_org)) if source_org else None,
        )
        return None

    lookup, scope_name = _resolve_default_queue_scope(
        source_type, source_obj, organization=organization
    )
    if not lookup:
        return None

    queue = AnnotationQueue.objects.filter(
        **lookup,
        is_default=True,
        deleted=False,
        organization=organization,
    ).first()
    if queue:
        _ensure_default_queue_annotator(queue, user)
        return queue

    archived = (
        AnnotationQueue.all_objects.filter(
            **lookup,
            is_default=True,
            deleted=True,
            organization=organization,
        )
        .order_by("-deleted_at")
        .first()
    )
    if archived:
        queue = _restore_default_queue_for_writer(archived, lookup, request)
        _ensure_default_queue_annotator(queue, user)
        return queue

    scope_obj = next(iter(lookup.values()))
    workspace = getattr(scope_obj, "workspace", None)
    if workspace is not None:
        ws_org = _object_organization(workspace)
        if not _matches_organization(ws_org, organization):
            workspace = None
    if workspace is None and source_workspace is not None:
        ws_org = _object_organization(source_workspace)
        if _matches_organization(ws_org, organization):
            workspace = source_workspace

    queue, created = create_default_queue_atomic(
        lookup=lookup,
        organization=organization,
        workspace=workspace,
        scope_name=scope_name,
        created_by=user,
    )
    if created:
        _ensure_default_queue_member_can_manage(queue, user)
    else:
        _ensure_default_queue_annotator(queue, user)
    return queue


def _restore_default_queue_for_writer(archived, lookup, request):
    """Bring *archived* back for a workspace writer and return the active queue.

    Raises :class:`DefaultQueueArchived` when there is no request or its user
    may not restore the queue. The restore runs in a savepoint, so when
    another default queue for *lookup* became active in the meantime, that
    queue is returned and an outer transaction stays usable.
    """
    from django.db import IntegrityError, transaction

    from model_hub.models.annotation_queues import AnnotationQueue
    from model_hub.views.annotation_queues import (
        _can_restore_default_queue,
        _restore_archived_default_queue,
    )

    if request is None or not _can_restore_default_queue(archived, request):
        raise DefaultQueueArchived(archived)
    try:
        with transaction.atomic():
            _restore_archived_default_queue(archived)
    except IntegrityError:
        active = AnnotationQueue.objects.filter(
            **lookup,
            is_default=True,
            deleted=False,
            organization=archived.organization,
        ).first()
        if active is None:
            raise DefaultQueueArchived(archived) from None
        return active
    return archived


def _is_current_queue_scope_member(queue, user) -> bool:
    """Return whether *user* is a current member of *queue*'s org and workspace."""
    from model_hub.models.annotation_queues import is_current_queue_scope_member

    return is_current_queue_scope_member(queue, user)


def _ensure_default_queue_annotator(queue, user):
    """Add *user* to an existing default queue as an annotator.

    An existing active membership is left unchanged, so a manager is never
    downgraded and a plain member is never promoted.
    """
    if not queue or not user or not getattr(queue, "is_default", False):
        return None
    if not _is_current_queue_scope_member(queue, user):
        logger.debug(
            "default_queue_annotator_skipped_non_member",
            queue_id=str(getattr(queue, "id", "")),
            user_id=str(getattr(user, "id", "")),
        )
        return None

    from django.db import IntegrityError, transaction

    from model_hub.models.annotation_queues import AnnotationQueueAnnotator
    from model_hub.models.choices import AnnotatorRole

    active = AnnotationQueueAnnotator.objects.filter(
        queue=queue,
        user=user,
        deleted=False,
    ).first()
    if active:
        return active

    soft_deleted = (
        AnnotationQueueAnnotator.all_objects.filter(queue=queue, user=user)
        .order_by("-updated_at")
        .first()
    )
    if soft_deleted:
        soft_deleted.deleted = False
        soft_deleted.deleted_at = None
        soft_deleted.role = AnnotatorRole.ANNOTATOR.value
        soft_deleted.roles = [AnnotatorRole.ANNOTATOR.value]
        soft_deleted.save(
            update_fields=["deleted", "deleted_at", "role", "roles", "updated_at"]
        )
        return soft_deleted

    try:
        with transaction.atomic():
            return AnnotationQueueAnnotator.objects.create(
                queue=queue,
                user=user,
                role=AnnotatorRole.ANNOTATOR.value,
                roles=[AnnotatorRole.ANNOTATOR.value],
            )
    except IntegrityError:
        existing = AnnotationQueueAnnotator.objects.filter(
            queue=queue,
            user=user,
            deleted=False,
        ).first()
        if existing is None:
            raise
        return existing


def _ensure_default_queue_member_can_manage(queue, user):
    """Give the creator of a new default queue full queue roles.

    Default queues are created/reused from inline annotation surfaces, not
    only from the queue settings page. Without this membership, a user can
    create annotations but cannot manage the resulting default queue.
    """
    if not queue or not user or not getattr(queue, "is_default", False):
        return None
    if not _is_current_queue_scope_member(queue, user):
        logger.debug(
            "default_queue_manager_skipped_non_member",
            queue_id=str(getattr(queue, "id", "")),
            user_id=str(getattr(user, "id", "")),
        )
        return None

    from django.db import IntegrityError, transaction

    from model_hub.models.annotation_queues import (
        FULL_ACCESS_QUEUE_ROLES,
        AnnotationQueueAnnotator,
    )
    from model_hub.models.choices import AnnotatorRole

    active = AnnotationQueueAnnotator.objects.filter(
        queue=queue,
        user=user,
        deleted=False,
    ).first()
    if active:
        if (
            active.role == AnnotatorRole.MANAGER.value
            and active.normalized_roles == FULL_ACCESS_QUEUE_ROLES
        ):
            return active
        active.role = AnnotatorRole.MANAGER.value
        active.roles = FULL_ACCESS_QUEUE_ROLES
        active.save(update_fields=["role", "roles", "updated_at"])
        return active

    soft_deleted = (
        AnnotationQueueAnnotator.all_objects.filter(queue=queue, user=user)
        .order_by("-updated_at")
        .first()
    )
    if soft_deleted:
        soft_deleted.deleted = False
        soft_deleted.deleted_at = None
        soft_deleted.role = AnnotatorRole.MANAGER.value
        soft_deleted.roles = FULL_ACCESS_QUEUE_ROLES
        soft_deleted.save(
            update_fields=["deleted", "deleted_at", "role", "roles", "updated_at"]
        )
        return soft_deleted

    try:
        with transaction.atomic():
            return AnnotationQueueAnnotator.objects.create(
                queue=queue,
                user=user,
                role=AnnotatorRole.MANAGER.value,
                roles=FULL_ACCESS_QUEUE_ROLES,
            )
    except IntegrityError:
        existing = AnnotationQueueAnnotator.objects.filter(
            queue=queue,
            user=user,
            deleted=False,
        ).first()
        if existing is None:
            raise
        if (
            existing.role != AnnotatorRole.MANAGER.value
            or existing.normalized_roles != FULL_ACCESS_QUEUE_ROLES
        ):
            existing.role = AnnotatorRole.MANAGER.value
            existing.roles = FULL_ACCESS_QUEUE_ROLES
            existing.save(update_fields=["role", "roles", "updated_at"])
        return existing


def resolve_default_queue_item_for_source(
    source_type, source_obj, organization, user, *, request=None
):
    """Return a ``QueueItem`` on the source's default queue, creating both
    the queue and the item if they don't exist yet.

    Used by score writes to guarantee every Score has a ``queue_item``.
    Returns ``None`` when the source has no resolvable default-queue scope.
    *request* lets a workspace writer bring an archived default queue back,
    see :func:`resolve_default_queue_for_source`.

    *source_obj* may be either a Django model instance (uses ``.pk``) or
    a CH-loaded dataclass like :class:`CHSpan` (uses ``.id``); the FK
    column on ``QueueItem`` is a ``CharField``-like that accepts the str
    UUID identically either way.
    """
    from model_hub.models.annotation_queues import PROJECT_SCOPED_QUEUE_FKS
    from model_hub.models.choices import QueueItemStatus

    if organization is None:
        return None

    source_org, _ = resolve_source_organization_and_workspace(
        source_type, source_obj, organization=organization
    )
    if not _matches_organization(source_org, organization):
        logger.warning(
            "default_queue_item_source_org_mismatch",
            source_type=source_type,
            expected_org=str(_organization_pk(organization)),
            actual_org=str(_organization_pk(source_org)) if source_org else None,
        )
        return None

    queue = resolve_default_queue_for_source(
        source_type, source_obj, organization, user, request=request
    )
    if not queue:
        return None

    fk_field = get_fk_field_name(source_type)
    if not fk_field:
        return None

    # CHSpan dataclasses don't expose a Django ``pk`` descriptor; fall back
    # to ``.id`` for parity. Django models also expose ``.id`` for the PK on
    # every model in this codebase, so this works uniformly.
    source_pk = getattr(source_obj, "pk", None) or getattr(source_obj, "id", None)
    if source_pk is None:
        return None

    # A tracer default queue is the source copy's project; stamp it as
    # add_items does, so reads pinned to one copy can tell its notes
    # from another copy's. Other default queues have no project.
    project_id = queue.project_id
    if not project_id and fk_field in PROJECT_SCOPED_QUEUE_FKS:
        project_id = getattr(source_obj, "project_id", None)
    item, _ = get_or_create_source_queue_item(
        queue,
        source_type,
        source_pk,
        project_id=project_id,
        defaults={
            "organization": queue.organization,
            "workspace": queue.workspace,
            "status": QueueItemStatus.PENDING.value,
            "metadata": dict(MADE_BY_ANSWER),
            **(
                {"source_preview": preview_payload}
                if (
                    source_type == QueueItemSourceType.OBSERVATION_SPAN.value
                    and (
                        preview_payload := preview_payload_for_source(
                            source_type, source_obj
                        )
                    )
                    is not None
                )
                else {}
            ),
        },
    )
    return item


def get_or_create_source_queue_item(
    queue,
    source_type,
    source_pk,
    *,
    project_id=None,
    defaults=None,
    manager=None,
):
    """Get or create the active single-source item for ``source_pk`` on ``queue``.

    Collector IDs (trace / span / session) are unique only within a project,
    so their identity is (queue, project, id). A queue may also hold one legacy
    row whose project was never recorded. An item stamped with ``project_id``
    wins, then the legacy row; otherwise a row stamped with ``project_id`` is
    created. A bare-id lookup would match both rows and raise
    MultipleObjectsReturned. Other sources keep the (queue, id) identity and
    take ``project_id`` as a default only.
    """
    from model_hub.models.annotation_queues import PROJECT_SCOPED_QUEUE_FKS, QueueItem

    fk_field = get_fk_field_name(source_type)
    qs_manager = manager if manager is not None else QueueItem.objects
    identity = {
        "queue": queue,
        "source_type": source_type,
        f"{fk_field}_id": source_pk,
        "deleted": False,
    }
    defaults = dict(defaults or {})
    if fk_field not in PROJECT_SCOPED_QUEUE_FKS:
        defaults.setdefault("project_id", project_id)
        return qs_manager.get_or_create(**identity, defaults=defaults)

    scopes = Q(project__isnull=True)
    if project_id:
        scopes |= Q(project_id=project_id)
    existing = (
        qs_manager.filter(scopes, **identity)
        .order_by(F("project_id").asc(nulls_last=True), "created_at", "pk")
        .first()
    )
    if existing is not None:
        return existing, False
    return qs_manager.get_or_create(
        **identity, project_id=project_id or None, defaults=defaults
    )


def hold_queue_item(item_id: uuid.UUID) -> bool:
    """Lock a queue item until the transaction ends. False when it is gone.

    Whoever saves or deletes answers on an item takes the revision writer
    first, then the item, then the answers: in any other order two of them
    could wait for each other. The lock leaves foreign key checks free.
    """
    from model_hub.models.annotation_queues import QueueItem

    held = (
        QueueItem.no_workspace_objects.select_for_update(of=("self",), no_key=True)
        .filter(pk=item_id, deleted=False)
        .first()
    )
    return held is not None


def keep_added_items(queue, **sources):
    """The items ``sources`` finds in the queue were added by a person or an
    automation rule now, or are named by a feedback token, and stay without an
    answer too, also those an answer had made before."""
    from model_hub.models.annotation_queues import QueueItem

    if queue.is_default:
        QueueItem.objects.filter(
            queue=queue, deleted=False, metadata=MADE_BY_ANSWER, **sources
        ).update(metadata={})


def attach_unlinked_scores(item, label_ids, *, project_id=None, annotator_id=None):
    """Put the live scores of ``item``'s source that belong to no item on it.

    These were given before the source had an item in its default queue, or
    stayed when that item was removed. A person has one score per label on an
    item, so of several only the newest goes on it, and none where the item
    has one: a single clash would leave all of them unattached. ``project_id``
    limits it to scores of that tracer project (or of none), for a trace or
    span id that has a copy in several. ``annotator_id`` limits attachment to
    that annotator's unlinked scores (e.g. before upserting their answer).
    """
    from model_hub.models.score import Score

    fk_field = get_fk_field_name(item.source_type)
    of_labels = Score.no_workspace_objects.filter(
        source_type=item.source_type,
        **{f"{fk_field}_id": getattr(item, f"{fk_field}_id")},
        label_id__in=label_ids,
        organization_id=item.organization_id,
        deleted=False,
    )
    unlinked = of_labels.filter(queue_item__isnull=True)
    if project_id:
        unlinked = unlinked.filter(
            Q(tracer_project_id=project_id) | Q(tracer_project_id__isnull=True)
        )
    if annotator_id is not None:
        unlinked = unlinked.filter(annotator_id=annotator_id)
    rows = list(
        unlinked.order_by("-updated_at", "-id").values_list(
            "pk", "label_id", "annotator_id"
        )
    )
    if not rows:
        return
    taken = set(
        of_labels.filter(queue_item=item).values_list("label_id", "annotator_id")
    )
    fitting = []
    for pk, label_id, annotator_id in rows:
        if annotator_id is not None:
            if (label_id, annotator_id) in taken:
                continue
            taken.add((label_id, annotator_id))
        fitting.append(pk)
    unlinked.filter(pk__in=fitting).update(queue_item=item)


def resolve_source_object(
    source_type,
    source_id,
    organization=None,
    workspace=None,
    project_id=None,
    *,
    caller=None,
):
    """Look up a source object by type and ID.

    Tracer sources (trace / observation_span / trace_session) live only in
    ClickHouse — the tracer app is CH-native — so they resolve straight from CH and
    come back duck-typed (``.id`` / ``.project_id``); the CH resolver tenant-scopes
    them against the PG ``Project`` (which is not a tracer table), fail-closed.
    ``project_id`` pins a trace / span id to the project it was opened from.
    ``caller`` names an identity-only caller (see :func:`_resolve_ch_source_object`);
    every other caller reads the source's content strictly.

    Non-tracer source types (dataset_row / call_execution / prototype_run) are
    PG-backed models, verified to belong to *organization* / *workspace* (directly or
    via a related project / dataset). ``None`` on mismatch or absence.
    """
    if source_type in _CH_NATIVE_SOURCE_TYPES:
        return _resolve_ch_source_object(
            source_type,
            source_id,
            organization=organization,
            workspace=workspace,
            project_id=project_id,
            caller=caller,
        )

    model = get_source_model(source_type)
    if not model:
        return None

    manager = getattr(model, "no_workspace_objects", model.objects)
    obj = manager.filter(pk=source_id).first()
    if obj is None and source_type == QueueItemSourceType.DATASET_ROW.value:
        aliases = _resolve_dataset_row_aliases(
            [str(source_id)], organization=organization, workspace=workspace
        )
        return aliases.get((source_type, str(source_id)))
    if obj is None:
        return None

    if not _source_passes_tenant_gate(
        obj, source_type, source_id, organization=organization, workspace=workspace
    ):
        return None

    return obj


def _source_passes_tenant_gate(
    obj, source_type, source_id, *, organization=None, workspace=None
):
    """Org + workspace gate for a PG-backed source, shared by the per-item
    (:func:`resolve_source_object`) and bulk (:func:`_resolve_pg_sources_bulk`)
    resolvers so both apply the identical rule. FAIL CLOSED: a missing/mismatched org,
    or a workspace that doesn't match (allowing a null source workspace only under a
    default workspace), denies. ``None`` org/workspace skips that check (unscoped call)."""
    if organization is not None:
        obj_org = _get_source_organization(obj)
        if obj_org is None or obj_org != organization:
            logger.warning(
                "source_org_mismatch",
                source_type=source_type,
                source_id=str(source_id),
                expected_org=str(organization.pk),
                actual_org=str(obj_org.pk) if obj_org else None,
            )
            return False

    if workspace is not None:
        obj_ws = _get_source_workspace(obj)
        ws_match = obj_ws == workspace or (
            obj_ws is None and getattr(workspace, "is_default", False)
        )
        if not ws_match:
            logger.warning(
                "source_workspace_mismatch",
                source_type=source_type,
                source_id=str(source_id),
                expected_workspace=str(workspace.pk),
                actual_workspace=str(obj_ws.pk) if obj_ws else None,
            )
            return False

    return True


_MAX_SOURCE_SCOPE_PROJECTS = 4096


class SourceProjectScopeTooLarge(RuntimeError):
    """Raised on strict CH source resolution when a tenant exceeds the project cap."""


class QueueExportSourceUnavailable(RuntimeError):
    """A collector batch failed before queue export could verify its sources."""


def _parse_uuid_or_none(value):
    import uuid

    if isinstance(value, uuid.UUID):
        return value
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _fetch_live_projects_by_id(project_ids):
    parsed = []
    for raw in project_ids:
        uid = _parse_uuid_or_none(raw)
        if uid is not None:
            parsed.append(uid)
    if not parsed:
        return {}
    from tracer.models.project import Project

    projects = Project.no_workspace_objects.filter(
        id__in=parsed, deleted=False
    ).select_related("workspace")
    return {str(project.id): project for project in projects}


def _fetch_workspaces_by_id(items, *, extra_workspace=None):
    workspaces_by_id: dict[object, Any] = {}
    if extra_workspace is not None:
        workspaces_by_id[extra_workspace.pk] = extra_workspace
    missing_ids = {
        ws_id
        for item in items
        if (ws_id := getattr(item, "workspace_id", None)) is not None
        and ws_id not in workspaces_by_id
    }
    if missing_ids:
        from accounts.models.workspace import Workspace

        for ws in Workspace.no_workspace_objects.filter(
            id__in=missing_ids, deleted=False
        ):
            workspaces_by_id[ws.pk] = ws
    return workspaces_by_id


def project_accessible_in_scope(project, *, organization_id=None, workspace=None):
    """Return True iff *project* is live and accessible in the tenant scope."""
    if project is None or getattr(project, "deleted", False):
        return False
    if organization_id is None:
        return False
    org_id_str = str(organization_id)
    if str(getattr(project, "organization_id", "")) != org_id_str:
        return False
    if workspace is not None:
        workspace_org_id = getattr(workspace, "organization_id", None)
        if workspace_org_id is not None and str(workspace_org_id) != org_id_str:
            return False
        proj_ws_id = getattr(project, "workspace_id", None)
        if proj_ws_id == getattr(workspace, "pk", None):
            return True
        if getattr(workspace, "is_default", False):
            if proj_ws_id is None:
                return True
            proj_ws = getattr(project, "workspace", None)
            if proj_ws is not None and getattr(proj_ws, "is_default", False):
                return True
        return False
    return True


def _item_project_accessible(
    project, item, *, workspaces_by_id, organization=None, workspace=None
):
    """Check *project* against both *item*'s tenant scope and caller scope."""
    if project is None:
        return False
    item_org_id = getattr(item, "organization_id", None)
    item_ws_id = getattr(item, "workspace_id", None)
    if item_org_id is not None:
        item_ws = None
        if item_ws_id is not None:
            item_ws = workspaces_by_id.get(item_ws_id)
            if item_ws is None:
                return False
        if not project_accessible_in_scope(
            project, organization_id=item_org_id, workspace=item_ws
        ):
            return False
    if organization is not None or workspace is not None:
        caller_org_id = (
            organization.pk
            if organization is not None
            else getattr(workspace, "organization_id", None) or item_org_id
        )
        if not project_accessible_in_scope(
            project, organization_id=caller_org_id, workspace=workspace
        ):
            return False
    return True


def _tenant_scoped_project_ids(
    *,
    organization=None,
    workspace=None,
    project_id=None,
    raise_on_too_large=False,
):
    """Projects a CH trace / span id may resolve in, under the same gate as
    :func:`_tenant_scoped_project`: ``[project_id]`` when it passes that gate,
    otherwise every accessible project. FAIL CLOSED: an empty list denies; when
    ``raise_on_too_large`` is set, exceeding the cap raises
    :class:`SourceProjectScopeTooLarge` instead of looking like no source.
    """
    if project_id:
        project = _tenant_scoped_project(
            project_id, organization=organization, workspace=workspace
        )
        return [str(project.id)] if project is not None else []
    project_ids, over_cap = _org_workspace_project_scope(
        organization=organization, workspace=workspace
    )
    if over_cap and raise_on_too_large:
        raise SourceProjectScopeTooLarge(
            f"Organization {organization.pk} exceeds the "
            f"{_MAX_SOURCE_SCOPE_PROJECTS}-project source scope limit."
        )
    return project_ids


def _org_workspace_project_scope(*, organization=None, workspace=None):
    """``(project_ids, over_cap)``: every project of *organization* (narrowed to
    *workspace*) a CH trace / span id may resolve in. More than
    ``_MAX_SOURCE_SCOPE_PROJECTS`` of them gives ``([], True)``, so a caller can
    tell that case from an org or workspace with no projects. FAIL CLOSED: an
    empty list denies.
    """
    if organization is None:
        return [], False
    from tracer.models.project import Project

    projects = Project.no_workspace_objects.filter(
        organization=organization, deleted=False
    )
    if workspace is not None:
        workspace_org_id = getattr(workspace, "organization_id", None)
        org_id_str = str(organization.pk)
        if workspace_org_id is not None and str(workspace_org_id) != org_id_str:
            return [], False
        workspace_q = Q(workspace=workspace)
        if getattr(workspace, "is_default", False):
            workspace_q |= Q(workspace__isnull=True) | Q(
                workspace__is_default=True,
                workspace__organization=organization,
            )
        projects = projects.filter(workspace_q)
    project_ids = [
        str(value)
        for value in projects.values_list("id", flat=True)[
            : _MAX_SOURCE_SCOPE_PROJECTS + 1
        ]
    ]
    if len(project_ids) > _MAX_SOURCE_SCOPE_PROJECTS:
        logger.warning("ch_source_scope_too_large", organization=str(organization.pk))
        return [], True
    return project_ids, False


def span_note_author_in_org(organization_id):
    """``Exists`` filter for a ``SpanNotes`` queryset: the note's author
    (``created_by_user``) is treated as a member of *organization_id*, now
    or in the past.

    *organization_id* is an id or an ``OuterRef`` on the notes queryset. A
    membership row counts if it is not deleted and there is positive evidence
    that the author belonged: the membership is active, or the organization
    is the author's own organization, or the author accepted an invite to it
    (an accepted, not deleted invite whose ``accepted_by`` is the author). An
    inactive membership with none of these, such as one written by an invite
    the author never accepted, does not count. A member who accepted and was
    later removed or deactivated keeps an inactive row next to the accepted
    invite, so their notes still count.

    Known gaps:

    - A membership written before invites existed, for an account whose own
      organization is elsewhere and that is no longer active, has no accepted
      invite and does not count (fail closed).
    - An older invite flow wrote the membership as active at once for an
      account active in another organization, and cancelling the invite did
      not delete it. Such a row counts as a member; no field tells it apart.
      A data check is tracked separately.
    - An author who is a member of both organizations has their notes on a
      shared span id listed in both, since a span note has no organization
      column. Tracked separately.
    """
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership

    # Positive evidence only: a live invite to this organization that this
    # account accepted. Anything else fails closed.
    accepted_invite = OrganizationInvite._base_manager.filter(
        organization_id=OuterRef("organization_id"),
        accepted_by_id=OuterRef("user_id"),
        status=InviteStatus.ACCEPTED,
        deleted=False,
    )
    return Exists(
        OrganizationMembership.objects.filter(
            Q(is_active=True)
            | Q(user__organization_id=F("organization_id"))
            | Q(Exists(accepted_invite)),
            user=OuterRef("created_by_user"),
            organization_id=organization_id,
        )
    )


def pinned_source_project_ids(
    source_type, project_id, *, organization=None, workspace=None
):
    """Projects a read of a trace / span is pinned to, or ``None`` for no pin.

    A trace / span id can exist in several projects; a detail drawer pins its
    reads to the copy it shows with ``project_id``, under the gate the score
    write applies (:func:`_tenant_scoped_project_ids`). A pin that fails the
    gate yields ``[]``: the caller answers like a source with nothing on it.
    Session ids are derived from their project and other sources have no tracer
    project, so only traces / spans pin.
    """
    if not project_id or source_type not in (
        QueueItemSourceType.OBSERVATION_SPAN.value,
        QueueItemSourceType.TRACE.value,
    ):
        return None
    return _tenant_scoped_project_ids(
        organization=organization, workspace=workspace, project_id=project_id
    )


def source_read_project_ids(pinned_project_ids, *, organization=None, workspace=None):
    """Projects a ClickHouse read of a bare trace / span id looks in.

    The pin when there is one, else every project the caller can reach: another
    tenant can hold a copy of the same id, and an unscoped read may answer with
    that copy only. ``None`` (no limit) when the caller can reach more than
    ``_MAX_SOURCE_SCOPE_PROJECTS``; callers compare the project they get back.
    """
    if pinned_project_ids is not None:
        return pinned_project_ids
    project_ids, over_cap = _org_workspace_project_scope(
        organization=organization, workspace=workspace
    )
    return None if over_cap else project_ids


def _tenant_scoped_project(project_id, *, organization=None, workspace=None):
    """Tenant gate for CH-resolved collector sources: return the PG ``Project`` for
    *project_id* iff accessible to the org/workspace, else ``None``. ``organization``
    is required (a CH source has no tenant of its own — the org distinguishes a
    same-org null-workspace project from a foreign one). FAIL CLOSED: missing
    project_id / missing organization / org or workspace mismatch all deny.
    """
    if not project_id or organization is None:
        return None
    uid = _parse_uuid_or_none(project_id)
    if uid is None:
        return None
    from tracer.models.project import Project

    project = (
        Project.no_workspace_objects.filter(
            id=uid, organization=organization, deleted=False
        )
        .select_related("workspace")
        .first()
    )
    if not project_accessible_in_scope(
        project, organization_id=organization.pk, workspace=workspace
    ):
        return None
    return project


class _CHTraceSource:
    """Duck-typed collector trace for annotation resolution (no PG ``Trace`` row).

    Exposes the soft id the add path stores (``.id`` / ``.pk`` = trace_id), the
    ``.project_id``, and the resolved ``.root_span`` (:class:`CHSpan`). Mirrors how a
    collector observation_span is duck-typed as a bare CHSpan. The in-progress guard
    reads the status and times of ``.root_span`` (finished = addable) — the trace
    already resolved from its CH root, so no extra read is needed.
    """

    def __init__(self, trace_id, root_span):
        self.id = str(trace_id)
        self.pk = str(trace_id)
        self.root_span = root_span
        self.project_id = str(getattr(root_span, "project_id", "") or "") or None


def _resolve_ch_source_object(
    source_type,
    source_id,
    *,
    organization=None,
    workspace=None,
    project_id=None,
    caller=None,
):
    """CH fallback for :func:`resolve_source_object` (collector data, no PG row).
    Returns a duck-typed CH object (``.id`` / ``.project_id``) or ``None``, tenant-
    verified against the PG ``Project`` (a source outside the caller's scope is
    ``None``).

    A ClickHouse read error is logged and resolves to ``None``, the answer for a
    missing source: the caller falls back (the score locators read Postgres) or
    reports the source as not found. A read with no tenant scope
    (``UnscopedSpanReadError``, a bug) is raised instead.

    A trace / span id can exist in several projects (replays, re-imports, a shared
    provider account). The read is restricted to the caller's projects — or to
    ``project_id`` when the caller pins one — and the newest copy wins, as in the
    trace-detail read, so a score never lands on another tenant's or an arbitrary
    copy.
    """
    if source_type in (
        QueueItemSourceType.OBSERVATION_SPAN.value,
        QueueItemSourceType.TRACE.value,
    ):
        project_ids = _tenant_scoped_project_ids(
            organization=organization, workspace=workspace, project_id=project_id
        )
        if not project_ids:
            return None

    if source_type == QueueItemSourceType.OBSERVATION_SPAN.value:
        from tracer.services.clickhouse.v2 import get_reader
        from tracer.services.clickhouse.v2.span_reader import UnscopedSpanReadError

        try:
            with get_reader() as reader:
                span = reader.get(str(source_id), project_ids=project_ids)
        except UnscopedSpanReadError:
            raise  # a missing tenant scope is a bug, never a missing span
        except Exception as exc:  # narrow: any CH read failure → deny
            logger.warning(
                "ch_source_resolve_error",
                source_type=source_type,
                source_id=str(source_id),
                error=str(exc),
            )
            return None
        if span is None:
            return None
        if (
            _tenant_scoped_project(
                getattr(span, "project_id", None),
                organization=organization,
                workspace=workspace,
            )
            is None
        ):
            logger.warning(
                "ch_source_tenant_denied",
                source_type=source_type,
                source_id=str(source_id),
            )
            return None
        return span

    if source_type == QueueItemSourceType.TRACE_SESSION.value:
        return _resolve_ch_trace_session(
            source_id, organization=organization, workspace=workspace
        )

    if source_type == QueueItemSourceType.TRACE.value:
        # Collector trace (no PG row): resolve its root span from CH for the
        # project_id, tenant-gate, and duck-type the trace so the add path
        # stores the soft trace_id. The item is annotated at this root span.
        root_span = _ch_root_span_for_trace(source_id, project_ids=project_ids)
        if root_span is None:
            return None
        if (
            _tenant_scoped_project(
                getattr(root_span, "project_id", None),
                organization=organization,
                workspace=workspace,
            )
            is None
        ):
            logger.warning(
                "ch_source_tenant_denied",
                source_type=source_type,
                source_id=str(source_id),
            )
            return None
        return _CHTraceSource(source_id, root_span)

    # other source types are not CH-resolvable in this wave.
    return None


def _resolve_ch_trace_session(source_id, *, organization=None, workspace=None):
    """CH fallback for a collector ``trace_session`` (no PG row): existence +
    project_id from the CH reader, tenant-verified against PG. Returns a duck-typed
    object (``.id`` / ``.project_id`` / ``.name``) or ``None`` (fail closed).

    The read is scoped to the organization's live projects, a superset of what
    :func:`_tenant_scoped_project` admits (that gate also requires the project
    to be in *organization* and not deleted), so it prunes on the
    ``trace_sessions`` sort-key prefix without changing which sessions resolve.
    Without an organization, or with no live project in it, the gate admits
    nothing; an empty scope would instead mean an unscoped read."""
    from tracer.models.project import Project
    from tracer.services.clickhouse.v2.trace_session_dict_reader import (
        resolve_session_fields,
    )

    if organization is None:
        return None
    org_project_ids = [
        str(value)
        for value in Project.no_workspace_objects.filter(
            organization=organization, deleted=False
        ).values_list("id", flat=True)
    ]
    if not org_project_ids:
        return None
    try:
        fields = resolve_session_fields(
            [str(source_id)], project_ids=org_project_ids
        ).get(str(source_id))
    except Exception as exc:  # narrow: CH read failure → deny
        logger.warning(
            "ch_session_resolve_error",
            source_id=str(source_id),
            error=str(exc),
        )
        return None
    if not fields:
        return None
    project_id = fields.get("project_id")
    if (
        _tenant_scoped_project(
            project_id, organization=organization, workspace=workspace
        )
        is None
    ):
        logger.warning("ch_session_tenant_denied", source_id=str(source_id))
        return None
    return _CHTraceSessionSource(
        id=str(source_id),
        project_id=str(project_id) if project_id else None,
        name=fields.get("display_name") or fields.get("external_session_id") or "",
        first_seen=fields.get("first_seen"),
    )


def _queue_item_source_project_ids(
    item, *, organization=None, workspace=None, raise_on_too_large=False
):
    """Projects a queue item's CH trace / span may render from: the item's own
    project when it was recorded at add time and is still accessible in scope,
    else every project of the item's org / workspace (the add path's scope),
    where the newest copy wins. A trace / span id can exist in several projects
    and organizations, so a render read by bare id would show an arbitrary
    tenant's copy. FAIL CLOSED: ``[]`` renders the ``deleted`` sentinel."""
    if item is None:
        return []
    item_org = (
        getattr(item, "organization", None)
        if getattr(item, "organization_id", None)
        else None
    )
    item_ws = (
        getattr(item, "workspace", None)
        if getattr(item, "workspace_id", None)
        else None
    )
    if item.project_id:
        if item_org is None and organization is None and workspace is None:
            if raise_on_too_large:
                return []
            live = _fetch_live_projects_by_id([item.project_id])
            return [str(item.project_id)] if str(item.project_id) in live else []
        project = None
        if item_org is not None:
            project = _tenant_scoped_project(
                item.project_id, organization=item_org, workspace=item_ws
            )
            if project is None:
                return []
        if organization is not None or workspace is not None:
            caller_org = organization or item_org
            if caller_org is None:
                return []
            if project is None:
                project = _tenant_scoped_project(
                    item.project_id,
                    organization=caller_org,
                    workspace=workspace,
                )
                if project is None:
                    return []
            elif not project_accessible_in_scope(
                project,
                organization_id=caller_org.pk,
                workspace=workspace,
            ):
                return []
        return [str(project.id)] if project is not None else []
    if (
        organization is not None
        and item_org is not None
        and str(organization.pk) != str(item_org.pk)
    ):
        return []
    scope_org = organization or item_org
    scope_ws = workspace if workspace is not None else item_ws
    if (
        workspace is not None
        and item_ws is not None
        and workspace.pk != item_ws.pk
        and not (
            getattr(workspace, "is_default", False)
            and getattr(item_ws, "is_default", False)
        )
    ):
        return []
    return _tenant_scoped_project_ids(
        organization=scope_org,
        workspace=scope_ws,
        raise_on_too_large=raise_on_too_large,
    )


def _ch_span_for_item(span_id, *, project_ids=None):
    """Best-effort CH point-read for a render path (preview/content). Returns the
    :class:`CHSpan` or ``None`` (genuinely-gone span OR CH error). FAIL OPEN on the
    render (None → ``deleted`` sentinel) but logs.

    ``project_ids`` restricts the read to those projects; the newest copy wins."""
    if not span_id:
        return None
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.span_reader import UnscopedSpanReadError

    try:
        with get_reader() as reader:
            return reader.get(str(span_id), project_ids=project_ids)
    except UnscopedSpanReadError:
        raise  # a missing tenant scope is a bug, never a missing span
    except Exception as exc:
        logger.warning("ch_span_render_error", span_id=str(span_id), error=str(exc))
        return None


def _pick_conversation_root(root_spans):
    """From a trace's parentless (root) spans, prefer the conversation root, else
    the first. Shared by the per-item (:func:`_ch_root_span_for_trace`) and batched
    (:func:`_batch_ch_trace_roots`) CH trace reads so both pick identically."""
    if not root_spans:
        return None
    for span in root_spans:
        if getattr(span, "observation_type", None) == "conversation":
            return span
    return root_spans[0]


def _ch_root_span_for_trace(trace_id, *, project_ids=None):
    """Best-effort CH read of a trace's root span (resolve/render path).

    Reads ONLY the parentless (root) spans, LEAN, via ``roots_by_trace_ids``: a
    voice conversation root carries its whole raw log in the heavy columns, and a
    full ``list_by_trace`` here is the exact TH-6442 code-241 OOM shape on the
    shared cluster — this runs on every trace resolution. Prefers the conversation
    root, else the first parentless span; a trace with no parentless span in CH
    resolves to ``None`` (fail closed — never a full scan to find one root). FAIL
    OPEN on CH error — logs, never raises into the page.

    ``project_ids`` restricts the read to those projects and takes the roots of
    the one holding the newest copy of the trace (see ``newest_trace_project``)."""
    if not trace_id:
        return None
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.span_reader import UnscopedSpanReadError

    try:
        with get_reader() as reader:
            project_id = None
            if project_ids is not None:
                project_id = (
                    project_ids[0]
                    if len(project_ids) == 1
                    else reader.newest_trace_project(str(trace_id), project_ids)
                )
                if project_id is None:
                    return None
            roots = reader.roots_by_trace_ids(
                [str(trace_id)],
                include_heavy=False,
                dedup_via_limit_by=True,  # see _batch_ch_trace_roots (TH-7226)
                project_id=project_id,
            )
    except UnscopedSpanReadError:
        raise  # a missing tenant scope is a bug, never a missing span
    except Exception as exc:
        logger.warning("ch_trace_render_error", trace_id=str(trace_id), error=str(exc))
        return None
    return _pick_conversation_root(roots)


def _ch_session_fields_for_item(session_id):
    """Best-effort CH read of a session's identity fields for a render path.
    Returns the fields dict or ``None`` (missing session OR CH error). FAIL OPEN on
    the render but logs."""
    if not session_id:
        return None
    from tracer.services.clickhouse.v2.trace_session_dict_reader import (
        resolve_session_fields,
    )

    try:
        return resolve_session_fields([str(session_id)]).get(str(session_id))
    except Exception as exc:
        logger.warning(
            "ch_session_render_error", session_id=str(session_id), error=str(exc)
        )
        return None


def _ch_batch_read_failed(
    exc: Exception, *, raise_on_error: bool, source_type: str, count: int, caller: str
) -> None:
    """Handle a failed :class:`CollectorSourceCache` batch read from inside its
    ``except`` block: re-raise it on a write path (``raise_on_error``), else log
    ``ch_bulk_resolve_failed`` with the traceback so the caller can FAIL OPEN.
    Any failed read on the strict export path raises
    ``QueueExportSourceUnavailable``."""
    if raise_on_error:
        if caller == "export":
            raise QueueExportSourceUnavailable(source_type) from exc
        raise exc  # the write fails; its request boundary logs it once
    logger.warning(
        "ch_bulk_resolve_failed",
        source_type=source_type,
        count=count,
        error_type=type(exc).__name__,
        caller=caller,
        exc_info=True,
    )


def _batch_ch_spans(
    span_ids,
    *,
    project_id=None,
    include_heavy=True,
    caller="render",
    reject_ambiguous_ids=False,
    raise_on_error=False,
):
    """Batch CH point-read for a render path: ``{str(id): CHSpan}`` over *span_ids*
    in one query. CH error → ``{}`` (FAIL OPEN — the per-item collector branch then
    renders the ``deleted`` sentinel, same as a single-read miss), or re-raised with
    ``raise_on_error`` (a write path, where a miss would drop data). Backs
    :class:`CollectorSourceCache` so list/export pages do one CH read, not one per item.
    ``project_id`` (optional) scopes the read to one tenant on the ``spans`` PK prefix;
    omit for prior behavior — see :func:`_batch_ch_trace_roots` on why not ``org_id``.
    ``include_heavy`` defaults True (the render path needs the preview/content columns);
    the add path passes ``False`` to read only the identity/status columns it gates and
    stamps on, so a large scoped add stays a sub-second point read, not a heavy scan.
    ``reject_ambiguous_ids`` omits any bare id that resolves to more than one physical
    span; the enumerated add path enables it because QueueItem cannot store the full
    physical identity tuple."""
    if not span_ids:
        return {}
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.span_reader import UnscopedSpanReadError

    try:
        with get_reader() as reader:
            spans = reader.list_by_ids(
                [str(s) for s in span_ids],
                project_id=project_id,
                include_heavy=include_heavy,
                dedup_via_limit_by=True,  # see _batch_ch_trace_roots (TH-7226)
            )
    except UnscopedSpanReadError:
        raise  # a missing tenant scope is a bug, never a missing span
    except Exception as exc:
        _ch_batch_read_failed(
            exc,
            raise_on_error=raise_on_error,
            source_type="span",
            count=len(span_ids),
            caller=caller,
        )
        return {}
    if not reject_ambiguous_ids:
        return {str(span.id): span for span in spans}

    # QueueItem's existing API/storage contract accepts only a bare span id,
    # while ClickHouse's physical span identity is (trace_id, id, start_time).
    # Never let a dict overwrite silently choose one physical row when the OTel
    # span id was reused in another trace. Omitting the ambiguous id makes the
    # add-items response report it as unresolved instead of adding the wrong row.
    resolved = {}
    ambiguous_ids = set()
    for span in spans:
        span_id = str(span.id)
        if span_id in ambiguous_ids:
            continue
        if span_id in resolved:
            resolved.pop(span_id, None)
            ambiguous_ids.add(span_id)
            continue
        resolved[span_id] = span

    if ambiguous_ids:
        logger.warning(
            "annotation_queue_ambiguous_span_identity",
            count=len(ambiguous_ids),
            caller=caller,
        )
    return resolved


# Chunk the trace-id IN-list so one batch can't grow unbounded; a queue's selection
# reaches 10k items. The read itself is LEAN (see below), so peak memory is bounded
# by row count, not by the fat voice columns.
_CH_TRACE_ID_BATCH = 500


def _batch_ch_trace_roots(
    trace_ids,
    *,
    project_id=None,
    caller="render",
    raise_on_error=False,
    deadline=None,
):
    """Batch CH read of each trace's root span for a render/availability path:
    ``{str(trace_id): CHSpan}`` over *trace_ids* (chunked, LEAN).

    Reads the parentless (root) spans LEAN — input / output / metadata /
    span_attributes stay real; the heavy ``resource_attributes`` and ``events`` come
    back empty. That is a deliberate trade against ClickHouse OOM: those columns
    carry the voice raw_log on the CONVERSATION ROOT, and a batched heavy read of
    many roots is exactly the code-241 shape on the shared cluster. ``project_id``
    (optional) scopes the read to one tenant on the non-null PK-prefix column — do
    NOT scope by ``org_id`` here: a collector span row may carry a NULL ``org_id``
    (``ObservationSpan.org_id`` is nullable and copied verbatim in the backfill), so
    an org filter would silently drop those roots and read them as "no root". When
    *project_id* is omitted the ``trace_ids`` are already tenant-scoped by the caller.
    CH error → ``{}`` (FAIL OPEN — the per-item branch then does its own point-read
    or renders the ``deleted`` sentinel), or re-raised with ``raise_on_error``.
    No chunk starts after ``deadline`` (optional); running out is a read error too.
    Backs :class:`CollectorSourceCache` so a list page over CH traces does one read
    per chunk, not one per item."""
    if not trace_ids:
        return {}
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.span_reader import UnscopedSpanReadError

    ids = [str(t) for t in trace_ids]
    roots_by_trace: dict[str, list] = {}
    try:
        with get_reader() as reader:
            for start in range(0, len(ids), _CH_TRACE_ID_BATCH):
                if deadline is not None:
                    deadline.remaining_ms(floor_ms=1)
                chunk = ids[start : start + _CH_TRACE_ID_BATCH]
                for span in reader.roots_by_trace_ids(
                    chunk,
                    include_heavy=False,
                    project_id=project_id,
                    # Dedup without FINAL: 25-id page 179ms/221MiB -> 50ms/40MiB
                    # on dev, 500-id export chunk 2,358ms/3.4GiB -> 123ms/67MiB,
                    # same rows. The memory is what 504s an export (TH-7226).
                    dedup_via_limit_by=True,
                ):
                    roots_by_trace.setdefault(str(span.trace_id), []).append(span)
    except UnscopedSpanReadError:
        raise  # a missing tenant scope is a bug, never a missing span
    except Exception as exc:
        _ch_batch_read_failed(
            exc,
            raise_on_error=raise_on_error,
            source_type="trace",
            count=len(ids),
            caller=caller,
        )
        return {}
    return {
        trace_id: _pick_conversation_root(spans)
        for trace_id, spans in roots_by_trace.items()
    }


def _batch_ch_session_fields(
    session_ids, *, project_id=None, caller="render", raise_on_error=False
):
    """Batch CH read of session identity fields: ``{str(id): fields}`` in one query.
    CH error → ``{}`` (FAIL OPEN), or re-raised with ``raise_on_error``. Companion
    to :func:`_batch_ch_spans`. ``project_id`` (optional) scopes the read to one
    tenant on the ``trace_sessions`` PK prefix."""
    if not session_ids:
        return {}
    from tracer.services.clickhouse.v2.trace_session_dict_reader import (
        resolve_session_fields,
    )

    try:
        return (
            resolve_session_fields([str(s) for s in session_ids], project_id=project_id)
            or {}
        )
    except Exception as exc:
        _ch_batch_read_failed(
            exc,
            raise_on_error=raise_on_error,
            source_type="session",
            count=len(session_ids),
            caller=caller,
        )
        return {}


def _newest_ch_source_projects(
    span_ids,
    trace_ids,
    *,
    item,
    caller="render",
    raise_on_error=False,
    organization=None,
    workspace=None,
    raise_on_scope_too_large=None,
):
    """``({span_id: project_id}, {trace_id: project_id})`` for queue items added
    before their project was recorded: the project holding each id's newest copy
    among *item*'s tenant projects (:func:`_queue_item_source_project_ids`), read
    LEAN and chunked like :func:`_batch_ch_trace_roots`. An id with no copy in
    scope is absent. CH error → ``({}, {})`` (FAIL OPEN on the render: the items
    show the ``deleted`` sentinel, never another tenant's copy), or re-raised with
    ``raise_on_error``."""
    if not span_ids and not trace_ids:
        return {}, {}
    strict_scope = (
        raise_on_error if raise_on_scope_too_large is None else raise_on_scope_too_large
    )
    if organization is None and workspace is None and not strict_scope:
        project_ids = _queue_item_source_project_ids(item)
    else:
        project_ids = _queue_item_source_project_ids(
            item,
            organization=organization,
            workspace=workspace,
            raise_on_too_large=strict_scope,
        )
    if not project_ids:
        return {}, {}
    from tracer.services.clickhouse.v2 import get_reader

    span_projects, trace_projects = {}, {}
    span_ids, trace_ids = list(span_ids), list(trace_ids)
    try:
        with get_reader() as reader:
            for start in range(0, len(span_ids), _CH_TRACE_ID_BATCH):
                span_projects.update(
                    reader.newest_span_projects(
                        span_ids[start : start + _CH_TRACE_ID_BATCH], project_ids
                    )
                )
            for start in range(0, len(trace_ids), _CH_TRACE_ID_BATCH):
                trace_projects.update(
                    reader.newest_trace_projects(
                        trace_ids[start : start + _CH_TRACE_ID_BATCH], project_ids
                    )
                )
    except Exception as exc:
        _ch_batch_read_failed(
            exc,
            raise_on_error=raise_on_error,
            source_type="project",
            count=len(span_ids) + len(trace_ids),
            caller=caller,
        )
        return {}, {}
    return span_projects, trace_projects


class CollectorSourceCache:
    """Page-scoped batch cache of CH-resolved sources (trace / span / session).

    ``resolve_source_preview`` / ``resolve_source_content`` run once per item; tracer
    sources (trace / observation_span / trace_session) are read CH-only, so each call
    would otherwise do its own CH point-read — an N+1 against ClickHouse on every
    list/export page (CH has no ORM prefetch). Build one cache per page with
    :meth:`for_items` and pass it as ``ch_cache=`` so the page does a single CH read
    per kind. A cache miss returns ``None`` → ``deleted`` sentinel, matching the
    single-read fail-open. A write path builds it with ``raise_on_error=True`` so a
    CH error raises instead of reading as a miss.
    """

    __slots__ = ("_spans", "_sessions", "_trace_roots")

    def __init__(self, *, spans=None, sessions=None, trace_roots=None):
        self._spans = spans or {}
        self._sessions = sessions or {}
        self._trace_roots = trace_roots or {}

    @classmethod
    def for_items(
        cls,
        items,
        *,
        caller="render",
        raise_on_error=False,
        organization=None,
        workspace=None,
        raise_on_scope_too_large=None,
    ):
        """Collect the tracer source ids across *items* and batch-resolve each kind
        from CH. Traces resolve to their root span (LEAN), spans and sessions by soft id.

        Reads are grouped by the item's denormalized ``project_id`` (rechecked against
        live project access) and scoped to it, so each read prunes the ``spans`` PK
        prefix to one tenant instead of scanning the whole multi-tenant table. A page's
        items can legitimately span projects (add-items only tenant-scopes the source),
        so a single queue-wide scope would drop off-project items and render them
        ``deleted`` — hence per-item project. A trace / span item whose ``project_id``
        is NULL (added before it was recorded) joins the group of the project holding
        the newest copy of its id in the item's org / workspace (one lean read per
        kind): a trace / span id can exist in several organizations, and an unscoped
        read renders whichever copy it meets. Session items keep the unscoped NULL group
        (a session id is derived from its project) and verify the resolved session's
        project against live tenant scope. Empty id-sets short-circuit.

        ``raise_on_error`` re-raises a CH error from any of these reads (a write
        path); by default the failed kind resolves empty (FAIL OPEN)."""
        item_list = single_source_items(items)
        if not item_list:
            return cls()

        strict_scope = (
            raise_on_error
            if raise_on_scope_too_large is None
            else raise_on_scope_too_large
        )

        def _needs_scope_check(item):
            return (
                organization is not None
                or workspace is not None
                or getattr(item, "organization_id", None) is not None
                or strict_scope
            )

        live_projects: dict[str, Any] = {}
        uncached_pinned_ids: set[str] = set()
        for item in item_list:
            pid = getattr(item, "project_id", None)
            if not pid or not _needs_scope_check(item):
                continue
            pid_str = str(pid)
            if pid_str in live_projects:
                continue
            fields_cache = getattr(getattr(item, "_state", None), "fields_cache", None)
            if isinstance(fields_cache, dict) and "project" in fields_cache:
                cached = fields_cache["project"]
                if cached is not None and not getattr(cached, "deleted", False):
                    live_projects[pid_str] = cached
            else:
                uncached_pinned_ids.add(pid_str)
        missing_pinned_ids = uncached_pinned_ids - set(live_projects)
        if missing_pinned_ids:
            live_projects.update(_fetch_live_projects_by_id(missing_pinned_ids))
        scoped_items = [
            item
            for item in item_list
            if (
                getattr(item, "project_id", None)
                or getattr(item, "source_type", None)
                == QueueItemSourceType.TRACE_SESSION.value
            )
            and _needs_scope_check(item)
        ]
        workspaces_by_id = (
            _fetch_workspaces_by_id(scoped_items, extra_workspace=workspace)
            if scoped_items
            else {}
        )

        def _buckets(groups, key):
            return groups.setdefault(
                key, {"spans": set(), "sessions": set(), "traces": set()}
            )

        # project_id (str, or None for pre-denorm sessions) -> per-kind soft-id sets
        by_project: dict[object, dict] = {}
        # (organization_id, workspace_id) -> soft-id sets of pre-denorm trace / span
        # items, plus one item of the group to read the org / workspace from
        unattributed: dict[tuple, dict] = {}
        unattributed_session_items: dict[str, list[Any]] = {}
        for item in item_list:
            source_type = getattr(item, "source_type", None)
            pid = getattr(item, "project_id", None)
            if pid:
                if _needs_scope_check(item) and not _item_project_accessible(
                    live_projects.get(str(pid)),
                    item,
                    workspaces_by_id=workspaces_by_id,
                    organization=organization,
                    workspace=workspace,
                ):
                    continue
                buckets = _buckets(by_project, str(pid))
            elif source_type == QueueItemSourceType.TRACE_SESSION.value:
                buckets = _buckets(by_project, None)
                if item.trace_session_id and _needs_scope_check(item):
                    unattributed_session_items.setdefault(
                        str(item.trace_session_id), []
                    ).append(item)
            else:
                buckets = _buckets(
                    unattributed,
                    (item.organization_id, getattr(item, "workspace_id", None)),
                )
                buckets.setdefault("item", item)
            if (
                source_type == QueueItemSourceType.OBSERVATION_SPAN.value
                and item.observation_span_id
            ):
                buckets["spans"].add(str(item.observation_span_id))
            elif (
                source_type == QueueItemSourceType.TRACE_SESSION.value
                and item.trace_session_id
            ):
                buckets["sessions"].add(str(item.trace_session_id))
            elif source_type == QueueItemSourceType.TRACE.value and item.trace_id:
                buckets["traces"].add(str(item.trace_id))

        for buckets in unattributed.values():
            span_projects, trace_projects = _newest_ch_source_projects(
                buckets["spans"],
                buckets["traces"],
                item=buckets["item"],
                caller=caller,
                raise_on_error=raise_on_error,
                organization=organization,
                workspace=workspace,
                raise_on_scope_too_large=strict_scope,
            )
            for span_id, pid in span_projects.items():
                _buckets(by_project, pid)["spans"].add(span_id)
            for trace_id, pid in trace_projects.items():
                _buckets(by_project, pid)["traces"].add(trace_id)

        # One queue holds a source id once, so the per-group results never collide
        # on merge. NULL-project group (project_id=None) holds sessions only.
        spans, sessions, trace_roots = {}, {}, {}
        strict = {"caller": caller, "raise_on_error": raise_on_error}
        for pid, buckets in by_project.items():
            spans.update(_batch_ch_spans(buckets["spans"], project_id=pid, **strict))
            raw_sessions = _batch_ch_session_fields(
                buckets["sessions"], project_id=pid, **strict
            )
            if pid is None and raw_sessions and unattributed_session_items:
                session_projects = _fetch_live_projects_by_id(
                    {
                        fields.get("project_id")
                        for fields in raw_sessions.values()
                        if isinstance(fields, dict) and fields.get("project_id")
                    }
                )
                for sid, fields in raw_sessions.items():
                    requesting = unattributed_session_items.get(str(sid))
                    if not requesting:
                        sessions[sid] = fields
                        continue
                    sess_pid = (
                        fields.get("project_id") if isinstance(fields, dict) else None
                    )
                    sess_project = (
                        session_projects.get(str(sess_pid)) if sess_pid else None
                    )
                    if all(
                        _item_project_accessible(
                            sess_project,
                            req_item,
                            workspaces_by_id=workspaces_by_id,
                            organization=organization,
                            workspace=workspace,
                        )
                        for req_item in requesting
                    ):
                        sessions[sid] = fields
            else:
                sessions.update(raw_sessions)
            trace_roots.update(
                _batch_ch_trace_roots(buckets["traces"], project_id=pid, **strict)
            )
        return cls(spans=spans, sessions=sessions, trace_roots=trace_roots)

    def span(self, span_id):
        return self._spans.get(str(span_id)) if span_id else None

    def trace_root(self, trace_id):
        return self._trace_roots.get(str(trace_id)) if trace_id else None

    def session_fields(self, session_id):
        return self._sessions.get(str(session_id)) if session_id else None


def dataset_row_matches_item_scope(item, row) -> bool:
    """Whether *row*'s dataset belongs to *item*'s organization and workspace."""
    try:
        dataset = getattr(row, "dataset", None)
    except ObjectDoesNotExist:
        return False
    if dataset is None:
        return False

    item_org_id = getattr(item, "organization_id", None)
    dataset_org_id = getattr(dataset, "organization_id", None)
    if dataset_org_id is None:
        dataset_org = getattr(dataset, "organization", None)
        dataset_org_id = getattr(dataset_org, "pk", None)
    if (
        item_org_id is None
        or dataset_org_id is None
        or str(dataset_org_id) != str(item_org_id)
    ):
        return False

    item_ws_id = getattr(item, "workspace_id", None)
    item_ws = None
    if item_ws_id is None and getattr(item, "queue_id", None) is not None:
        queue = getattr(item, "queue", None)
        if queue is not None:
            item_ws_id = getattr(queue, "workspace_id", None)
            if item_ws_id is not None:
                item_ws = getattr(queue, "workspace", None)
    if item_ws_id is None:
        return True

    dataset_ws_id = getattr(dataset, "workspace_id", None)
    if dataset_ws_id is None:
        dataset_ws = getattr(dataset, "workspace", None)
        dataset_ws_id = getattr(dataset_ws, "pk", None)
    if dataset_ws_id is not None:
        return str(dataset_ws_id) == str(item_ws_id)

    if item_ws is None:
        item_ws = getattr(item, "workspace", None)
    return bool(getattr(item_ws, "is_default", False))


def dataset_cells_by_row(items):
    """Batch the dataset-row cell read for a render/export page: ``{row_id(str): [Cell]}``.

    The Postgres companion to :class:`CollectorSourceCache`. ``resolve_source_content``
    builds a dataset row's field map from its cells; run once per item that is an
    unbatched ``Cell.objects.filter(row=…)`` — an N+1 across a list/export page. Build
    this map once and pass it as ``cell_cache=`` so the page does a single ``row_id__in``
    read. Every requested row_id is pre-seeded with ``[]``: a row with no cells is a
    cache HIT (no fallback query); a row_id absent from the map was never batched, so
    the caller falls back to its own per-row read (keys are ``str`` throughout to dodge
    the UUID-vs-str lookup mismatch)."""
    row_ids = [
        str(item.dataset_row_id)
        for item in single_source_items(items)
        if getattr(item, "source_type", None) == QueueItemSourceType.DATASET_ROW.value
        and getattr(item, "dataset_row_id", None)
    ]
    if not row_ids:
        return {}
    from model_hub.models.develop_dataset import Cell

    cells_by_row = {row_id: [] for row_id in row_ids}
    for cell in Cell.objects.filter(row_id__in=row_ids).select_related("column"):
        cells_by_row[str(cell.row_id)].append(cell)
    return cells_by_row


class _CHTraceSessionSource:
    """Duck-typed stand-in for a PG ``TraceSession`` resolved from CH. Carries only
    the attributes the annotation scope/store/render path reads off a session
    (``id`` / ``pk`` / ``project_id`` / ``name`` / ``first_seen``); it is NOT a Django
    model and must never be assigned to a relation (the store path uses the soft id).

    ``pk`` mirrors ``id`` for Django-model parity — the score store reads
    ``source_obj.pk`` (same as :class:`CHSpan` and :class:`_CHTraceSource`)."""

    __slots__ = ("id", "pk", "project_id", "name", "first_seen")

    def __init__(self, *, id, project_id, name, first_seen):
        self.id = id
        self.pk = str(id)
        self.project_id = project_id
        self.name = name
        self.first_seen = first_seen


# Above this many CH-native ids resolved without a project to scope by, the add path
# takes the per-item CH fallback (bounded, but slow enough to be worth a log line).
# 25 keeps that fallback's sequential point-reads well under the gateway timeout while
# still flagging an unusually large no-project add: a project-scoped UI add takes the
# batched path and never reaches here, so crossing this is an SDK/API caller.
_CH_BULK_FALLBACK_WARN = 25

# select_related paths that let the PG tenant gate traverse org/workspace off a batched
# fetch without a lazy load per row. Only dataset_row is common on the enumerated add
# path; the rarer kinds keep their multi-hop traversal lazy (small N).
_PG_SOURCE_SELECT_RELATED = {
    QueueItemSourceType.DATASET_ROW.value: ("dataset",),
}


def resolve_source_objects_bulk(
    items_data,
    *,
    project_id=None,
    organization=None,
    workspace=None,
    raise_on_error: bool = False,
    failed_types: set[str] | None = None,
):
    """Batch sibling of :func:`resolve_source_object` for the enumerated add path.

    Returns ``{(source_type, str(source_id)): source_obj}`` for every resolved,
    tenant-verified source in *items_data* (a missing or cross-tenant id is simply
    absent — the caller reports it). One scoped CH read per tracer kind + one ``pk__in``
    fetch per PG kind, replacing the former per-item N+1 (a fresh CH client + point read
    + ``.exists()`` per item, which blew the 30s gateway on large adds).

    The CH-native kinds need *project_id* (the payload's project) to scope the read to
    the ``spans`` PK prefix — an unscoped batch of a few hundred ids scans the whole
    multi-tenant table and times out, so batching without scoping is strictly worse than
    the N+1. The tenant is gated against that project **once** here (fail closed); a
    scoped read then only returns that project's rows, so no per-row project check is
    needed. When *project_id* is absent (or not the caller's), the CH kinds fall back to
    the per-item resolver (bounded — a point read per id). PG kinds resolve regardless.

    When *failed_types* is supplied (and *raise_on_error* is False), a store read
    failure logs ``ch_bulk_resolve_failed`` and records the affected ``source_type``
    in *failed_types* so the caller can distinguish an outage from a missing source."""
    from collections import defaultdict

    ids_by_type: dict[str, list[str]] = defaultdict(list)
    seen: set[tuple[str, str]] = set()
    for item in items_data:
        source_type = item["source_type"]
        source_id = str(item["source_id"])
        if (source_type, source_id) in seen:
            continue
        seen.add((source_type, source_id))
        ids_by_type[source_type].append(source_id)

    ch_scope_ok = (
        project_id is not None
        and _tenant_scoped_project(
            project_id, organization=organization, workspace=workspace
        )
        is not None
    )

    resolved: dict[tuple[str, str], object] = {}
    for source_type, ids in ids_by_type.items():
        if source_type in _CH_NATIVE_SOURCE_TYPES:
            resolved.update(
                _resolve_ch_sources_bulk(
                    source_type,
                    ids,
                    project_id=project_id if ch_scope_ok else None,
                    organization=organization,
                    workspace=workspace,
                    raise_on_error=raise_on_error,
                    failed_types=failed_types,
                )
            )
        else:
            resolved.update(
                _resolve_pg_sources_bulk(
                    source_type,
                    ids,
                    organization=organization,
                    workspace=workspace,
                )
            )
    return resolved


def _resolve_ch_sources_bulk(
    source_type,
    ids,
    *,
    project_id,
    organization,
    workspace,
    raise_on_error: bool = False,
    failed_types: set[str] | None = None,
):
    """Resolve CH-native sources (trace / observation_span / trace_session) for the add
    path → ``{(source_type, str(id)): source_obj}``. With *project_id* (already tenant-
    gated by the caller): one scoped, LEAN batch read — the only shape that stays under
    the gateway timeout at scale. Without it: per-item fallback via
    :func:`resolve_source_object` (bounded — a point read per id, never a full scan).
    When *failed_types* is passed, store read failures still log
    ``ch_bulk_resolve_failed`` and record *source_type* in *failed_types* so callers
    can return a retryable error instead of reporting the sources as not found."""
    if not ids:
        return {}

    from tracer.services.clickhouse.v2.span_reader import UnscopedSpanReadError

    log_source_type = {
        QueueItemSourceType.TRACE.value: "trace",
        QueueItemSourceType.OBSERVATION_SPAN.value: "span",
        QueueItemSourceType.TRACE_SESSION.value: "session",
    }.get(source_type, str(source_type))

    if not project_id:
        if len(ids) > _CH_BULK_FALLBACK_WARN:
            logger.warning(
                "add_items_ch_resolve_unscoped_fallback",
                source_type=source_type,
                count=len(ids),
            )
        resolved = {}
        for source_id in ids:
            try:
                obj = resolve_source_object(
                    source_type,
                    source_id,
                    organization=organization,
                    workspace=workspace,
                )
            except UnscopedSpanReadError:
                raise
            except Exception as exc:
                if raise_on_error:
                    raise
                _ch_batch_read_failed(
                    exc,
                    raise_on_error=False,
                    source_type=log_source_type,
                    count=len(ids),
                    caller="add_items",
                )
                if failed_types is not None:
                    failed_types.add(source_type)
                return {}
            if obj is not None:
                resolved[(source_type, str(source_id))] = obj
        return resolved

    pid = str(project_id)
    strict_read = raise_on_error or failed_types is not None
    try:
        if source_type == QueueItemSourceType.TRACE.value:
            roots = _batch_ch_trace_roots(
                ids,
                project_id=pid,
                caller="add_items",
                raise_on_error=strict_read,
            )
            return {
                (source_type, str(trace_id)): _CHTraceSource(trace_id, root)
                for trace_id, root in roots.items()
                if root is not None
            }
        if source_type == QueueItemSourceType.OBSERVATION_SPAN.value:
            spans = _batch_ch_spans(
                ids,
                project_id=pid,
                include_heavy=False,
                caller="add_items",
                reject_ambiguous_ids=True,
                raise_on_error=strict_read,
            )
            return {
                (source_type, str(span_id)): span for span_id, span in spans.items()
            }
        if source_type == QueueItemSourceType.TRACE_SESSION.value:
            fields_by_id = _batch_ch_session_fields(
                ids,
                project_id=pid,
                caller="add_items",
                raise_on_error=strict_read,
            )
            resolved = {}
            for session_id, fields in fields_by_id.items():
                if not fields:
                    continue
                session_pid = fields.get("project_id")
                resolved[(source_type, str(session_id))] = _CHTraceSessionSource(
                    id=str(session_id),
                    project_id=str(session_pid) if session_pid else None,
                    name=fields.get("display_name")
                    or fields.get("external_session_id")
                    or "",
                    first_seen=fields.get("first_seen"),
                )
            return resolved
    except UnscopedSpanReadError:
        raise
    except Exception as exc:
        if raise_on_error:
            raise
        _ch_batch_read_failed(
            exc,
            raise_on_error=False,
            source_type=log_source_type,
            count=len(ids),
            caller="add_items",
        )
        if failed_types is not None:
            failed_types.add(source_type)
        return {}
    return {}


def _resolve_dataset_row_aliases(missing_ids, *, organization, workspace):
    """Resolve experiment/versioned dataset row identifiers to their tenant-gated ``Row``.

    Experiment and versioned dataset views may send a ``DatasetVersionItem.example_id``
    (UUIDv5) or an experiment result ``Cell.id`` with ``source_type="dataset_row"``.
    Every resolved ``Row`` still passes :func:`_source_passes_tenant_gate` (fail closed).
    """
    if not missing_ids:
        return {}
    source_type = QueueItemSourceType.DATASET_ROW.value
    resolved: dict[tuple[str, str], object] = {}
    remaining = [str(item_id) for item_id in missing_ids]

    # 1. Versioned dataset example_id -> legacy_row (indexed on example_id)
    try:
        from model_hub.models.dataset_versions import (
            DatasetVersionItem as _DatasetVersionItem,
        )
    except ImportError:
        _dataset_version_item: Any = None
    else:
        _dataset_version_item = _DatasetVersionItem
    if _dataset_version_item is not None and remaining:
        dvi_mgr = getattr(
            _dataset_version_item,
            "no_workspace_objects",
            _dataset_version_item.objects,
        )
        for item in (
            dvi_mgr.filter(
                example_id__in=remaining,
                deleted=False,
                legacy_row__isnull=False,
            )
            .select_related("legacy_row__dataset")
            .order_by("-created_at")
        ):
            key = (source_type, str(item.example_id))
            if key in resolved:
                continue
            row = item.legacy_row
            if row is not None and _source_passes_tenant_gate(
                row,
                source_type,
                row.pk,
                organization=organization,
                workspace=workspace,
            ):
                resolved[key] = row
        remaining = [sid for sid in remaining if (source_type, sid) not in resolved]

    # 2. Experiment/dataset Cell PK -> parent Row
    if remaining:
        from model_hub.models.develop_dataset import Cell

        cell_mgr = getattr(Cell, "no_workspace_objects", Cell.objects)
        for cell in cell_mgr.filter(pk__in=remaining, deleted=False).select_related(
            "row__dataset"
        ):
            row = getattr(cell, "row", None)
            if row is not None and _source_passes_tenant_gate(
                row,
                source_type,
                row.pk,
                organization=organization,
                workspace=workspace,
            ):
                resolved[(source_type, str(cell.pk))] = row

    return resolved


def _resolve_pg_sources_bulk(source_type, ids, *, organization, workspace):
    """Batch-fetch + tenant-gate PG-backed sources (dataset_row / call_execution /
    prototype_run) for the add path → ``{(source_type, str(pk)): obj}``. One ``pk__in``
    query for the fetch (vs one per item), gated per row through the SAME
    :func:`_source_passes_tenant_gate` the per-item resolver uses (fail closed). A row
    that isn't found or doesn't pass the gate is simply absent."""
    if not ids:
        return {}
    model = get_source_model(source_type)
    if model is None:
        return {}
    manager = getattr(model, "no_workspace_objects", model.objects)
    queryset = manager.filter(pk__in=list(ids))
    select_related = _PG_SOURCE_SELECT_RELATED.get(source_type)
    if select_related:
        queryset = queryset.select_related(*select_related)
    resolved = {}
    for obj in queryset:
        if _source_passes_tenant_gate(
            obj, source_type, obj.pk, organization=organization, workspace=workspace
        ):
            resolved[(source_type, str(obj.pk))] = obj
    if source_type == QueueItemSourceType.DATASET_ROW.value:
        missing = [str(sid) for sid in ids if (source_type, str(sid)) not in resolved]
        if missing:
            resolved.update(
                _resolve_dataset_row_aliases(
                    missing, organization=organization, workspace=workspace
                )
            )
    return resolved


def _get_source_organization(obj):
    """Return the organization that owns *obj*, traversing FKs as needed."""
    # Direct organization FK (ObservationSpan, RunPrompter, Dataset, …)
    org = getattr(obj, "organization", None)
    if org is not None:
        return org

    # Via project (Trace, TraceSession)
    project = getattr(obj, "project", None)
    if project is not None:
        return getattr(project, "organization", None)

    # Via dataset (Row)
    dataset = getattr(obj, "dataset", None)
    if dataset is not None:
        return getattr(dataset, "organization", None)

    # Via test_execution → run_test → organization (CallExecution)
    test_execution = getattr(obj, "test_execution", None)
    if test_execution is not None:
        run_test = getattr(test_execution, "run_test", None)
        if run_test is not None:
            org = getattr(run_test, "organization", None)
            if org is not None:
                return org

        for relation_name in (
            "agent_definition",
            "agent_version",
            "simulator_agent",
        ):
            related = getattr(test_execution, relation_name, None)
            org = (
                getattr(related, "organization", None) if related is not None else None
            )
            if org is not None:
                return org

    # Via scenario (CallExecution)
    scenario = getattr(obj, "scenario", None)
    if scenario is not None:
        return getattr(scenario, "organization", None)

    return None


def _get_source_workspace(obj):
    """Return the workspace that owns *obj*, traversing FKs as needed."""
    # Direct workspace FK
    ws = getattr(obj, "workspace", None)
    if ws is not None:
        return ws

    # Via project (Trace, TraceSession, ObservationSpan)
    project = getattr(obj, "project", None)
    if project is not None:
        return getattr(project, "workspace", None)

    # Via dataset (Row)
    dataset = getattr(obj, "dataset", None)
    if dataset is not None:
        return getattr(dataset, "workspace", None)

    # Via test_execution → run_test → workspace (CallExecution)
    test_execution = getattr(obj, "test_execution", None)
    if test_execution is not None:
        run_test = getattr(test_execution, "run_test", None)
        if run_test is not None:
            ws = getattr(run_test, "workspace", None)
            if ws is not None:
                return ws

        for relation_name in (
            "agent_definition",
            "agent_version",
            "simulator_agent",
        ):
            related = getattr(test_execution, relation_name, None)
            ws = getattr(related, "workspace", None) if related is not None else None
            if ws is not None:
                return ws

    # Via scenario (CallExecution)
    scenario = getattr(obj, "scenario", None)
    if scenario is not None:
        return getattr(scenario, "workspace", None)

    return None


def source_belongs_to_item_organization(item, source):
    """Whether *source* is owned by the queue item's organization."""
    source_org = _get_source_organization(source)
    return source_org is not None and source_org.pk == item.organization_id


def _trace_preview_payload(root_span):
    """Grid payload for a trace, from its CH root span."""
    return {
        "type": "trace",
        "name": root_span.name or "",
        "project_id": str(root_span.project_id) if root_span.project_id else None,
        "input_preview": _truncate(str(root_span.input or ""), 200),
        "output_preview": _truncate(str(root_span.output or ""), 200),
        # CH has no response_time column; latency is the only signal.
        "latency_ms": root_span.latency_ms,
        "response_time_ms": root_span.latency_ms,
    }


def _span_preview_payload(ch_span):
    """Grid payload for an observation span."""
    trace_id = _valid_uuid_str(getattr(ch_span, "trace_id", None))
    return {
        "type": "observation_span",
        "name": ch_span.name or "",
        "observation_type": ch_span.observation_type or "",
        **({"trace_id": trace_id} if trace_id else {}),
        "input_preview": _truncate(str(ch_span.input or ""), 200),
        "output_preview": _truncate(str(ch_span.output or ""), 200),
        # CH has no response_time column; latency is the only signal.
        "latency_ms": ch_span.latency_ms,
        "response_time_ms": ch_span.latency_ms,
    }


def _session_preview_payload(session_id, fields):
    """Grid payload for a trace session, from its CH identity fields."""
    return {
        "type": "trace_session",
        "session_id": str(session_id),
        "name": fields.get("display_name") or fields.get("external_session_id") or "",
        "project_id": (str(fields["project_id"]) if fields.get("project_id") else None),
    }


def preview_payload_for_source(source_type, source_obj):
    """Grid payload for an ALREADY-RESOLVED source object, or ``None``.

    Lets the add path persist ``QueueItem.source_preview`` from the object it has
    just resolved, so rendering a page never re-reads ClickHouse (TH-7211). Shares
    the payload builders with :func:`resolve_source_preview`, so the cached dict and
    the live one cannot drift.

    Only the three CH-backed source types are captured — they are the ones whose
    render costs a ``spans FINAL`` merge. ``dataset_row`` / ``prototype_run`` /
    ``call_execution`` resolve from prefetched Postgres rows and are already cheap,
    so they return ``None`` and keep using the live path. ``None`` is also the
    answer when the source did not resolve; the serializer then falls back.
    """
    if source_obj is None:
        return None
    try:
        if source_type == QueueItemSourceType.TRACE.value:
            root_span = getattr(source_obj, "root_span", None)
            return _trace_preview_payload(root_span) if root_span is not None else None
        if source_type == QueueItemSourceType.OBSERVATION_SPAN.value:
            return _span_preview_payload(source_obj)
        if source_type == QueueItemSourceType.TRACE_SESSION.value:
            return _session_preview_payload(
                getattr(source_obj, "id", ""),
                {
                    "display_name": getattr(source_obj, "name", ""),
                    "project_id": getattr(source_obj, "project_id", None),
                },
            )
    except Exception as exc:  # never block an add on a preview
        logger.warning("source_preview_capture_failed", error=str(exc))
    return None


PAIRWISE_MODE = "pairwise"
PAIRWISE_SOURCE_TYPE = "pairwise"
PAIRWISE_SIDES = ("source_a", "source_b")
# The vote on a pair, where a label is expected (agreement, export). No stored
# label has this id; it is a UUID because label ids are UUIDs in the contract.
PAIRWISE_CHOICE_LABEL = SimpleNamespace(
    id=str(uuid.uuid5(uuid.NAMESPACE_URL, "annotation-queue/pairwise-choice")),
    name="Preferred side",
    type=PAIRWISE_MODE,
)
PAIRWISE_SINGLE_ITEM_ERROR = (
    "This is a pairwise queue. Add two sources as a pair, not single items."
)
PAIRWISE_NO_LABELS_ERROR = "A pairwise queue takes votes on pairs and has no labels."
PAIRWISE_VOTE_ONLY_ERROR = "This item is a pair. Vote A, B or tie on it."

# What each Postgres source of a pair is loaded with, as the item list and the
# export load the source of a single item.
_PAIRWISE_PG_SELECT_RELATED: dict[str, tuple[str, ...]] = {
    QueueItemSourceType.DATASET_ROW.value: ("dataset",),
    QueueItemSourceType.PROTOTYPE_RUN.value: (),
    QueueItemSourceType.CALL_EXECUTION.value: (
        "test_execution__run_test__organization",
    ),
}


def is_pairwise_queue(queue) -> bool:
    return getattr(queue, "mode", None) == PAIRWISE_MODE


def pairwise_side_items(item):
    """The two sources of a pair as unsaved queue items, ``{side: item}``.

    Kept on *item*, so what a page read or decided for a side (its source, its
    recordings) is found again when that side is shown. ``None`` for a side
    whose stored reference names no source.
    """
    from model_hub.models.annotation_queues import QueueItem

    sides = getattr(item, "_pairwise_side_items", None)
    if sides is not None:
        return sides
    loaded = getattr(getattr(item, "_state", None), "fields_cache", None) or {}
    sides = {}
    for side in PAIRWISE_SIDES:
        reference = getattr(item, side) or {}
        source_type = reference.get("source_type")
        fk = get_fk_field_name(source_type) if isinstance(source_type, str) else None
        if not fk or not reference.get("source_id"):
            sides[side] = None
            continue
        side_item = QueueItem(  # type: ignore[misc]  # fk is set: source_type is a text
            queue_id=item.queue_id,
            organization_id=item.organization_id,
            workspace_id=item.workspace_id,
            source_type=source_type,
            project_id=reference.get("project_id"),
            **{f"{fk}_id": reference["source_id"]},
        )
        for relation in ("queue", "organization", "workspace"):
            if relation in loaded:
                side_item._state.fields_cache[relation] = loaded[relation]
        sides[side] = side_item
    item._pairwise_side_items = sides
    return sides


def single_source_items(items):
    """*items* with every pair replaced by the items of its two sides, so a
    page reads the sources of a pair together with all others."""
    expanded, sides = [], []
    for item in items or ():
        if getattr(item, "source_type", None) != PAIRWISE_SOURCE_TYPE:
            expanded.append(item)
            continue
        pair = [side for side in pairwise_side_items(item).values() if side is not None]
        expanded.extend(pair)
        sides.extend(pair)
    _load_pairwise_pg_sources(sides)
    return expanded


def _load_pairwise_pg_sources(sides):
    """Load the Postgres sources of pair sides, one query for each kind. A
    source that is gone reads as ``None``, as an emptied reference does."""
    wanted: dict[str, list[Any]] = {}
    for side in sides:
        if (
            side.source_type in _PAIRWISE_PG_SELECT_RELATED
            and get_fk_field_name(side.source_type) not in side._state.fields_cache
        ):
            wanted.setdefault(side.source_type, []).append(side)
    for source_type, group in wanted.items():
        fk = get_fk_field_name(source_type)
        model = get_source_model(source_type)
        rows = model._base_manager.filter(
            pk__in={getattr(side, f"{fk}_id") for side in group}
        ).select_related(*_PAIRWISE_PG_SELECT_RELATED[source_type])
        found = {str(row.pk): row for row in rows}
        for side in group:
            side._state.fields_cache[fk] = found.get(str(getattr(side, f"{fk}_id")))


def _side_source_cache(side, ch_cache):
    """The page cache *side* reads from, or ``None`` (a read of its own) where
    the page holds a copy of its id from another project: a trace or span id is
    unique in its project only."""
    if ch_cache is None or not side.project_id:
        return ch_cache
    source = ch_cache.trace_root(side.trace_id) or ch_cache.span(
        side.observation_span_id
    )
    if source is not None and str(source.project_id) != str(side.project_id):
        return None
    return ch_cache


def _resolve_pairwise_sources(item, resolver):
    """``resolver`` applied to both sides of a pair, each with its reference."""
    single_source_items([item])
    content: dict[str, Any] = {"type": PAIRWISE_SOURCE_TYPE}
    for side, side_item in pairwise_side_items(item).items():
        reference = getattr(item, side) or {}
        source_type = reference.get("source_type")
        resolved = (
            resolver(side_item)
            if side_item is not None
            else {"type": source_type, "deleted": True}
        )
        content[side] = {
            **resolved,
            "source_type": source_type,
            "source_id": reference.get("source_id"),
        }
    return content


def listed_pairwise_preview(item, gate, *, ch_cache):
    """The grid payload of a pair: each side as a list shows a single item of
    that source, read from the page's cache and served by the page's *gate*."""

    def side_preview(side):
        cache = _side_source_cache(side, ch_cache)
        preview = resolve_source_preview(side, ch_cache=cache)
        if side.source_type not in _RECORDING_GATED_TYPES:
            return preview
        return gate.listed_preview(side, preview, ch_cache=cache)

    return _resolve_pairwise_sources(item, side_preview)


class PairwiseVoteScore:
    """A vote on a pair with the fields an export reads from a score."""

    label_id = PAIRWISE_CHOICE_LABEL.id
    label = PAIRWISE_CHOICE_LABEL
    score_source = "human"
    value_history = None

    def __init__(self, vote):
        self.id = vote.pk
        self.queue_item_id = vote.queue_item_id
        self.value = vote.choice
        self.notes = vote.comment
        self.annotator_id = vote.annotator_id
        self.annotator = vote.annotator
        self.created_at = vote.created_at
        self.updated_at = vote.updated_at


def resolve_source_preview(item, *, ch_cache=None):
    """Return a standardized preview dict for a QueueItem's source.

    Tracer sources (trace / observation_span / trace_session) are read CH-only.
    ``ch_cache`` (opt-in :class:`CollectorSourceCache`): when supplied, they read
    from the page-batched map instead of a per-item CH point-read. Single-item
    callers pass ``None`` and keep the per-item read."""
    if item.source_type == PAIRWISE_SOURCE_TYPE:
        return _resolve_pairwise_sources(
            item,
            lambda side: resolve_source_preview(
                side, ch_cache=_side_source_cache(side, ch_cache)
            ),
        )
    try:
        if item.source_type == QueueItemSourceType.DATASET_ROW.value:
            row = item.dataset_row
            if not row or not dataset_row_matches_item_scope(item, row):
                return {"type": "dataset_row", "deleted": True}
            return {
                "type": "dataset_row",
                "dataset_id": str(row.dataset_id),
                "dataset_name": getattr(row.dataset, "name", ""),
                "row_order": row.order,
            }

        elif item.source_type == QueueItemSourceType.TRACE.value:
            # CH-only: a trace previews from its CH root span (conversation root
            # preferred). The PG tracer tables are dropped — never read them.
            root_span = (
                ch_cache.trace_root(item.trace_id)
                if ch_cache is not None
                else _ch_root_span_for_trace(
                    item.trace_id, project_ids=_queue_item_source_project_ids(item)
                )
            )
            if root_span is None:
                return {"type": "trace", "deleted": True}
            return _trace_preview_payload(root_span)

        elif item.source_type == QueueItemSourceType.OBSERVATION_SPAN.value:
            # CH-only: resolve the span from CH by its soft id.
            ch_span = (
                ch_cache.span(item.observation_span_id)
                if ch_cache is not None
                else _ch_span_for_item(
                    item.observation_span_id,
                    project_ids=_queue_item_source_project_ids(item),
                )
            )
            if ch_span is None:
                return {"type": "observation_span", "deleted": True}
            return _span_preview_payload(ch_span)

        elif item.source_type == QueueItemSourceType.PROTOTYPE_RUN.value:
            run = item.prototype_run
            if not run:
                return {"type": "prototype_run", "deleted": True}
            return {
                "type": "prototype_run",
                "name": getattr(run, "name", ""),
                "model": getattr(run, "model", ""),
                "status": getattr(run, "status", ""),
            }

        elif item.source_type == QueueItemSourceType.CALL_EXECUTION.value:
            call = item.call_execution
            if not call or not source_belongs_to_item_organization(item, call):
                return {"type": "call_execution", "deleted": True}
            return {
                "type": "call_execution",
                "status": getattr(call, "status", ""),
                "duration_seconds": getattr(call, "duration_seconds", None),
                "simulation_call_type": getattr(call, "simulation_call_type", ""),
                **_call_execution_metric_payload(call),
            }

        elif item.source_type == QueueItemSourceType.TRACE_SESSION.value:
            # CH-only: resolve the session identity fields from CH.
            fields = (
                ch_cache.session_fields(item.trace_session_id)
                if ch_cache is not None
                else _ch_session_fields_for_item(item.trace_session_id)
            )
            if fields is None:
                return {"type": "trace_session", "deleted": True}
            return _session_preview_payload(item.trace_session_id, fields)

    except Exception as e:
        logger.warning("source_preview_error", item_id=str(item.id), error=str(e))

    return {"type": item.source_type, "error": "Could not resolve preview"}


def _queue_item_project_source(item) -> str | None:
    """Returns the item's project ``source``, or ``None`` for an unset/dangling soft
    FK (never raises)."""
    if not item.project_id:
        return None
    try:
        project = item.project  # None when select_related joined a dangling FK
    except ObjectDoesNotExist:
        logger.debug(
            "queue_item_project_source_dangling_fk",
            item_id=str(item.id),
            project_id=str(item.project_id),
        )
        return None
    return project.source if project else None


# The wall the recording evidence reads of one request that serves queue items
# share, whatever the number of traces the items name.
SOURCE_RECORDING_EVIDENCE_WALL_MS = 30_000
# The shorter wall of a list page: a preview with no verdict in time is served
# with no URL at all, rather than holding the page.
SOURCE_RECORDING_LIST_WALL_MS = 5_000

# The source types whose content :class:`SourceRecordingGate` decides, and whose
# preview and the text served beside them pass as they are only once kept.
_RECORDING_GATED_TYPES = frozenset(
    {
        QueueItemSourceType.OBSERVATION_SPAN.value,
        QueueItemSourceType.TRACE.value,
        QueueItemSourceType.CALL_EXECUTION.value,
    }
)


class SourceRecordingsUnavailable(RuntimeError):
    """No recording verdict was reached for the span, trace or simulation call
    of a queue item, so its content is not served."""


def _with_marks(attributes, marks):
    """``attributes`` with the origin mark and run references of ``marks``
    (``recording_resource_marks``) added, at the depth they are held. A value
    the span holds itself is kept; the evidence read of its trace reads the
    resource's own value as well."""
    merged = dict(attributes) if isinstance(attributes, dict) else {}
    for key, value in marks.items():
        current = merged.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            merged[key] = _with_marks(current, value)
        elif key not in merged:
            merged[key] = value
    return merged


class _ServedScore:
    """A score as an export serves it beside a gated item: its value, notes
    and earlier values as given (:meth:`SourceRecordingGate.served_scores`),
    every other field read from the score itself."""

    def __init__(self, score, value, notes, value_history):
        self._score = score
        self.value = value
        self.notes = notes
        self.value_history = value_history

    def __getattr__(self, name):
        return getattr(self._score, name)


class SourceRecordingGate:
    """Serves the span and trace content of queue items as the span detail
    serves a span, and the simulation call content as the call detail serves
    the call (:meth:`serve_call`): without its recordings, and with no URL at
    all, where its run keeps none.

    Build one per request and pass it to :func:`resolve_source_content`, so the
    recording lookups, the evidence read of each trace and the trace row's
    metadata are asked once however many items name them. The evidence reads
    share one wall (``SOURCE_RECORDING_EVIDENCE_WALL_MS``).

    ``unavailable`` says what an item is served as where a lookup fails, runs
    out of time or finds no row of its trace, so no verdict is reached:
    ``"raise"`` (the default) raises :class:`SourceRecordingsUnavailable` and
    the item is not served; ``"withhold"`` serves it without recordings and
    with no URL at all, for a caller that must not stop half way.
    """

    def __init__(
        self, *, unavailable="raise", wall_ms=SOURCE_RECORDING_EVIDENCE_WALL_MS
    ):
        self._withhold_when_unavailable = unavailable == "withhold"
        self._wall_ms = wall_ms
        self._memo: dict = {}
        self._organizations: dict = {}
        self._evidence: dict = {}
        self._trace_rows: dict = {}
        self._deadline = None
        # The items this gate served without recordings, and those it decided
        # to serve as they are, for their previews and the text served beside
        # them; and the recording URLs that text is cut of for each withheld
        # item (its content's, its calls' and its trace row's).
        self._withheld_items: set = set()
        self._kept_items: set = set()
        self._content_urls: dict = {}

    def preview(self, item, preview):
        """``preview``, the grid payload of ``item``, as served: as it is only
        where :meth:`serve` (or :meth:`serve_call`) decided to serve the
        item's span, trace or call content as it is, and with no URL at all
        otherwise, so such an item whose content could not be decided (an
        error before or in the gate, or a call that is gone) never passes its
        preview through. Any other source type is served as it is."""
        from simulate.utils.recording_visibility import without_urls

        if item.source_type == PAIRWISE_SOURCE_TYPE:
            served = dict(preview)
            for side, side_item in self._sides(item):
                if side in served:
                    served[side] = self.preview(side_item, served[side])
            return served
        if item.source_type in _RECORDING_GATED_TYPES:
            # Kept only where no serve of it withheld it.
            if item.id in self._kept_items and item.id not in self._withheld_items:
                return preview
        elif item.id not in self._withheld_items:
            return preview
        served = without_urls(preview)
        return served if isinstance(served, dict) else {}

    @staticmethod
    def _sides(item):
        """``(side, its item)`` for the sides of a pair that name a source."""
        return [
            (side, side_item)
            for side, side_item in pairwise_side_items(item).items()
            if side_item is not None
        ]

    def _served_as_it_is(self, item):
        """Whether the text an export serves beside ``item``'s content is
        served as it is: for any source type but a span, a trace or a call,
        and for those only where :meth:`serve` (or :meth:`serve_call`)
        decided to serve its content as it is. An item that was also served
        withheld is not kept. The text beside a pair quotes both its sides, so
        it is served as it is only where both of them are."""
        if item.source_type == PAIRWISE_SOURCE_TYPE:
            return all(self._served_as_it_is(side) for _, side in self._sides(item))
        if item.source_type not in _RECORDING_GATED_TYPES:
            return True
        return item.id in self._kept_items and item.id not in self._withheld_items

    def served_text(self, item, values):
        """``values``, the text an export serves beside ``item``'s content
        (eval explanations and errors, score notes and text-label values,
        item notes and review notes: they quote what they read), as served:
        as they are only where the gate decided to serve the item's span,
        trace or call content as it is; otherwise with no URL at all and no
        recording of the content quoted, as the span detail serves the eval
        metrics of a withheld span. Any other source type is served as it
        is."""
        from simulate.utils.recording_visibility import recording_urls_in, without_urls
        from tracer.services.clickhouse.v2.query_builders.trace_detail import (
            _without_quoted_recordings,
        )

        if self._served_as_it_is(item):
            return values
        read = [item]
        if item.source_type == PAIRWISE_SOURCE_TYPE:
            read = [side for _, side in self._sides(item)]
        urls = recording_urls_in(values).union(
            *(self._content_urls.get(source.id, ()) for source in read)
        )
        return _without_quoted_recordings(without_urls(values), frozenset(urls))

    def evals(self, item, values):
        """``values``, the eval results an export serves beside ``item``'s
        content, as :meth:`served_text` serves them."""
        return self.served_text(item, values)

    def served_scores(self, item, scores):
        """``scores``, the scores of ``item`` as an export serves them: each
        score's notes and value (a text label's value is free text) as
        :meth:`served_text` serves them, every other field as it is. The
        scores themselves are returned where the item's text is served as it
        is."""
        scores = list(scores)
        if self._served_as_it_is(item):
            return scores
        served = []
        for score in scores:
            text = self.served_text(
                item,
                {
                    "value": score.value,
                    "notes": score.notes,
                    "value_history": getattr(score, "value_history", None),
                },
            )
            served.append(
                _ServedScore(score, text["value"], text["notes"], text["value_history"])
            )
        return served

    def listed_preview(self, item, preview, ch_cache=None):
        """``preview``, the grid payload of ``item`` as a list serves it, which
        quotes the start of the span's input and output.

        The span or trace the item names is decided as :meth:`serve` decides
        it, so the preview holds no URL at all where its content is served
        without recordings. A simulation call is decided by its run, as
        :meth:`serve_call` decides it, without building its content. Where no
        verdict is reached, or the source cannot be read to reach one, the
        preview is served with no URL at all too. Any other source type is
        returned as it is.
        """
        from simulate.utils.recording_visibility import without_urls
        from tracer.services.clickhouse.v2.span_reader import (
            chspan_to_annotation_source_dict,
        )

        if item.source_type == QueueItemSourceType.CALL_EXECUTION.value:
            if self._listed_call_kept(item):
                self._kept_items.add(item.id)
            else:
                self._withheld_items.add(item.id)
            return self.preview(item, preview)
        if item.source_type == QueueItemSourceType.OBSERVATION_SPAN.value:
            source = (
                ch_cache.span(item.observation_span_id)
                if ch_cache is not None
                else _ch_span_for_item(
                    item.observation_span_id,
                    project_ids=_queue_item_source_project_ids(item),
                )
            )
        elif item.source_type == QueueItemSourceType.TRACE.value:
            source = (
                ch_cache.trace_root(item.trace_id)
                if ch_cache is not None
                else _ch_root_span_for_trace(
                    item.trace_id, project_ids=_queue_item_source_project_ids(item)
                )
            )
        else:
            return preview
        if source is None:
            self._withheld_items.add(item.id)
        else:
            try:
                self.serve(item, chspan_to_annotation_source_dict(source))
            except SourceRecordingsUnavailable:
                self._withheld_items.add(item.id)
        if item.id not in self._withheld_items:
            return preview
        served = without_urls(preview)
        return served if isinstance(served, dict) else {}

    def _listed_call_kept(self, item):
        """Whether a list serves the preview of ``item``, a simulation call
        item, as it is: only where its call is the organization's and its run
        is known to keep recordings. A call that is gone, and a verdict not
        reached, read ``False``, so the list is never held or failed."""
        from tracer.services.simulation_recordings import (
            RecordingLookupUnavailable,
            recording_lookups,
        )

        try:
            with recording_lookups():
                call = item.call_execution
            if call is None or not source_belongs_to_item_organization(item, call):
                return False
            return self._call_kept(item, call)
        except (
            ObjectDoesNotExist,
            RecordingLookupUnavailable,
            SourceRecordingsUnavailable,
        ):
            return False

    def _organization(self, item):
        key = getattr(item, "organization_id", None)
        if key not in self._organizations:
            try:
                self._organizations[key] = item.organization if key else None
            except ObjectDoesNotExist:
                self._organizations[key] = None
        return self._organizations[key]

    def _read_deadline(self):
        from tracer.services.clickhouse.read_budget import ReadDeadline

        if self._deadline is None:
            self._deadline = ReadDeadline.start(self._wall_ms)
        return self._deadline

    def prime(self, items, ch_cache):
        """Read the evidence of every trace ``items`` name at once, as the
        span list reads the traces of its page, so :meth:`serve` finds each
        in hand and the items cost a few statements, not two per item.

        ``ch_cache`` is the :class:`CollectorSourceCache` of the items. Only
        a trace the read would run for is asked (``spans_may_link_a_call``).
        A read that fails primes nothing: each item is then decided by its own
        read, which raises or withholds as :meth:`serve` says. The runs of
        the simulation calls the items name are asked first, on their own
        (:meth:`_prime_calls`).
        """
        from model_hub.utils.eval_playground_span_context import TraceSpanEvidence
        from tracer.services.clickhouse.v2.span_reader import (
            chspan_to_annotation_source_dict,
        )
        from tracer.services.simulation_recordings import (
            STRICT_PAGE_BUDGET,
            RecordingLookupUnavailable,
            TraceEvidenceUnavailable,
            evidence_execute,
            read_trace_evidence,
            spans_may_link_a_call,
            trace_evidence_key,
        )

        items = single_source_items(items)
        self._prime_calls(items)
        wanted: dict = {}
        row_keys: set = set()
        page: list = []
        try:
            for item in items:
                if item.source_type == QueueItemSourceType.OBSERVATION_SPAN.value:
                    source = ch_cache.span(item.observation_span_id)
                elif item.source_type == QueueItemSourceType.TRACE.value:
                    source = ch_cache.trace_root(item.trace_id)
                else:
                    continue
                if source is None:
                    continue
                content = chspan_to_annotation_source_dict(source)
                gated = self._with_resource_marks(content)[0]
                page.append((item, gated))
                trace_id, project_id = gated.get("trace_id"), gated.get("project_id")
                key = (str(project_id), str(trace_id))
                if trace_id and project_id:
                    row_keys.add(key)
                if not trace_id or not project_id or key in self._evidence:
                    continue
                # A trace item's root is read without its resource attributes,
                # so its trace is read whatever the root names: a mark held
                # only there is found in the evidence.
                pairs = [(gated.get("span_attributes"), gated.get("metadata"))]
                if item.source_type == QueueItemSourceType.TRACE.value or (
                    spans_may_link_a_call(self._organization(item), pairs, self._memo)
                ):
                    wanted[key] = trace_evidence_key(project_id, trace_id)
            self._prime_trace_rows(row_keys)
            evidence = (
                read_trace_evidence(
                    list(wanted.values()),
                    execute=evidence_execute,
                    deadline=self._read_deadline(),
                )
                if wanted
                else None
            )
        except (RecordingLookupUnavailable, TraceEvidenceUnavailable) as exc:
            logger.warning(
                "source_recordings_prime_failed", error_type=type(exc).__name__
            )
            return
        if evidence is not None:
            for key, evidence_key in wanted.items():
                if evidence.strict.get(evidence_key) == STRICT_PAGE_BUDGET:
                    # Set aside only for the size of the whole read, not its
                    # own: the item's own read decides it.
                    continue
                if evidence_key in evidence.strict:
                    self._evidence[key] = TraceSpanEvidence(strict=True)
                elif evidence_key in evidence.elements:
                    self._evidence[key] = TraceSpanEvidence(
                        elements=tuple(evidence.elements[evidence_key])
                    )
        self._prime_lookups(page)

    def _prime_calls(self, items):
        """Ask whether the run of every simulation call ``items`` name keeps
        recordings, once for them all (``prime_recordings_kept``: at most one
        query for the test executions not loaded and one for the levels), so
        :meth:`serve_call` finds each in the shared memo. A lookup that fails
        primes nothing: each call item then asks its own, which raises or
        withholds as :meth:`serve_call` says."""
        from simulate.utils.recording_visibility import prime_recordings_kept
        from tracer.services.simulation_recordings import (
            RecordingLookupUnavailable,
            recording_lookups,
        )

        try:
            with recording_lookups():
                calls = []
                for item in items:
                    if (
                        item.source_type == QueueItemSourceType.CALL_EXECUTION.value
                        and item.call_execution_id
                    ):
                        try:
                            calls.append(item.call_execution)
                        except ObjectDoesNotExist:
                            continue
                if not calls:
                    return
                prime_recordings_kept(calls, self._memo)
        except RecordingLookupUnavailable as exc:
            logger.warning(
                "source_recordings_prime_failed", error_type=type(exc).__name__
            )

    def _prime_lookups(self, page):
        """Ask the calls, provider call ids and runs that the spans of
        ``page`` (``(item, gated content)`` pairs), their traces' evidence
        and their trace rows name, once for the page in each organization, so
        each item's own gate finds them in the shared memo rather than asking
        per item. A lookup that fails primes nothing more: each item then
        asks its own, which raises or withholds as :meth:`serve` says."""
        from tracer.services.simulation_recordings import (
            PageRecordingGate,
            RecordingLookupUnavailable,
        )

        groups: dict = {}
        for item, gated in page:
            group = groups.setdefault(
                getattr(item, "organization_id", None),
                {
                    "organization": self._organization(item),
                    "attributes": [],
                    "metadata": [],
                    "providers": [],
                    "evidence": {},
                    "traces": set(),
                },
            )
            group["attributes"].append(gated.get("span_attributes"))
            group["metadata"].append(gated.get("metadata"))
            group["providers"].append(gated.get("provider_call_id"))
            key = (str(gated.get("project_id")), str(gated.get("trace_id")))
            if key in group["traces"]:
                continue
            group["traces"].add(key)
            trace = self._evidence.get(key)
            if trace is not None and not trace.strict:
                group["evidence"].update(dict.fromkeys(trace.elements))
            trace_metadata = self._trace_rows.get(key)
            if trace_metadata is not None:
                # One more row with no attributes, as the span gate adds it.
                group["attributes"].append({})
                group["metadata"].append(trace_metadata)
        for group in groups.values():
            if group["organization"] is None:
                # Nothing is looked up for an unknown organization.
                continue
            try:
                gate = PageRecordingGate(
                    group["organization"],
                    group["attributes"],
                    provider_call_ids=group["providers"],
                    span_metadata=group["metadata"],
                    span_evidence=tuple(group["evidence"]),
                    memo=self._memo,
                )
                if gate.withholds_any:
                    # The withheld calls' own recording URLs, read once too.
                    gate.call_urls()
            except RecordingLookupUnavailable as exc:
                logger.warning(
                    "source_recordings_prime_failed", error_type=type(exc).__name__
                )
                return

    def _prime_trace_rows(self, keys):
        """The metadata of the Postgres trace row of every ``(project_id,
        trace_id)`` in ``keys``, read in one query, as ``trace_row_metadata``
        reads each: ``None`` where the trace has no row in that project, where
        an id is not a UUID, and where the table is gone. A lookup that fails
        raises ``RecordingLookupUnavailable``."""
        import uuid

        from django.db.utils import ProgrammingError

        from tracer.models.trace import Trace
        from tracer.services.simulation_recordings import recording_lookups

        wanted: dict = {}
        for key in keys:
            if key in self._trace_rows:
                continue
            try:
                wanted[key] = (uuid.UUID(key[0]), uuid.UUID(key[1]))
            except (TypeError, ValueError):
                self._trace_rows[key] = None
        if not wanted:
            return
        found: dict = {}
        rows = Trace.no_workspace_objects.filter(
            id__in={trace for _, trace in wanted.values()},
            project_id__in={project for project, _ in wanted.values()},
        ).values_list("project_id", "id", "metadata")
        with recording_lookups():
            try:
                for project_id, trace_id, metadata in rows:
                    found[(str(project_id), str(trace_id))] = metadata
            except ProgrammingError:
                found = {}
        for key, (project_key, trace_key) in wanted.items():
            self._trace_rows[key] = found.get((str(project_key), str(trace_key)))

    @staticmethod
    def _with_resource_marks(content):
        """``content`` with the origin mark and run references its resource
        attributes hold added to its span attributes, where it holds any, and
        those marks (``None`` where it holds none)."""
        from tracer.services.simulation_recordings import recording_resource_marks

        marks = recording_resource_marks(content.get("resource_attributes"))
        if not marks:
            return content, None
        gated = {
            **content,
            "span_attributes": _with_marks(content.get("span_attributes"), marks),
        }
        return gated, marks

    def _trace_inputs(self, organization, gated, *, whole_trace=False):
        """What decides the recordings of the span's trace beside the span:
        the evidence read of the trace, and the metadata of its trace row.

        With ``whole_trace`` (a trace item, whose root is read without its
        resource attributes) the trace is read whatever the root names."""
        from model_hub.utils.eval_playground_span_context import (
            TraceSpanEvidence,
            TraceSpansUnavailable,
            read_trace_spans,
        )
        from tracer.services.simulation_recordings import (
            evidence_execute,
            read_trace_evidence,
            spans_may_link_a_call,
            trace_evidence_key,
            trace_row_metadata,
        )

        trace_id = gated.get("trace_id")
        project_id = gated.get("project_id")
        if not trace_id or not project_id:
            return TraceSpanEvidence(), None
        key = (str(project_id), str(trace_id))
        if key not in self._trace_rows:
            self._trace_rows[key] = trace_row_metadata(trace_id, project_id)
        evidence = self._evidence.get(key)
        if evidence is None and whole_trace:
            evidence_key = trace_evidence_key(project_id, trace_id)
            read = read_trace_evidence(
                [evidence_key],
                execute=evidence_execute,
                deadline=self._read_deadline(),
            )
            if evidence_key in read.strict:
                evidence = TraceSpanEvidence(strict=True)
            elif evidence_key in read.elements:
                evidence = TraceSpanEvidence(
                    elements=tuple(read.elements[evidence_key])
                )
            else:
                # The read decided nothing of the trace: no verdict is reached,
                # as ``read_trace_spans`` answers the same read.
                raise TraceSpansUnavailable("span_limit_exceeded")
            self._evidence[key] = evidence
        if evidence is None:
            pairs = [(gated.get("span_attributes"), gated.get("metadata"))]
            if not spans_may_link_a_call(organization, pairs, self._memo):
                # Nothing to read for this span; not kept, as another span of
                # the trace may name a link.
                return TraceSpanEvidence(), self._trace_rows[key]
            evidence = read_trace_spans(
                None,
                trace_id,
                project_id,
                organization,
                span=gated,
                memo=self._memo,
                deadline=self._read_deadline(),
            )
            self._evidence[key] = evidence
        return evidence, self._trace_rows[key]

    def _withheld_urls(self, organization, content, gated, evidence, trace_metadata):
        """The recording URLs the text served beside a withheld item is cut of,
        as the span detail cuts them: those of the item's content, of its
        trace row's metadata and of the calls its gate withholds, the gate
        :func:`span_for_run` builds for it. Its lookups are in the shared
        memo, so this asks nothing new. Where the trace is served in strict
        mode, or the organization is unknown, the calls' own URLs are not
        read (every URL is cut with ``without_urls`` there); where a lookup
        fails, those of the content and the trace row are used."""
        from model_hub.utils.eval_playground_span_context import _span_gate
        from simulate.utils.recording_visibility import recording_urls_in
        from tracer.services.simulation_recordings import RecordingLookupUnavailable

        urls = recording_urls_in(content) | recording_urls_in(trace_metadata)
        if evidence.strict or organization is None:
            return frozenset(urls)
        try:
            gate = _span_gate(
                gated,
                organization,
                self._memo,
                (),
                trace_metadata,
                span_evidence=evidence.elements,
            )
            urls |= gate.call_urls()
        except RecordingLookupUnavailable as exc:
            logger.warning(
                "source_recordings_urls_unavailable", error_type=type(exc).__name__
            )
        return frozenset(urls)

    def serve(self, item, content):
        """``content``, the span (or the root span of the trace) ``item``
        names as the annotation selectors build it, as served.

        A span linked to a simulation call whose run keeps no recordings, or
        whose trace is (any other span of it, or its trace row), is returned
        without them and with no URL at all, its resource attributes and
        events included. The origin mark and run references the span holds
        only in its resource attributes count as the span detail counts them.
        Any other span is returned as it is.
        """
        from model_hub.utils.eval_playground_span_context import (
            TraceSpansUnavailable,
            span_for_run,
            without_span_recordings,
        )
        from simulate.utils.recording_visibility import (
            EVERY_URL_KEYS,
            recording_urls_in,
            without_urls,
        )
        from tracer.services.simulation_recordings import (
            RecordingLookupUnavailable,
            TraceEvidenceUnavailable,
        )

        organization = self._organization(item)
        gated, marks = self._with_resource_marks(content)
        try:
            evidence, trace_metadata = self._trace_inputs(
                organization,
                gated,
                whole_trace=item.source_type == QueueItemSourceType.TRACE.value,
            )
            served = span_for_run(
                gated,
                organization,
                self._memo,
                trace_spans=evidence,
                trace_metadata=trace_metadata,
            )
        except (
            RecordingLookupUnavailable,
            TraceEvidenceUnavailable,
            TraceSpansUnavailable,
        ) as exc:
            logger.warning(
                "source_recordings_unavailable",
                item_id=str(item.id),
                error_type=type(exc).__name__,
            )
            if not self._withhold_when_unavailable:
                raise SourceRecordingsUnavailable("no recording verdict") from exc
            self._withheld_items.add(item.id)
            # No verdict was reached, so the trace row's URLs are those read so
            # far, if any.
            trace_key = (str(gated.get("project_id")), str(gated.get("trace_id")))
            self._content_urls[item.id] = frozenset(
                recording_urls_in(content)
                | recording_urls_in(self._trace_rows.get(trace_key))
            )
            withheld = without_urls(without_span_recordings(content, EVERY_URL_KEYS))
            return withheld if isinstance(withheld, dict) else {}
        if served is gated:
            self._kept_items.add(item.id)
            return content
        self._withheld_items.add(item.id)
        self._content_urls[item.id] = self._withheld_urls(
            organization, content, gated, evidence, trace_metadata
        )
        if marks:
            # The marks were read for the verdict only; they are not served
            # where the span did not hold them itself.
            held = content.get("span_attributes") or {}
            attributes = served.get("span_attributes")
            if isinstance(attributes, dict):
                for key in marks:
                    if key not in held:
                        attributes.pop(key, None)
        return served

    def _call_kept(self, item, call):
        """Whether ``call``, the simulation call ``item`` names, is served
        with its recordings: only where its run is known to keep them, as the
        call detail decides it (``call_recordings_kept``), asked through the
        shared memo. A lookup that fails or runs past its timeout reaches no
        verdict: :class:`SourceRecordingsUnavailable` is raised, or, in a
        gate built to withhold, the call is not kept."""
        from simulate.utils.recording_visibility import call_recordings_kept
        from tracer.services.simulation_recordings import (
            RecordingLookupUnavailable,
            recording_lookups,
        )

        try:
            with recording_lookups():
                return call_recordings_kept(call, self._memo) is True
        except RecordingLookupUnavailable as exc:
            logger.warning(
                "source_recordings_unavailable",
                item_id=str(item.id),
                error_type=type(exc).__name__,
            )
            if not self._withhold_when_unavailable:
                raise SourceRecordingsUnavailable("no recording verdict") from exc
            return False

    def serve_call(self, item, call, content):
        """``content``, the simulation call ``item`` names as
        :func:`resolve_source_content` builds it, as served.

        Returned as it is where the call's run keeps recordings. Otherwise,
        and where no verdict is reached in a gate built to withhold, it is
        served without the call's recordings (``withhold_call_recordings``,
        with the call's own recording fields as its source) and with no URL
        at all, its transcript, provider data and metadata included.
        """
        from simulate.utils.recording_visibility import (
            call_recording_source,
            recording_urls_in,
            withhold_call_recordings,
            without_urls,
        )

        if self._call_kept(item, call):
            self._kept_items.add(item.id)
            return content
        self._withheld_items.add(item.id)
        source = call_recording_source(call)
        # Read before withholding, which changes ``content`` in place.
        self._content_urls[item.id] = frozenset(
            recording_urls_in(content) | recording_urls_in(source)
        )
        served = without_urls(withhold_call_recordings(content, source))
        return served if isinstance(served, dict) else {}


def resolve_source_content(
    item, *, ch_cache=None, cell_cache=None, recording_gate=None
):
    """Return full renderable content for a QueueItem's source (used in annotation view).

    Tracer sources (trace / observation_span / trace_session) are read CH-only.
    ``ch_cache`` (opt-in :class:`CollectorSourceCache`): when supplied, they read
    from the page-batched map instead of a per-item CH point-read. ``cell_cache``
    (opt-in, from :func:`dataset_cells_by_row`): when supplied, a dataset row's cells
    read from the page-batched map instead of a per-item ``Cell`` query. Single-item
    callers pass ``None`` for both and keep the per-item reads.

    A span, or the root span of a trace, is served as the span detail serves it,
    and a simulation call as the call detail serves it
    (:class:`SourceRecordingGate`): without its recordings where its run keeps
    none. ``recording_gate`` (opt-in) is the request's gate, so the lookups are
    shared by its items; without one the item gets a gate of its own. Raises
    :class:`SourceRecordingsUnavailable` where the gate reaches no verdict and
    was not built to withhold."""
    if item.source_type == PAIRWISE_SOURCE_TYPE:
        # One gate for both sides, so the pair's own text (comments, review
        # notes) is served as its sides are.
        gate = recording_gate or SourceRecordingGate()
        return _resolve_pairwise_sources(
            item,
            lambda side: resolve_source_content(
                side,
                ch_cache=_side_source_cache(side, ch_cache),
                cell_cache=cell_cache,
                recording_gate=gate,
            ),
        )
    try:
        if item.source_type == QueueItemSourceType.DATASET_ROW.value:
            row = item.dataset_row
            if not row or not dataset_row_matches_item_scope(item, row):
                return {"type": "dataset_row", "deleted": True}
            data = {
                "type": "dataset_row",
                "dataset_id": str(row.dataset_id),
                "dataset_name": getattr(row.dataset, "name", ""),
                "row_order": row.order,
                "row_id": str(row.id),
                "source_id": str(row.id),
                "name": f"Row {row.order}",
                "created_at": row.created_at,
                "updated_at": row.updated_at,
            }
            # Include row field values from cells
            fields = {}
            field_types = {}
            try:
                row_key = str(row.id)
                if cell_cache is not None and row_key in cell_cache:
                    cells = cell_cache[row_key]
                else:
                    from model_hub.models.develop_dataset import Cell

                    cells = Cell.objects.filter(row=row).select_related("column")
                for cell in cells:
                    col_name = (
                        cell.column.name if cell.column else f"column_{cell.column_id}"
                    )
                    fields[col_name] = cell.value
                    if cell.column:
                        field_types[col_name] = cell.column.data_type
            except Exception:
                pass
            # Fallback: check for direct data/input fields
            if not fields:
                if hasattr(row, "data") and row.data:
                    fields = row.data
                elif hasattr(row, "input"):
                    for field in ["input", "output", "expected_output", "context"]:
                        val = getattr(row, field, None)
                        if val is not None:
                            fields[field] = val
            data["fields"] = fields
            if field_types:
                data["field_types"] = field_types
            return data

        elif item.source_type == QueueItemSourceType.TRACE.value:
            # CH-only: render a trace from its CH root span (conversation root
            # preferred). The PG tracer tables are dropped — never read them. The
            # non-voice UI focuses the root via ``root_span_id`` (a render choice —
            # the stored item stays a trace).
            root_span = (
                ch_cache.trace_root(item.trace_id)
                if ch_cache is not None
                else _ch_root_span_for_trace(
                    item.trace_id, project_ids=_queue_item_source_project_ids(item)
                )
            )
            if root_span is None:
                return {"type": "trace", "deleted": True}
            from tracer.services.clickhouse.v2.span_reader import (
                chspan_to_annotation_source_dict,
            )

            # Headline content of the trace = its root span, reshaped to the trace
            # dict. Drop span_id: the FE renders a trace item via
            # InlineTraceView(trace_id) and only reads span_id for an
            # observation_span item, so it's dead + mis-attachment-prone here.
            # Served as the trace detail serves the trace: without its recordings
            # where its run keeps none (every span of the trace is decided).
            gate = recording_gate or SourceRecordingGate()
            data = gate.serve(item, chspan_to_annotation_source_dict(root_span))
            data["type"] = "trace"
            data["trace_id"] = str(item.trace_id)
            data.pop("span_id", None)
            # The FE picks the voice call UI off observation_type ==
            # "conversation", with project_source == "simulator" as a fallback.
            data["project_source"] = _queue_item_project_source(item)
            return data

        elif item.source_type == QueueItemSourceType.OBSERVATION_SPAN.value:
            # CH-only: rebuild content from CH via the canonical mapper.
            ch_span = (
                ch_cache.span(item.observation_span_id)
                if ch_cache is not None
                else _ch_span_for_item(
                    item.observation_span_id,
                    project_ids=_queue_item_source_project_ids(item),
                )
            )
            if ch_span is None:
                return {"type": "observation_span", "deleted": True}
            from tracer.services.clickhouse.v2.span_reader import (
                chspan_to_annotation_source_dict,
            )

            # Served as the span detail serves the span.
            gate = recording_gate or SourceRecordingGate()
            return gate.serve(item, chspan_to_annotation_source_dict(ch_span))

        elif item.source_type == QueueItemSourceType.PROTOTYPE_RUN.value:
            run = item.prototype_run
            if not run:
                return {"type": "prototype_run", "deleted": True}
            return {
                "type": "prototype_run",
                "run_id": str(run.id),
                "name": getattr(run, "name", ""),
                "model": getattr(run, "model", ""),
                "status": getattr(run, "status", ""),
                "created_at": run.created_at,
                "updated_at": run.updated_at,
                "prompt": getattr(run, "prompt", None),
                "response": getattr(run, "response", None),
            }

        elif item.source_type == QueueItemSourceType.CALL_EXECUTION.value:
            call = item.call_execution
            if not call or not source_belongs_to_item_organization(item, call):
                return {"type": "call_execution", "deleted": True}
            call_meta = getattr(call, "call_metadata", {}) or {}
            provider = getattr(call, "provider_call_data", {}) or {}
            transcript_turns = _call_transcript_turns(call)
            raw_transcript = ""
            for sub in provider.values():
                if isinstance(sub, dict) and isinstance(sub.get("transcript"), str):
                    raw_transcript = sub["transcript"]
                    break
            call_summary = getattr(call, "call_summary", "") or ""
            scenario_name = call_meta.get("scenario_name") or ""
            row_data = call_meta.get("row_data") or {}
            if isinstance(row_data, dict) and row_data:
                scenario_input = row_data
            elif scenario_name:
                scenario_input = {"scenario_name": scenario_name}
            else:
                scenario_input = {}
            data = {
                "type": "call_execution",
                "call_id": str(call.id),
                "source_id": str(call.id),
                "name": scenario_name or (call_summary[:80] if call_summary else ""),
                "status": getattr(call, "status", ""),
                "simulation_call_type": getattr(call, "simulation_call_type", ""),
                "call_type": getattr(call, "call_type", None),
                "phone_number": getattr(call, "phone_number", None),
                "service_provider_call_id": getattr(
                    call, "service_provider_call_id", None
                ),
                "customer_call_id": getattr(call, "customer_call_id", None),
                "customer_number": getattr(call, "customer_number", None),
                "assistant_id": getattr(call, "assistant_id", None),
                "created_at": call.created_at,
                "updated_at": call.updated_at,
                "start_time": getattr(call, "started_at", None),
                "end_time": getattr(call, "completed_at", None),
                "ended_at": getattr(call, "ended_at", None),
                "duration_seconds": getattr(call, "duration_seconds", None),
                **_call_execution_metric_payload(call),
                "cost": getattr(call, "cost_cents", None),
                "ended_reason": getattr(call, "ended_reason", None),
                "message_count": getattr(call, "message_count", None),
                "call_summary": call_summary or None,
                "user_wpm": getattr(call, "user_wpm", None),
                "agent_wpm": getattr(call, "bot_wpm", None),
                "talk_ratio": getattr(call, "talk_ratio", None),
                "user_interruption_count": getattr(
                    call, "user_interruption_count", None
                ),
                "ai_interruption_count": getattr(call, "ai_interruption_count", None),
                "input": scenario_input,
                "output": transcript_turns or raw_transcript or call_summary or "",
                "metadata": call_meta,
                "provider_call_data": public_provider_call_data(provider),
                "monitor_call_data": getattr(call, "monitor_call_data", {}) or {},
                "analysis_data": getattr(call, "analysis_data", {}) or {},
                "evaluation_data": getattr(call, "evaluation_data", {}) or {},
                "customer_latency_metrics": (
                    getattr(call, "customer_latency_metrics", {}) or {}
                ),
            }
            # Served as the call detail serves the call.
            gate = recording_gate or SourceRecordingGate()
            return gate.serve_call(item, call, data)

        elif item.source_type == QueueItemSourceType.TRACE_SESSION.value:
            # CH-only: resolve the session from CH (first_seen is the
            # created_at/updated_at proxy — CH has no audit columns).
            fields = (
                ch_cache.session_fields(item.trace_session_id)
                if ch_cache is not None
                else _ch_session_fields_for_item(item.trace_session_id)
            )
            if fields is None:
                return {"type": "trace_session", "deleted": True}
            first_seen = fields.get("first_seen")
            return {
                "type": "trace_session",
                "session_id": str(item.trace_session_id),
                "source_id": str(item.trace_session_id),
                "name": fields.get("display_name")
                or fields.get("external_session_id")
                or "",
                "project_id": (
                    str(fields["project_id"]) if fields.get("project_id") else None
                ),
                "created_at": first_seen,
                "updated_at": first_seen,
            }

    except SourceRecordingsUnavailable:
        # No verdict: the content is not served, as no payload is.
        raise
    except Exception as e:
        logger.warning("source_content_error", item_id=str(item.id), error=str(e))

    return {"type": item.source_type, "error": "Could not resolve content"}


_DEADLINE_CHECK_INTERVAL = settings.ANNOTATION_QUEUE_DEADLINE_CHECK_INTERVAL
_DEADLINE_BULK_BATCH_SIZE = settings.ANNOTATION_QUEUE_DEADLINE_BULK_BATCH_SIZE


def _assignment_deadline_checkpoint(deadline_check, *, index=None):
    if deadline_check is not None and (
        index is None or index % _DEADLINE_CHECK_INTERVAL == 0
    ):
        deadline_check()


def assign_items_to_all_annotators(queue, items, *, deadline_check=None):
    """Assign every item to every queue member with the annotator role."""
    from model_hub.models.annotation_queues import (
        QueueItemAssignment,
        active_queue_annotators,
        annotation_queue_role_q,
    )

    _assignment_deadline_checkpoint(deadline_check)
    item_list = list(items or [])
    _assignment_deadline_checkpoint(deadline_check)
    if not item_list:
        return 0

    # Members who have since left the organization or workspace keep their
    # queue row; they are skipped here.
    annotator_ids = list(
        active_queue_annotators(queue, queue.queue_annotators.filter(deleted=False))
        .filter(annotation_queue_role_q(AnnotatorRole.ANNOTATOR.value))
        .values_list("user_id", flat=True)
        .distinct()
    )
    _assignment_deadline_checkpoint(deadline_check)
    if not annotator_ids:
        return 0

    if deadline_check is None:
        assignments = [
            QueueItemAssignment(queue_item=item, user_id=user_id)
            for item in item_list
            for user_id in annotator_ids
        ]
        QueueItemAssignment.objects.bulk_create(assignments, ignore_conflicts=True)
        return len(assignments)

    # The request-owned filter-mode path can produce a large Cartesian product.
    # Build and write it incrementally so a deadline failure is observed during
    # Python materialization, while the caller's outer transaction still rolls
    # every completed chunk back.
    pending = []
    assignment_count = 0
    for item in item_list:
        for user_id in annotator_ids:
            assignment_count += 1
            _assignment_deadline_checkpoint(
                deadline_check,
                index=assignment_count,
            )
            pending.append(QueueItemAssignment(queue_item=item, user_id=user_id))
            if len(pending) == _DEADLINE_BULK_BATCH_SIZE:
                QueueItemAssignment.objects.bulk_create(
                    pending,
                    batch_size=_DEADLINE_BULK_BATCH_SIZE,
                    ignore_conflicts=True,
                )
                pending = []
                _assignment_deadline_checkpoint(deadline_check)
    if pending:
        QueueItemAssignment.objects.bulk_create(
            pending,
            batch_size=_DEADLINE_BULK_BATCH_SIZE,
            ignore_conflicts=True,
        )
    _assignment_deadline_checkpoint(deadline_check)
    return assignment_count


def auto_assign_items(queue, items, *, deadline_check=None):
    """Assign items to annotators based on queue strategy. Mutates items in-place."""
    from model_hub.models.annotation_queues import (
        QueueItem,
        active_queue_annotators,
        annotation_queue_role_q,
    )

    _assignment_deadline_checkpoint(deadline_check)
    # Members who have since left the organization or workspace keep their
    # queue row; they are skipped here.
    annotator_ids = list(
        active_queue_annotators(queue, queue.queue_annotators.filter(deleted=False))
        .filter(annotation_queue_role_q(AnnotatorRole.ANNOTATOR.value))
        .values_list("user_id", flat=True)
        .distinct()
    )
    _assignment_deadline_checkpoint(deadline_check)
    if not annotator_ids or queue.assignment_strategy == "manual":
        return

    if queue.assignment_strategy == "round_robin":
        # Evenly distribute across annotators
        existing_count = (
            QueueItem.objects.filter(queue=queue, deleted=False)
            .exclude(assigned_to__isnull=True)
            .count()
        )
        _assignment_deadline_checkpoint(deadline_check)
        for i, item in enumerate(items):
            _assignment_deadline_checkpoint(deadline_check, index=i + 1)
            idx = (existing_count + i) % len(annotator_ids)
            item.assigned_to_id = annotator_ids[idx]

    elif queue.assignment_strategy == "load_balanced":
        # Assign to annotator with fewest pending + in_progress items
        from django.db.models import Count

        counts = dict.fromkeys(annotator_ids, 0)
        qs = (
            QueueItem.objects.filter(
                queue=queue,
                deleted=False,
                status__in=["pending", "in_progress"],
            )
            .values("assigned_to_id")
            .annotate(cnt=Count("id"))
        )
        for i, row in enumerate(qs, start=1):
            _assignment_deadline_checkpoint(deadline_check, index=i)
            if row["assigned_to_id"] in counts:
                counts[row["assigned_to_id"]] = row["cnt"]
        _assignment_deadline_checkpoint(deadline_check)
        for i, item in enumerate(items, start=1):
            _assignment_deadline_checkpoint(deadline_check, index=i)
            uid = min(counts, key=counts.get)
            item.assigned_to_id = uid
            counts[uid] += 1
    _assignment_deadline_checkpoint(deadline_check)


def _pairwise_agreement_rows(queue):
    """The votes of a pairwise queue as the answers to one label: A, B or tie."""
    from model_hub.models.annotation_queues import PairwiseAnnotation

    votes = (
        PairwiseAnnotation.objects.filter(
            queue_item__queue=queue, queue_item__deleted=False, deleted=False
        )
        .order_by("queue_item_id", "annotator_id", "id")
        .values_list("queue_item_id", "annotator_id", "choice")
    )
    label = PAIRWISE_CHOICE_LABEL
    return [
        (item_id, label.id, label.name, label.type, annotator_id, choice)
        for item_id, annotator_id, choice in votes
    ]


def calculate_agreement(queue):
    """Calculate inter-annotator agreement metrics for a queue."""
    from collections import defaultdict

    from model_hub.models.score import Score

    if is_pairwise_queue(queue):
        annotations = _pairwise_agreement_rows(queue)
    else:
        annotations = (
            Score.objects.filter(queue_item__queue=queue, deleted=False)
            .select_related("label")
            # A stable row order keeps disagreement_items (and its first-20 cut)
            # the same between reads; without it Postgres may reorder the rows.
            .order_by("queue_item_id", "label_id", "annotator_id", "id")
            .values_list(
                "queue_item_id",
                "label_id",
                "label__name",
                "label__type",
                "annotator_id",
                "value",
            )
        )

    # Group by (item, label) → list of (annotator, value)
    item_label_map = defaultdict(list)
    label_info = {}
    for qi_id, label_id, label_name, label_type, ann_id, value in annotations:
        item_label_map[(qi_id, label_id)].append((ann_id, value))
        if label_id not in label_info:
            label_info[label_id] = {"name": label_name, "type": label_type}

    # Per-label agreement
    label_results = {}
    for label_id, info in label_info.items():
        agree_count = 0
        total_count = 0
        disagreement_items = []

        for (qi_id, lid), entries in item_label_map.items():
            if lid != label_id or len(entries) < 2:
                continue
            total_count += 1
            values = [_normalize_value(v) for _, v in entries]
            if len(set(values)) == 1:
                agree_count += 1
            else:
                disagreement_items.append(str(qi_id))

        agreement_pct = agree_count / total_count if total_count > 0 else None
        comparable_for_kappa = info["type"] in {
            "categorical",
            "numeric",
            "star",
            "thumbs_up_down",
            PAIRWISE_CHOICE_LABEL.type,
        }
        kappa = (
            _cohens_kappa(item_label_map, label_id)
            if comparable_for_kappa and total_count > 0
            else None
        )

        label_results[str(label_id)] = {
            "label_name": info["name"],
            "label_type": info["type"],
            "agreement_pct": (
                round(agreement_pct, 3) if agreement_pct is not None else None
            ),
            "cohens_kappa": round(kappa, 3) if kappa is not None else None,
            "disagreement_count": len(disagreement_items),
            "disagreement_items": disagreement_items[:20],
        }

    # Overall agreement
    total_pairs = 0
    agree_pairs = 0
    for (_qi_id, _lid), entries in item_label_map.items():
        if len(entries) < 2:
            continue
        total_pairs += 1
        values = [_normalize_value(v) for _, v in entries]
        if len(set(values)) == 1:
            agree_pairs += 1

    overall = agree_pairs / total_pairs if total_pairs > 0 else None

    # Annotator pair agreement
    annotator_pairs = _annotator_pair_agreement(item_label_map)

    return {
        "overall_agreement": round(overall, 3) if overall is not None else None,
        "labels": label_results,
        "annotator_pairs": annotator_pairs,
    }


def _normalize_value(v):
    """Normalize annotation value for comparison.

    Dict values that are lists are sorted so that e.g.
    ``{"selected": ["A", "B"]}`` and ``{"selected": ["B", "A"]}``
    compare as equal.
    """
    if isinstance(v, dict):
        normalized = {
            k: sorted(val) if isinstance(val, list) else val for k, val in v.items()
        }
        return str(sorted(normalized.items()))
    if isinstance(v, list):
        return str(sorted(v))
    return str(v)


def _cohens_kappa(item_label_map, label_id):
    """Calculate Cohen's Kappa for a specific label across ALL annotator pairs.

    When there are 3+ annotators on an item, every pair is compared using
    ``itertools.combinations`` rather than only the first two entries.
    """
    from itertools import combinations

    all_values = []
    pairs = []
    for (_qi_id, lid), entries in item_label_map.items():
        if lid != label_id or len(entries) < 2:
            continue
        # Compare ALL annotator pairs, not just the first two
        for (_, v1_raw), (_, v2_raw) in combinations(entries, 2):
            v1 = _normalize_value(v1_raw)
            v2 = _normalize_value(v2_raw)
            pairs.append((v1, v2))
            all_values.extend([v1, v2])

    if not pairs:
        return None

    n = len(pairs)
    categories = list(set(all_values))

    # Observed agreement
    p_o = sum(1 for v1, v2 in pairs if v1 == v2) / n

    # Expected agreement
    p_e = 0
    for cat in categories:
        p1 = sum(1 for v1, _ in pairs if v1 == cat) / n
        p2 = sum(1 for _, v2 in pairs if v2 == cat) / n
        p_e += p1 * p2

    if p_e >= 1:
        return 1.0
    return (p_o - p_e) / (1 - p_e)


def _annotator_pair_agreement(item_label_map):
    """Calculate agreement between each pair of annotators."""
    from collections import defaultdict
    from itertools import combinations

    from accounts.models.user import User

    pair_data = defaultdict(lambda: {"agree": 0, "total": 0})

    for (_qi_id, _lid), entries in item_label_map.items():
        if len(entries) < 2:
            continue
        for (a1_id, v1), (a2_id, v2) in combinations(entries, 2):
            key = tuple(sorted([str(a1_id), str(a2_id)]))
            pair_data[key]["total"] += 1
            if _normalize_value(v1) == _normalize_value(v2):
                pair_data[key]["agree"] += 1

    # "None" stands for a score that has no person.
    people = {person for pair in pair_data for person in pair} - {"None"}
    names = {
        str(pk): name or email
        for pk, name, email in User.objects.filter(id__in=people).values_list(
            "id", "name", "email"
        )
    }

    result = []
    for (a1, a2), data in pair_data.items():
        pct = data["agree"] / data["total"] if data["total"] > 0 else 0
        result.append(
            {
                "annotator_1_id": a1,
                "annotator_2_id": a2,
                "annotator_1_name": names.get(a1),
                "annotator_2_name": names.get(a2),
                "agreement_pct": round(pct, 3),
                "total_comparisons": data["total"],
            }
        )

    return result


# ---------------------------------------------------------------------------
# Field mapping: canonical snake_case field IDs → Django ORM field names.
# This serves as an allowlist; unmapped fields are rejected.
# ---------------------------------------------------------------------------
FIELD_MAPPING = {
    QueueItemSourceType.TRACE.value: {
        # Snake_case (primary)
        "trace_id": "id",
        "trace_name": "name",
        "node_type": "node_type",  # annotated from root span
        "user_id": "user_id",  # annotated from root span
        "project_name": "project__name",
        "name": "name",
        "input": "input",
        "output": "output",
        "error": "error",
        "tags": "tags",
        "status": "status",  # annotated from root span
        "created_at": "created_at",
        "project__name": "project__name",
    },
    QueueItemSourceType.OBSERVATION_SPAN.value: {
        # Snake_case (primary)
        "trace_id": "trace_id",
        "trace_name": "trace__name",  # trace's name via FK
        "node_type": "observation_type",
        # CH-derived-dimensions cutover (DESIGN §4.3): EndUser moved to CH, so
        # the old ``end_user__user_id`` FK join into ``tracer_enduser`` is gone.
        # ``user_id`` is now an annotation (see ``_annotate_span_for_rules``) that
        # resolves the span's OWN ``end_user_id`` soft-id through the CH dict.
        "user_id": "user_id",  # annotated from the span's own end_user_id
        "project_name": "project__name",
        "name": "name",
        "observation_type": "observation_type",
        "input": "input",
        "output": "output",
        "model": "model",
        "provider": "provider",
        "status": "status",  # direct field on span
        "created_at": "created_at",
        "project__name": "project__name",
    },
    QueueItemSourceType.TRACE_SESSION.value: {
        # Snake_case (primary)
        "duration": "duration_seconds",  # annotated
        "total_cost": "total_cost",  # annotated
        "start_time": "start_time",  # annotated
        "end_time": "end_time",  # annotated
        "user_id": "user_id",  # annotated
        "project_name": "project__name",
        "name": "name",
        "created_at": "created_at",
        "project__name": "project__name",
    },
    QueueItemSourceType.CALL_EXECUTION.value: {
        # Snake_case (primary)
        "status": "status",
        "persona": "call_metadata__rowData__persona",
        "agent_definition": "test_execution__agent_definition__name",
        "call_type": "simulation_call_type",
        "simulation_call_type": "simulation_call_type",
        "duration_seconds": "duration_seconds",
        "overall_score": "overall_score",
        "created_at": "created_at",
    },
    QueueItemSourceType.DATASET_ROW.value: {
        # Snake_case (primary)
        "dataset_name": "dataset__name",
        "order": "order",
        "created_at": "created_at",
        "dataset__name": "dataset__name",
    },
    QueueItemSourceType.PROTOTYPE_RUN.value: {
        "name": "name",
        "model": "model",
        "status": "status",
        "created_at": "created_at",
    },
}

# ORM field names that require queryset annotation (not stored on model).
_NEEDS_ANNOTATION = {
    QueueItemSourceType.TRACE.value: {"node_type", "status", "user_id"},
    # ``user_id`` is annotated post EndUser→CH cutover (DESIGN §4.3): it used to
    # be a direct ``end_user__user_id`` FK-join filter, now it is resolved from
    # the span's own ``end_user_id`` via the CH dict.
    QueueItemSourceType.OBSERVATION_SPAN.value: {"user_id"},
    QueueItemSourceType.TRACE_SESSION.value: {
        "duration_seconds",
        "total_cost",
        "start_time",
        "end_time",
        "user_id",
    },
}


def _annotate_for_rules(qs, source_type, needed_orm_fields):
    """Add computed-field annotations that rule conditions require."""
    annotatable = _NEEDS_ANNOTATION.get(source_type, set())
    to_annotate = needed_orm_fields & annotatable
    if not to_annotate:
        return qs

    if source_type == QueueItemSourceType.TRACE.value:
        return _annotate_trace_for_rules(qs, to_annotate)
    if source_type == QueueItemSourceType.OBSERVATION_SPAN.value:
        return _annotate_span_for_rules(qs, to_annotate)
    if source_type == QueueItemSourceType.TRACE_SESSION.value:
        return _annotate_session_for_rules(qs, to_annotate)
    return qs


def _annotate_trace_for_rules(qs, fields):
    """Annotate Trace queryset with computed fields derived from root spans.

    ``user_id`` is the CH-derived-dimensions cutover (DESIGN §4.3). The old
    annotation traversed the PG ``end_user`` FK
    (``Subquery(root_span_qs.values("end_user__user_id"))``); EndUser now lives
    in CH, so the FK target ``tracer_enduser`` is gone. We keep the EXACT same
    correlated ``Subquery(root_span_qs...)`` shape — so the annotation stays lazy
    and the downstream ``qs.filter(user_id__…)`` / ``exclude`` rule loop, the
    ``qs[:cap+1]`` capped scan, and ``rules_applied`` accounting are untouched —
    but swap the FK column for the span's OWN ``end_user_id`` soft-id mapped
    through a CASE that carries the CH ``end_users_dict`` label (built once,
    bounded by enduser count, NOT by trace count). See ``_user_id_label_case``.
    """
    from django.db.models import (
        Case,
        CharField,
        Exists,
        OuterRef,
        Subquery,
        Value,
        When,
    )

    from tracer.models.observation_span import ObservationSpan

    root_span_qs = ObservationSpan.objects.filter(
        trace_id=OuterRef("id"), parent_span_id__isnull=True
    )

    if "node_type" in fields:
        qs = qs.annotate(
            node_type=Case(
                When(
                    Exists(root_span_qs),
                    then=Subquery(root_span_qs.values("observation_type")[:1]),
                ),
                default=Value("unknown"),
                output_field=CharField(),
            )
        )

    if "status" in fields:
        qs = qs.annotate(
            status=Case(
                When(
                    Exists(root_span_qs.filter(status="ERROR")),
                    then=Value("ERROR"),
                ),
                When(
                    Exists(root_span_qs.filter(status="OK")),
                    then=Value("OK"),
                ),
                default=Value("UNSET"),
                output_field=CharField(),
            )
        )

    if "user_id" in fields:
        # Distinct end_user_ids reachable from these traces' root spans (bounded
        # by enduser count). dictGet their labels and fold into a CASE the
        # correlated subquery evaluates per root span — matching the OLD
        # ``root_span_qs.values("end_user__user_id")[:1]`` exactly: no added
        # order_by / null-exclusion, so it picks the SAME arbitrary root span and
        # yields NULL on a null/orphan end_user_id, just as the FK join did.
        end_user_ids = (
            ObservationSpan.objects.filter(
                trace_id__in=qs.values("id"), parent_span_id__isnull=True
            )
            .exclude(end_user_id__isnull=True)
            .values_list("end_user_id", flat=True)
            .distinct()
        )
        label_case = _user_id_label_case(end_user_ids)
        qs = qs.annotate(
            user_id=Subquery(
                root_span_qs.annotate(_uid_label=label_case).values("_uid_label")[:1]
            )
        )

    return qs


def _annotate_span_for_rules(qs, fields):
    """Annotate an ObservationSpan queryset with ``user_id`` (CH cutover).

    OLD: the span rule used ``user_id`` as a DIRECT FK-join filter
    (``end_user__user_id`` → ``tracer_enduser.user_id``). After EndUser→CH that
    table is gone (DESIGN §4.3). The entity here IS the span, so unlike the
    trace/session paths there is no correlation: we annotate ``user_id`` directly
    from the span's OWN ``end_user_id`` column via a CASE that carries the CH
    ``end_users_dict`` label (bounded by enduser count). The annotated
    ``user_id`` is a normal CharField, so the downstream filter loop, cap scan,
    and accounting are unchanged.

    NULL fidelity: a span with NULL ``end_user_id`` → no CASE arm → NULL (old
    inner FK join produced no/NULL match → the row was filtered/NULL the same
    way); an orphan ``end_user_id`` (missing dict key) → NULL via the CASE
    default (old FK miss → NULL too).
    """
    if "user_id" not in fields:
        return qs

    from tracer.models.observation_span import ObservationSpan  # noqa: F401

    end_user_ids = (
        qs.exclude(end_user_id__isnull=True)
        .values_list("end_user_id", flat=True)
        .distinct()
    )
    label_case = _user_id_label_case(end_user_ids)
    return qs.annotate(user_id=label_case)


def _annotate_session_for_rules(qs, fields):
    """Annotate TraceSession queryset with aggregate stats from spans."""
    from django.db.models import (
        DurationField,
        ExpressionWrapper,
        F,
        FloatField,
        OuterRef,
        Subquery,
        Sum,
    )
    from django.db.models.functions import Coalesce

    from tracer.models.observation_span import ObservationSpan

    spans_qs = ObservationSpan.objects.filter(trace__session_id=OuterRef("id"))

    # start_time and end_time are also needed internally for duration
    need_start = "start_time" in fields or "duration_seconds" in fields
    need_end = "end_time" in fields or "duration_seconds" in fields

    if need_start:
        qs = qs.annotate(
            start_time=Subquery(
                spans_qs.order_by("start_time").values("start_time")[:1]
            )
        )

    if need_end:
        qs = qs.annotate(
            end_time=Subquery(spans_qs.order_by("-end_time").values("end_time")[:1])
        )

    if "duration_seconds" in fields:
        qs = qs.annotate(
            _session_duration=ExpressionWrapper(
                F("end_time") - F("start_time"),
                output_field=DurationField(),
            ),
        )

    if "total_cost" in fields:
        qs = qs.annotate(
            total_cost=Coalesce(
                Subquery(
                    spans_qs.values("trace__session_id")
                    .annotate(_total=Sum("cost", output_field=FloatField()))
                    .values("_total")[:1]
                ),
                0.0,
            )
        )

    if "user_id" in fields:
        # CH-derived-dimensions cutover (DESIGN §4.3). OLD:
        # ``spans_qs.exclude(end_user__isnull=True).order_by("start_time")
        #   .values("end_user__user_id")[:1]`` — first non-null-enduser span by
        # start_time, then the FK label. We keep that EXACT correlated shape
        # (exclude + order_by + ``[:1]``) so the picked span is identical, and
        # the annotation stays a lazy Subquery (cap/accounting untouched); only
        # the FK-label column is swapped for the span's OWN ``end_user_id`` mapped
        # through a CASE carrying the CH ``end_users_dict`` label (bounded by
        # enduser count). ``end_user__isnull`` → ``end_user_id__isnull`` is a
        # column NULL check, NOT an FK join.
        end_user_ids = (
            ObservationSpan.objects.filter(trace__session_id__in=qs.values("id"))
            .exclude(end_user_id__isnull=True)
            .values_list("end_user_id", flat=True)
            .distinct()
        )
        label_case = _user_id_label_case(end_user_ids)
        qs = qs.annotate(
            user_id=Subquery(
                spans_qs.exclude(end_user_id__isnull=True)
                .order_by("start_time")
                .annotate(_uid_label=label_case)
                .values("_uid_label")[:1]
            )
        )

    return qs


def _user_id_label_case(end_user_ids):
    """Build a Django ``Case`` mapping a span's ``end_user_id`` → its CH
    ``user_id`` label, for the EndUser reads cutover (DESIGN §4.3).

    ``end_user_ids`` is an iterable (typically a lazy ``ValuesList`` queryset) of
    the DISTINCT non-null ``end_user_id``s reachable from the queryset's spans —
    bounded by enduser count, NOT by trace/session count, so the resulting CASE
    stays small even on a million-row span scan. The labels are fetched from CH
    ``end_users`` in ONE batched lookup and folded into
    ``When(end_user_id=eu, then=Value(label))`` arms.

    Used INSIDE a correlated ``Subquery`` over the spans (``.annotate(...)
    .values(...)[:1]``), so the host annotation stays lazy — the cap-and-scan
    machinery in ``_evaluate_rule_inner`` is preserved.

    NULL fidelity vs the old ``end_user__user_id`` FK join:
      • a span whose ``end_user_id`` is NULL → no ``When`` matches → CASE
        ``default=None`` → NULL (old FK was NULL too).
      • a span whose ``end_user_id`` is an ORPHAN (no dict row — possible under
        ``db_constraint=False``) → ``dictGetOrNull`` returned ``None`` →
        we emit NO arm for it → CASE default → NULL (old FK miss → NULL too).
    Both reproduce the old subquery's NULL exactly.
    """
    from django.db.models import Case, CharField, Value, When

    from tracer.services.clickhouse.v2.end_user_dict_reader import resolve_user_ids

    ids = list(end_user_ids)
    label_by_end_user = resolve_user_ids(ids)

    whens = []
    for end_user_id in ids:
        label = label_by_end_user.get(str(end_user_id))
        if label is None:
            # Orphan / missing dict key → leave to default=None (FK-miss → NULL).
            continue
        whens.append(When(end_user_id=end_user_id, then=Value(label)))

    if not whens:
        # No resolvable labels → a constant-NULL CharField, so the subquery still
        # yields NULL for every span (identical to an all-NULL FK join).
        return Value(None, output_field=CharField())

    return Case(*whens, default=Value(None), output_field=CharField())


RULE_TRIGGER_INTERVALS = {
    AutomationRuleTriggerFrequency.HOURLY.value: timedelta(hours=1),
    AutomationRuleTriggerFrequency.DAILY.value: timedelta(days=1),
    AutomationRuleTriggerFrequency.WEEKLY.value: timedelta(weeks=1),
    # Calendar-month scheduling is handled as a due check from an hourly
    # scheduler. Thirty days keeps the rule deterministic without pulling in a
    # new date arithmetic dependency.
    AutomationRuleTriggerFrequency.MONTHLY.value: timedelta(days=30),
}

# Cutoff between "process inline in the HTTP request" and "hand to Temporal".
# A capped dry-run with this cap is the cheap peek used to decide; with the
# ``[:cap+1]`` count fix in place the peek is sub-100ms even on million-row
# tables. Tuned for "user clicks Run, gets answer in <2s" while still keeping
# auto-assign + finalize work bounded enough to fit inside an HTTP timeout.
RULE_RUN_SYNC_THRESHOLD = 500

# Automation writes are intentionally bounded. The limit counts the items one
# run adds: matches that are already in the queue or outside the rule's sample
# do not use it up. A run with more new items adds this many and reports
# ``truncated``; the next run continues with the rest.
AUTOMATION_RULE_MATCH_LIMIT = 10_000
AUTOMATION_RULE_MATCH_LIMIT_ERROR = (
    "Automation rules support at most 10,000 matching items per run. "
    "This rule matched more than 10,000 items, so nothing was added. "
    "Narrow the filters or shorten the time range and run it again."
)


def is_automation_rule_due(rule, now=None):
    """Return True when a non-manual automation rule should run."""
    frequency = getattr(rule, "trigger_frequency", None)
    if not frequency or frequency == AutomationRuleTriggerFrequency.MANUAL.value:
        return False

    interval = RULE_TRIGGER_INTERVALS.get(frequency)
    if interval is None:
        logger.warning(
            "automation_rule_unknown_frequency",
            rule_id=str(rule.pk),
            trigger_frequency=frequency,
        )
        return False

    if rule.last_triggered_at is None:
        return True

    from django.utils import timezone as tz

    now = now or tz.now()
    # last_triggered_at is written when a run ends and the check comes once an
    # hour, so a full interval is never over at the next check.
    return now - rule.last_triggered_at >= interval - timedelta(minutes=30)


def _organization_default_workspace(organization_id, *, using=None):
    """The organization's active default workspace, or None."""
    from accounts.models.workspace import Workspace

    if not organization_id:
        return None
    return (
        Workspace.no_workspace_objects.using(using)
        .filter(organization_id=organization_id, is_active=True, is_default=True)
        .first()
    )


def _queue_scope_workspace(queue, *, using=None):
    """The live workspace whose rule decides what ``queue`` may reach, or None."""
    from accounts.models.workspace import Workspace

    if not queue or not getattr(queue, "organization_id", None):
        return None
    if not queue.workspace_id:
        return _organization_default_workspace(queue.organization_id, using=using)
    return (
        Workspace.no_workspace_objects.using(using)
        .filter(
            pk=queue.workspace_id,
            organization_id=queue.organization_id,
            is_active=True,
        )
        .first()
    )


def _queue_source_workspace_q(workspace, field="workspace"):
    """Rows whose ``field`` lies in ``workspace`` by the managers' rule."""
    from tfc.utils.tenant_scope import workspace_scope_q

    if workspace is None:
        return Q(pk__in=[])
    return workspace_scope_q(workspace, field)


def _live_queue_workspace(queue, *, user=None, require_actor=False, using=None):
    """The queue's live scope workspace (:func:`_queue_scope_workspace`) or None."""
    from types import SimpleNamespace

    from tfc.utils.tenant_scope import scope_to_caller

    workspace = _queue_scope_workspace(queue, using=using)
    if workspace is None:
        return None
    if require_actor or user is not None:
        allowed = scope_to_caller(
            type(queue)
            .no_workspace_objects.using(using)
            .filter(
                pk=queue.pk,
                workspace_id=queue.workspace_id,
            ),
            SimpleNamespace(
                user=user,
                organization=queue.organization,
                workspace=workspace,
            ),
        ).exists()
        if not allowed:
            return None
    return workspace


def _queue_workspace_is_live(queue, *, user=None, require_actor=False, using=None):
    """Whether ``queue`` has a live scope workspace, open to the actor if given."""
    return (
        _live_queue_workspace(
            queue, user=user, require_actor=require_actor, using=using
        )
        is not None
    )


def automation_rule_scope_is_allowed(
    queue,
    source_type,
    conditions,
    *,
    user=None,
    require_actor=False,
    using=None,
):
    """Validate every scope locator and queue binding, including saved old rules."""
    from django.core.exceptions import ValidationError

    from model_hub.models.develop_dataset import Dataset
    from simulate.models import AgentDefinition
    from tracer.models.project import Project

    workspace = _live_queue_workspace(
        queue, user=user, require_actor=require_actor, using=using
    )
    if workspace is None:
        return False
    if not queue.is_default:
        if queue.dataset_id and source_type not in ("dataset_row", "prototype_run"):
            return False
        if queue.project_id and source_type not in _CH_NATIVE_SOURCE_TYPES:
            return False
        if queue.agent_definition_id and source_type != "call_execution":
            return False
    if conditions is not None and not isinstance(conditions, dict):
        return False
    scope = (conditions or {}).get("scope") or {}
    if not isinstance(scope, dict) or set(scope) - {
        "dataset_id",
        "project_id",
        "agent_definition_id",
        "is_voice_call",
        "remove_simulation_calls",
    }:
        return False
    scope_models = {
        "dataset_id": (Dataset, queue.dataset_id),
        "project_id": (
            (AgentDefinition, queue.agent_definition_id)
            if source_type == "call_execution"
            else (Project, queue.project_id)
        ),
        "agent_definition_id": (AgentDefinition, queue.agent_definition_id),
    }
    try:
        for key, (model, binding) in scope_models.items():
            selected = scope.get(key)
            if key in scope and not selected:
                return False
            for source_id in {str(v) for v in (selected, binding) if v}:
                if (
                    not model.no_workspace_objects.using(using)
                    .filter(
                        _queue_source_workspace_q(workspace),
                        pk=source_id,
                        organization_id=queue.organization_id,
                        deleted=False,
                    )
                    .exists()
                ):
                    return False
        if (
            source_type == "call_execution"
            and scope.get("agent_definition_id")
            and scope.get("project_id")
        ):
            if str(scope["agent_definition_id"]) != str(scope["project_id"]):
                return False
    except (ValidationError, ValueError, TypeError):
        return False
    return True


def _automation_rule_actor(queue, user):
    """Reload run authority; ownership-only helpers must never substitute for it."""
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError

    from model_hub.models.annotation_queues import (
        AnnotationQueueAnnotator,
        user_has_annotation_queue_admin_access,
    )

    if user is None or not getattr(user, "pk", None):
        return None
    try:
        actor = get_user_model().objects.filter(pk=user.pk, is_active=True).first()
    except (ValidationError, ValueError, TypeError):
        return None
    if actor is None or not _queue_workspace_is_live(
        queue, user=actor, require_actor=True
    ):
        return None
    if user_has_annotation_queue_admin_access(queue, actor):
        return actor
    membership = AnnotationQueueAnnotator.no_workspace_objects.filter(
        queue_id=queue.pk, user=actor, deleted=False
    ).first()
    if membership and AnnotatorRole.MANAGER.value in membership.normalized_roles:
        return actor
    return None


def _automation_actor_refusal(rule):
    logger.warning(
        "automation_rule_actor_refused",
        rule_id=str(rule.pk),
        reason=AUTOMATION_RULE_ACTOR_CODE,
    )
    return {
        "matched": 0,
        "added": 0,
        "duplicates": 0,
        "error": AUTOMATION_RULE_ACTOR_ERROR,
    }


def _automation_scope_refusal(rule):
    logger.warning(
        "automation_rule_scope_refused",
        rule_id=str(rule.pk),
        reason=AUTOMATION_RULE_SCOPE_CODE,
    )
    return {
        "matched": 0,
        "added": 0,
        "duplicates": 0,
        "error": AUTOMATION_RULE_SCOPE_ERROR,
    }


def automation_rule_entitlement_check(rule, *, cache=None):
    """Apply create's optional EE quota policy to an existing rule."""
    org_id = str(rule.organization_id)
    if cache is not None and org_id in cache:
        return cache[org_id]
    try:
        import tfc.ee_gates
        from model_hub.models.annotation_queues import AutomationRule

        get_entitlement_service = getattr(tfc.ee_gates, "get_entitlement_service", None)
        if get_entitlement_service is None:
            raise ImportError("entitlement service unavailable")
        entitlements = get_entitlement_service()
        current_count = (
            AutomationRule.no_workspace_objects.filter(
                organization_id=rule.organization_id,
                deleted=False,
            )
            .exclude(pk=rule.pk)
            .count()
        )
        check = entitlements.can_create(org_id, "automation_rules", current_count)
    except ImportError:
        check = None
    if cache is not None:
        cache[org_id] = check
    return check


def _update_rule_stats(rule, added=0, *, keep_watermark=False):
    """Atomically bump trigger_count, routed_count + last_triggered_at on the rule.

    ``keep_watermark`` leaves ``last_triggered_at`` as it is, so the rule stays
    due and its next run reads the same window again.
    """
    from django.db.models import F
    from django.utils import timezone as tz

    AutomationRule = type(rule)
    changes = {
        "trigger_count": F("trigger_count") + 1,
        "routed_count": F("routed_count") + added,
    }
    if not keep_watermark:
        changes["last_triggered_at"] = tz.now()
    AutomationRule.no_workspace_objects.filter(pk=rule.pk).update(**changes)
    rule.refresh_from_db(fields=["last_triggered_at", "trigger_count", "routed_count"])


def _automation_receipt_scope(rule, project_id=None):
    scope = (rule.conditions or {}).get("scope") or {}
    if rule.source_type in _CH_NATIVE_SOURCE_TYPES:
        queue_proj = getattr(rule.queue, "project_id", None) if rule.queue_id else None
        return str(
            project_id or scope.get("project_id") or rule.project_id or queue_proj or ""
        )
    if rule.source_type in ("dataset_row", "prototype_run"):
        queue_ds = getattr(rule.queue, "dataset_id", None) if rule.queue_id else None
        return str(scope.get("dataset_id") or queue_ds or "")
    queue_agent = (
        getattr(rule.queue, "agent_definition_id", None) if rule.queue_id else None
    )
    return str(
        scope.get("agent_definition_id") or scope.get("project_id") or queue_agent or ""
    )


def _automation_receipted_ids(rule, source_ids, project_id=None):
    from model_hub.models.annotation_queues import AutomationRuleReceipt

    return set(
        AutomationRuleReceipt.objects.filter(
            rule=rule,
            source_type=rule.source_type,
            source_scope=_automation_receipt_scope(rule, project_id),
            source_id__in=[str(value) for value in source_ids],
        ).values_list("source_id", flat=True)
    )


def _record_automation_receipts(rule, source_ids, project_id=None):
    from model_hub.models.annotation_queues import AutomationRuleReceipt

    AutomationRuleReceipt.objects.bulk_create(
        [
            AutomationRuleReceipt(
                rule=rule,
                source_type=rule.source_type,
                source_scope=_automation_receipt_scope(rule, project_id),
                source_id=str(source_id),
            )
            for source_id in set(source_ids)
        ],
        ignore_conflicts=True,
    )


def _finalize_automation_items(rule, created_items):
    """Mirror the post-create work the manual ``add-items`` flow does.

    - Run auto-assign (round_robin / load_balanced strategies).
    - Materialize per-annotator ``QueueItemAssignment`` rows when the queue
      uses ``auto_assign``.
    - Re-activate the queue if it was COMPLETED so newly added items don't
      get rejected at submit time.

    Without this, recurring rules can pile items into a queue that's still
    flagged COMPLETED and annotators see nothing change.
    """
    if not created_items:
        return

    from model_hub.models.annotation_queues import (
        QueueItem,
        QueueItemAssignment,
        active_queue_annotators,
        annotation_queue_role_q,
    )
    from model_hub.models.choices import AnnotationQueueStatusChoices

    queue = rule.queue
    if queue.assignment_strategy != "manual":
        auto_assign_items(queue, created_items)
        # Persist the assigned_to ids the helper just stamped on the
        # in-memory objects.
        QueueItem.objects.bulk_update(
            created_items, ["assigned_to"], batch_size=_DEADLINE_BULK_BATCH_SIZE
        )
    elif queue.auto_assign:
        member_ids = list(
            active_queue_annotators(queue)
            .filter(annotation_queue_role_q(AnnotatorRole.ANNOTATOR.value))
            .values_list("user_id", flat=True)
            .distinct()
        )
        if member_ids:
            QueueItemAssignment.objects.bulk_create(
                [
                    QueueItemAssignment(queue_item=item, user_id=uid)
                    for item in created_items
                    for uid in member_ids
                ],
                ignore_conflicts=True,
            )

    if queue.status == AnnotationQueueStatusChoices.COMPLETED.value:
        queue.status = AnnotationQueueStatusChoices.ACTIVE.value
        queue.save(update_fields=["status", "updated_at"])


def _normalize_filter_payload(filters):
    """Keep queue rule filters in the canonical snake_case API shape."""
    normalized = []
    for item in filters or []:
        column_id = item.get("column_id")
        if not column_id:
            continue
        config = item.get("filter_config") or {}
        filter_config = {
            "filter_type": config.get("filter_type"),
            "filter_op": config.get("filter_op"),
            "filter_value": config.get("filter_value"),
        }
        col_type = config.get("col_type")
        if col_type:
            filter_config["col_type"] = col_type
        normalized.append(
            {
                "column_id": column_id,
                "filter_config": filter_config,
                **(
                    {"display_name": item.get("display_name")}
                    if item.get("display_name")
                    else {}
                ),
            }
        )
    return normalized


def duration_from_seconds(seconds):
    """A timedelta for ``seconds``.

    Raises ``ValueError``, ``TypeError`` or ``OverflowError`` for text that is
    not a number, inf/nan, or a duration too long for a timedelta.
    """
    number = float(seconds)
    if not math.isfinite(number):
        raise ValueError("duration must be finite")
    return timedelta(seconds=number)


def _coerce_range_value(value):
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return value[0], value[1]
    if isinstance(value, str) and "," in value:
        first, second = value.split(",", 1)
        return first.strip(), second.strip()
    return None, None


def _parse_datetime_value(value):
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S.%fZ"):
        try:
            return datetime.strptime(str(value), fmt)
        except ValueError:
            continue
    return None


def _apply_scalar_filter(qs, field_name, op, value):
    """Apply rule operators to a regular Django field."""
    if op in ("between", "not_between"):
        start, end = _coerce_range_value(value)
        lookup = {f"{field_name}__range": (start, end)}
        if op == "not_between":
            return qs.exclude(**lookup)
        return qs.filter(**lookup)
    if op == "not_in":
        values = value if isinstance(value, list) else [value]
        return qs.exclude(**{f"{field_name}__in": values})
    lookup, use_exclude = _op_to_lookup(field_name, op)
    if not lookup:
        return qs
    if op in ("is_null", "is_not_null"):
        value = True
    if use_exclude:
        return qs.exclude(**{lookup: value})
    return qs.filter(**{lookup: value})


# The six case-insensitive substring/equality operators shared by the
# dataset-table filter and the annotation-queue cell filter. Kept separate from
# _op_to_lookup, whose ``equals``/``not_equals`` map to a case-SENSITIVE exact
# match — do not merge the two maps.
TEXT_FILTER_LOOKUPS = {
    "contains": "__icontains",
    "not_contains": "__icontains",
    "equals": "__iexact",
    "not_equals": "__iexact",
    "starts_with": "__istartswith",
    "ends_with": "__iendswith",
}
_NEGATED_TEXT_OPS = ("not_contains", "not_equals")


def or_text_filter_q(field, op, value):
    """Build a case-insensitive text filter for ``op``, OR-ed across the terms.

    The UI sends a list value for array-typed columns (e.g. ``["C"]``);
    stringifying the whole list yields a Python repr (``"['c']"``) that never
    matches a ``json.dumps`` cell, so match each element instead. ``value`` may
    be a scalar or a list. ``not_contains`` / ``not_equals`` return the De
    Morgan complement (matches none of the terms). Returns ``None`` for an
    unrecognized op so the caller can reject it in its own way.
    """
    lookup = TEXT_FILTER_LOOKUPS.get(op)
    if lookup is None:
        return None
    terms = value if isinstance(value, list) else [value]
    condition = Q()
    for term in terms:
        condition |= Q(**{f"{field}{lookup}": "" if term is None else str(term)})
    if op in _NEGATED_TEXT_OPS:
        return ~condition
    return condition


def _filter_dataset_cells(cells, filter_type, filter_op, filter_value, column_type):
    """Apply one DevelopFilterRow-style filter to a Cell queryset."""
    if filter_type == "number":
        if filter_op in ("between", "not_between"):
            min_val, max_val = _coerce_range_value(filter_value)
            min_val, max_val = float(min_val), float(max_val)
            if column_type == "audio":
                cells = cells.filter(value__regex=r"^https?:\/\/[^\s]+$").annotate(
                    numeric_value=Cast(
                        F("column_metadata__audio_duration_seconds"),
                        output_field=FloatField(),
                    )
                )
            else:
                cells = cells.filter(value__regex=r"^-?\d*\.?\d+$").annotate(
                    numeric_value=Cast("value", FloatField())
                )
            condition = Q(numeric_value__gte=min_val) & Q(numeric_value__lte=max_val)
            if filter_op == "not_between":
                return cells.filter(~condition)
            return cells.filter(condition)

        op_map = {
            "equals": "exact",
            "not_equals": "exact",
            "greater_than": "gt",
            "less_than": "lt",
            "greater_than_or_equal": "gte",
            "less_than_or_equal": "lte",
        }
        lookup = op_map.get(filter_op)
        if not lookup:
            return cells.none()
        if column_type == "audio":
            cells = cells.filter(value__regex=r"^https?:\/\/[^\s]+$").annotate(
                numeric_value=Cast(
                    F("column_metadata__audio_duration_seconds"),
                    output_field=FloatField(),
                )
            )
        else:
            cells = cells.filter(value__regex=r"^-?\d*\.?\d+$").annotate(
                numeric_value=Cast("value", FloatField())
            )
        condition = Q(**{f"numeric_value__{lookup}": float(filter_value)})
        if filter_op == "not_equals":
            return cells.filter(~condition)
        return cells.filter(condition)

    if filter_type in ("text", "array", "categorical"):
        values = filter_value if isinstance(filter_value, list) else [filter_value]
        if filter_op in ("in", "not_in"):
            condition = Q(value__in=[str(v) for v in values])
            if filter_op == "not_in":
                return cells.filter(~condition)
            return cells.filter(condition)
        condition = or_text_filter_q("value", filter_op, values)
        if condition is None:
            return cells.none()
        return cells.filter(condition)

    if filter_type == "boolean":
        value = str(filter_value).lower()
        if value == "true":
            return cells.filter(Q(value__icontains="true") | Q(value__iexact="Passed"))
        if value == "false":
            return cells.filter(Q(value__icontains="false") | Q(value__iexact="Failed"))
        return cells.none()

    if filter_type == "datetime":
        if filter_op in ("between", "not_between"):
            start_raw, end_raw = _coerce_range_value(filter_value)
            start = _parse_datetime_value(start_raw)
            end = _parse_datetime_value(end_raw)
            cells = cells.annotate(datetime_value=Cast("value", DateTimeField()))
            condition = Q()
            if start:
                condition &= Q(datetime_value__gte=start)
            if end:
                condition &= Q(datetime_value__lte=end)
            if filter_op == "not_between":
                return cells.filter(~condition)
            return cells.filter(condition)

        parsed = _parse_datetime_value(filter_value)
        if not parsed:
            return cells.none()
        cells = cells.annotate(datetime_value=Cast("value", DateTimeField()))
        op_map = {
            "equals": Q(datetime_value=parsed),
            "not_equals": Q(datetime_value=parsed),
            "greater_than": Q(datetime_value__gt=parsed),
            "less_than": Q(datetime_value__lt=parsed),
            "greater_than_or_equal": Q(datetime_value__gte=parsed),
            "less_than_or_equal": Q(datetime_value__lte=parsed),
        }
        condition = op_map.get(filter_op)
        if condition is None:
            return cells.none()
        if filter_op == "not_equals":
            return cells.filter(~condition)
        return cells.filter(condition)

    return cells.none()


def _dataset_rule_rows(rule, filters, dataset_id):
    """The rows of a dataset that match a rule's filters, unordered."""
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.services.dataset_row_state import shown_rows

    queue = getattr(rule, "queue", None)
    workspace_id = getattr(queue, "workspace_id", None)
    if queue is not None and workspace_id:
        workspace_q = Q(workspace=queue.workspace)
        if getattr(queue.workspace, "is_default", False):
            workspace_q |= Q(workspace__isnull=True)
        dataset = Dataset.objects.get(
            workspace_q,
            id=dataset_id,
            organization=rule.organization,
            deleted=False,
        )
    else:
        dataset = Dataset.objects.get(
            id=dataset_id,
            organization=rule.organization,
            deleted=False,
        )
    rows = shown_rows(Row.objects.filter(dataset=dataset, deleted=False))
    columns = {
        str(col.id): col
        for col in Column.objects.filter(dataset=dataset, deleted=False)
    }
    all_cells = Cell.objects.filter(
        dataset=dataset,
        row__deleted=False,
        deleted=False,
    )

    for item in filters:
        column_id = str(item.get("column_id"))
        config = item.get("filter_config") or {}
        filter_type = config.get("filter_type")
        filter_op = config.get("filter_op")
        filter_value = config.get("filter_value")
        if not column_id or not filter_type or not filter_op:
            continue

        if column_id in ("order", "created_at"):
            rows = _apply_scalar_filter(rows, column_id, filter_op, filter_value)
            continue
        if column_id in ("dataset_name", "dataset__name"):
            rows = _apply_scalar_filter(rows, "dataset__name", filter_op, filter_value)
            continue

        column = columns.get(column_id)
        if not column:
            logger.warning(
                "automation_rule_dataset_column_not_found",
                rule_id=str(rule.pk),
                column_id=column_id,
                dataset_id=str(dataset_id),
            )
            rows = rows.none()
            break

        matching_cells = _filter_dataset_cells(
            all_cells.filter(column_id=column_id),
            filter_type,
            filter_op,
            filter_value,
            column.data_type,
        )
        rows = rows.filter(id__in=matching_cells.values_list("row_id", flat=True))

    return rows


def _resolve_dataset_rule_ids(rule, filters, dataset_id, cap):
    rows = _dataset_rule_rows(rule, filters, dataset_id).order_by("order", "id")
    # Fetch one bounded sentinel row instead of counting the full filtered
    # queryset.  At or below the cap this is the exact total; above it the
    # cap+1 value is sufficient for the preview's ``truncated`` flag, without
    # an unbounded COUNT(*) on a large dataset.
    candidate_ids = list(rows.values_list("id", flat=True)[: cap + 1])
    truncated = len(candidate_ids) > cap
    ids = candidate_ids[:cap]
    total_matching = len(ids) + (1 if truncated else 0)
    return total_matching, ids


def _iter_keyset_pages(qs, sort_field, *extra, page_size, descending=False):
    """Yield pages of ``(sort value, pk, *extra)`` rows under one read deadline."""
    from tracer.services.clickhouse.read_budget import ReadDeadline

    deadline = ReadDeadline.start(
        getattr(settings, "BULK_SELECTION_DEADLINE_MS", 30_000)
    )
    sign, after = ("-", "lt") if descending else ("", "gt")
    qs = qs.order_by(f"{sign}{sort_field}", f"{sign}pk")
    boundary = Q()
    while True:
        deadline.remaining_ms(floor_ms=1)
        page = list(
            qs.filter(boundary).values_list(sort_field, "pk", *extra)[:page_size]
        )
        if page:
            yield page
        if len(page) < page_size:
            return
        value, pk = page[-1][:2]
        boundary = Q(**{f"{sort_field}__{after}": value}) | Q(
            **{sort_field: value, f"pk__{after}": pk}
        )


def _queue_run_result(rule, batch, *, added, lost=0):
    """One run's counts; ``lost`` items were added by someone else meanwhile."""
    from model_hub.services.automation_destinations import rule_sampling_rate

    result = {
        "matched": batch.matched,
        "added": added,
        "duplicates": batch.duplicates + lost,
    }
    if rule_sampling_rate(rule) < 100:
        result["sampled"] = batch.sampled
    if batch.truncated:
        result["truncated"] = True
    return result


def _preview_queue_run(rule, source_ids, total_matching):
    """Dry-run counts, with the size of the sample when the rule takes one."""
    from model_hub.services.automation_destinations import (
        rule_sampling_rate,
        sample_rule_ids,
    )

    result = _add_source_ids_to_queue(rule, source_ids, total_matching, dry_run=True)
    if rule_sampling_rate(rule) < 100:
        result["sampled"] = len(sample_rule_ids(rule, source_ids))
    return result


def _queued_source_ids(rule, source_ids, project_id):
    """The ``source_ids`` that already have an item in the rule's queue."""
    from model_hub.models.annotation_queues import PROJECT_SCOPED_QUEUE_FKS, QueueItem

    fk_field = get_fk_field_name(rule.source_type)
    # Collector IDs are unique only within a project: dedup on (project, id)
    # so another project's copy is neither a duplicate nor counted as created
    # here.
    identity = {f"{fk_field}_id__in": source_ids}
    if fk_field in PROJECT_SCOPED_QUEUE_FKS:
        identity["project_id"] = project_id
    keep_added_items(rule.queue, **identity)
    return {
        str(source_id)
        for source_id in QueueItem.objects.filter(
            queue=rule.queue,
            deleted=False,
            **identity,
        ).values_list(f"{fk_field}_id", flat=True)
    }


def _select_queue_batch(rule, pages, *, cap, project_id=None):
    """At most ``cap`` sampled matches that are not in the rule's queue yet."""
    from model_hub.services.automation_destinations import (
        sample_rule_ids,
        select_rule_batch,
    )

    def route_page(ids):
        sampled = sample_rule_ids(rule, ids)
        queued = _queued_source_ids(rule, sampled, project_id) if sampled else set()
        return len(ids), sampled, [sid for sid in sampled if sid not in queued]

    return select_rule_batch(rule, pages, route_page, cap=cap)


def _add_batch_to_queue(rule, batch, project_id=None):
    result = _add_source_ids_to_queue(
        rule, batch.ids, len(batch.ids), project_id=project_id
    )
    return _queue_run_result(
        rule, batch, added=result["added"], lost=result["duplicates"]
    )


def _add_source_ids_to_queue(
    rule, source_ids, total_matching, dry_run=False, project_id=None
):
    fk_field = get_fk_field_name(rule.source_type)
    if not fk_field:
        return {"matched": 0, "added": 0, "duplicates": 0, "error": "Invalid FK field"}

    if dry_run:
        result = {"matched": total_matching, "added": 0, "duplicates": 0}
        # Propagate truncation from the resolver so the manual-run endpoint's
        # peek can branch sync vs async. Without this, filter-mode dry-runs
        # always reported ``truncated`` absent and every run took the sync
        # path (regression from before the sync/async split).
        if total_matching > len(source_ids):
            result["truncated"] = True
        return result

    # A run passes its whole batch, which is already within the limit. Refuse
    # an incomplete one before any queue read/write.
    if total_matching > len(source_ids):
        return {
            "matched": total_matching,
            "added": 0,
            "duplicates": 0,
            "truncated": True,
            "error": AUTOMATION_RULE_MATCH_LIMIT_ERROR,
        }

    from model_hub.models.annotation_queues import QueueItem

    candidate_ids = list(dict.fromkeys(source_ids))
    existing_source_ids = _queued_source_ids(rule, candidate_ids, project_id)

    max_order = (
        QueueItem.objects.filter(queue=rule.queue, deleted=False)
        .order_by("-order")
        .values_list("order", flat=True)
        .first()
    ) or 0

    items_to_create = []
    for source_id in candidate_ids:
        if str(source_id) in existing_source_ids:
            continue
        max_order += 1
        items_to_create.append(
            QueueItem(
                queue=rule.queue,
                source_type=rule.source_type,
                organization=rule.organization,
                workspace=rule.queue.workspace,
                project_id=project_id,
                order=max_order,
                **{f"{fk_field}_id": source_id},
            )
        )

    created_items = []
    if items_to_create:
        QueueItem.objects.bulk_create(items_to_create, ignore_conflicts=True)
        # Query the UUIDs we generated, not merely matching source IDs: another
        # rule can win a queue uniqueness race and must not inflate our count.
        created_items = list(
            QueueItem.objects.filter(
                queue=rule.queue,
                deleted=False,
                pk__in=[item.pk for item in items_to_create],
            )
        )
        if created_items:
            _finalize_automation_items(rule, created_items)

    added = len(created_items)
    duplicates = len(candidate_ids) - added

    _update_rule_stats(rule, added=added)
    return {
        "matched": total_matching,
        "added": added,
        "duplicates": duplicates,
    }


AUTOMATION_RULE_DATASET_SCOPE_ERROR = (
    "Selected dataset is not accessible in this queue's workspace."
)


def dataset_in_queue_scope(
    dataset_id: Any,
    *,
    organization_id: Any,
    workspace: Any | None = None,
) -> bool:
    """Whether ``dataset_id`` names an active dataset visible to a queue in
    ``organization_id`` and ``workspace``.

    Uses ``Dataset.no_workspace_objects`` so the queue's own organization and
    workspace govern regardless of ambient thread-local workspace context
    (including scheduled rule workers with no bound workspace). A non-default
    workspace sees only its own datasets; a default workspace also sees legacy
    null-workspace datasets in the same organization; a null-workspace queue
    sees only legacy null-workspace or default-workspace datasets in its
    organization. Fails closed when ``organization_id`` or ``dataset_id`` is
    missing or invalid, or when ``workspace`` belongs to a different
    organization.
    """
    if not dataset_id or not organization_id:
        return False

    import uuid

    try:
        dataset_uuid = uuid.UUID(str(dataset_id))
    except (TypeError, ValueError):
        return False

    from model_hub.models.develop_dataset import Dataset
    from tfc.utils.base_model import workspace_scope_q

    queryset = Dataset.no_workspace_objects.filter(
        id=dataset_uuid,
        organization_id=organization_id,
        deleted=False,
    )
    if workspace is not None:
        ws_org_id = getattr(workspace, "organization_id", None)
        if ws_org_id is None or str(ws_org_id) != str(organization_id):
            return False
        queryset = queryset.filter(workspace_scope_q(Dataset, workspace))
    else:
        default_workspace_q = Q(
            workspace__is_default=True,
            workspace__organization_id=organization_id,
        )
        queryset = queryset.filter(Q(workspace__isnull=True) | default_workspace_q)
    return bool(queryset.exists())


def _evaluate_filter_mode_rule(
    rule, filters, scope, dry_run=False, user=None, cap=1000
):
    filters = _normalize_filter_payload(filters)
    source_type = rule.source_type
    queue = rule.queue
    queue_scope_locked = not getattr(queue, "is_default", False)

    if source_type == QueueItemSourceType.DATASET_ROW.value:
        # Custom queues stay scoped to their configured source. Default queues
        # are only the landing place for direct annotations, so rules may add
        # items from another selected source.
        scope_dataset_id = scope.get("dataset_id")
        if (
            queue_scope_locked
            and queue.dataset_id
            and scope_dataset_id
            and str(scope_dataset_id) != str(queue.dataset_id)
        ):
            return {
                "matched": 0,
                "added": 0,
                "duplicates": 0,
                "error": "rule scope dataset_id must match the queue's bound dataset",
            }
        dataset_id = (
            queue.dataset_id
            if queue_scope_locked and queue.dataset_id
            else scope_dataset_id or queue.dataset_id
        )
        if not dataset_id:
            return {
                "matched": 0,
                "added": 0,
                "duplicates": 0,
                "error": "dataset_id is required for dataset row filters",
            }
        queue_org_id = getattr(queue, "organization_id", None)
        rule_org_id = getattr(rule, "organization_id", None)
        queue_workspace = (
            queue.workspace if getattr(queue, "workspace_id", None) else None
        )
        if (
            not queue_org_id
            or (rule_org_id and str(rule_org_id) != str(queue_org_id))
            or not dataset_in_queue_scope(
                dataset_id,
                organization_id=queue_org_id,
                workspace=queue_workspace,
            )
        ):
            logger.warning(
                "automation_rule_dataset_out_of_scope",
                rule_id=str(rule.pk),
                queue_id=str(getattr(queue, "pk", "")),
                dataset_id=str(dataset_id),
            )
            return {
                "matched": 0,
                "added": 0,
                "duplicates": 0,
                "error": AUTOMATION_RULE_DATASET_SCOPE_ERROR,
            }
        try:
            if dry_run:
                total_matching, ids = _resolve_dataset_rule_ids(
                    rule, filters, dataset_id, cap
                )
                return _preview_queue_run(rule, ids, total_matching)
            pages = (
                [str(row_id) for _, row_id in page]
                for page in _iter_keyset_pages(
                    _dataset_rule_rows(rule, filters, dataset_id),
                    "order",
                    page_size=cap,
                )
            )
            batch = _select_queue_batch(rule, pages, cap=cap)
        except Exception as exc:
            logger.warning(
                "automation_rule_dataset_filter_mode_failed",
                rule_id=str(rule.pk),
                dataset_id=str(dataset_id),
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            return {
                "matched": 0,
                "added": 0,
                "duplicates": 0,
                "error": _automation_rule_filter_error_message(exc),
            }
        return _add_batch_to_queue(rule, batch)

    # Custom queue scope is authoritative for trace/span/session/call_execution
    # too. Default queues are flexible and prefer the rule's selected scope.
    resolver: Any = None
    scope_project_id = scope.get("project_id")
    if source_type == QueueItemSourceType.CALL_EXECUTION.value:
        if (
            queue_scope_locked
            and queue.agent_definition_id
            and scope_project_id
            and str(scope_project_id) != str(queue.agent_definition_id)
        ):
            return {
                "matched": 0,
                "added": 0,
                "duplicates": 0,
                "error": (
                    "rule scope project_id must match the queue's bound "
                    "agent_definition for call_execution rules"
                ),
            }
        project_id = (
            queue.agent_definition_id
            if queue_scope_locked and queue.agent_definition_id
            else scope_project_id or queue.agent_definition_id
        )
    else:
        if (
            queue_scope_locked
            and queue.project_id
            and scope_project_id
            and str(scope_project_id) != str(queue.project_id)
        ):
            return {
                "matched": 0,
                "added": 0,
                "duplicates": 0,
                "error": "rule scope project_id must match the queue's bound project",
            }
        project_id = (
            queue.project_id
            if queue_scope_locked and queue.project_id
            else scope_project_id or queue.project_id
        )
    if source_type == QueueItemSourceType.TRACE.value:
        from model_hub.services.bulk_selection import resolve_filtered_trace_ids

        resolver = resolve_filtered_trace_ids
    elif source_type == QueueItemSourceType.OBSERVATION_SPAN.value:
        from model_hub.services.bulk_selection import resolve_filtered_span_ids

        resolver = resolve_filtered_span_ids
    elif source_type == QueueItemSourceType.TRACE_SESSION.value:
        from model_hub.services.bulk_selection import resolve_filtered_session_ids

        resolver = resolve_filtered_session_ids
    elif source_type == QueueItemSourceType.CALL_EXECUTION.value:
        from model_hub.services.bulk_selection import (
            resolve_filtered_call_execution_ids,
        )

        resolver = resolve_filtered_call_execution_ids

    if resolver is None:
        return None
    if not project_id:
        return {
            "matched": 0,
            "added": 0,
            "duplicates": 0,
            "error": "project_id is required for filter-mode automation rules",
        }

    resolver_kwargs = {
        "project_id": project_id,
        "filters": filters,
        "organization": rule.organization,
        "workspace": queue.workspace,
        "user": user,
    }
    if source_type in (
        QueueItemSourceType.TRACE.value,
        QueueItemSourceType.OBSERVATION_SPAN.value,
        QueueItemSourceType.TRACE_SESSION.value,
    ):
        resolver_kwargs["strict_filters"] = True
    if source_type == QueueItemSourceType.TRACE.value:
        resolver_kwargs["is_voice_call"] = bool(scope.get("is_voice_call", False))
        resolver_kwargs["remove_simulation_calls"] = bool(
            scope.get("remove_simulation_calls", False)
        )

    # ``project_id`` here is a real project only for trace/span/session; for
    # call_execution the same local holds an agent_definition_id (not a
    # Project), so leave those items' project NULL — they aren't read through
    # the project-scoped span path anyway.
    item_project_id = (
        project_id if source_type != QueueItemSourceType.CALL_EXECUTION.value else None
    )
    from model_hub.services.automation_destinations import iter_match_pages

    try:
        if dry_run:
            result = resolver(**resolver_kwargs, exclude_ids=set(), cap=cap)
            return _preview_queue_run(rule, result.ids, result.total_matching)
        batch = _select_queue_batch(
            rule,
            iter_match_pages(resolver, cap=cap, **resolver_kwargs),
            cap=cap,
            project_id=item_project_id,
        )
    except Exception as exc:
        logger.warning(
            "automation_rule_filter_mode_failed",
            rule_id=str(rule.pk),
            source_type=source_type,
            error=str(exc),
            error_type=exc.__class__.__name__,
        )
        return {
            "matched": 0,
            "added": 0,
            "duplicates": 0,
            "error": _automation_rule_filter_error_message(exc),
        }

    return _add_batch_to_queue(rule, batch, project_id=item_project_id)


def evaluate_rule(
    rule: "AutomationRule",
    dry_run: bool = False,
    user: Any | None = None,
    cap: int = AUTOMATION_RULE_MATCH_LIMIT,
    *,
    entitlement_cache=None,
    run_now: bool = False,
) -> dict[str, Any]:
    """Evaluate an automation rule and add matching items to the queue or destination.
    Returns dict with 'matched', 'added', 'duplicates' counts.

    ``run_now`` is a run whose answer a page is waiting for: a webhook or tag
    rule stops sooner and leaves the rest to a later run.
    """
    from django.db import transaction

    from model_hub.models.annotation_queues import AutomationRule

    if dry_run:
        return dict(
            _evaluate_rule_inner(
                rule, dry_run, user, cap, entitlement_cache=entitlement_cache
            )
        )

    if rule.destination in ("webhook", "add_tags"):
        # External side effects cannot roll back: run outside a transaction
        # under a session advisory lock so each receipt commits right after
        # its delivery/tag write and a later failure never re-sends it.
        from model_hub.services.automation_actions import rule_run_lock

        with rule_run_lock(rule.pk) as acquired:
            current = (
                AutomationRule.no_workspace_objects.select_related(
                    "queue", "queue__workspace"
                )
                .filter(pk=rule.pk, deleted=False)
                .first()
            )
            if current is None:
                return _automation_scope_refusal(rule)
            if not acquired:
                return {
                    "matched": 0,
                    "added": 0,
                    "duplicates": 0,
                    "error": "This rule is already running.",
                }
            if not current.enabled:
                return {
                    "matched": 0,
                    "added": 0,
                    "duplicates": 0,
                    "error": AUTOMATION_RULE_DISABLED_ERROR,
                }
            return dict(
                _evaluate_rule_inner(
                    current,
                    dry_run,
                    user,
                    cap,
                    entitlement_cache=entitlement_cache,
                    run_now=run_now,
                )
            )

    # Serialize concurrent evaluations of the SAME rule. Without this, two
    # firings (e.g. manual + scheduled, or two scheduled retries) can both
    # pre-check existence, both succeed at bulk_create(ignore_conflicts),
    # and both re-read + finalize the rows the other one wrote — over-
    # reporting `added` and re-running auto-assign on already-assigned
    # rows. We hold the lock only for this rule, so different rules on
    # the same queue can still evaluate concurrently.
    with transaction.atomic():
        list(AutomationRule.no_workspace_objects.select_for_update().filter(pk=rule.pk))
        return dict(
            _evaluate_rule_inner(
                rule, dry_run, user, cap, entitlement_cache=entitlement_cache
            )
        )


def _source_organization_q(source_type, model, organization):
    """A filter that keeps only ``organization``'s rows of a source, or None.

    Call executions have no organization, project or dataset of their own.
    They belong to the organization of their test execution's run test, the
    same owner the per-item check and the filtered selection use.
    """
    if source_type == QueueItemSourceType.CALL_EXECUTION.value:
        return Q(
            test_execution__run_test__organization=organization,
            test_execution__run_test__deleted=False,
        )
    if hasattr(model, "organization"):
        return Q(organization=organization)
    if hasattr(model, "project"):
        return Q(project__organization=organization)
    if hasattr(model, "dataset"):
        return Q(dataset__organization=organization)
    return None


# The links :func:`_get_source_workspace` reads a call execution's workspace
# from, in the same order.
_CALL_EXECUTION_WORKSPACE_PATHS = (
    "test_execution__run_test__workspace",
    "test_execution__agent_definition__workspace",
    "test_execution__agent_version__workspace",
    "test_execution__simulator_agent__workspace",
    "scenario__workspace",
)


def filter_call_executions_to_workspace(qs, workspace):
    """Keep the call executions the per-item add would accept for ``workspace``.

    A call's workspace is the first one set along
    ``_CALL_EXECUTION_WORKSPACE_PATHS``. It must equal ``workspace``; a call
    with no workspace is kept only when ``workspace`` is the default one.
    """
    from django.db.models import UUIDField
    from django.db.models.functions import Coalesce

    qs = qs.alias(
        _source_workspace_id=Coalesce(
            *_CALL_EXECUTION_WORKSPACE_PATHS, output_field=UUIDField()
        )
    )
    workspace_q = Q(_source_workspace_id=workspace.pk)
    if getattr(workspace, "is_default", False):
        workspace_q |= Q(_source_workspace_id__isnull=True)
    return qs.filter(workspace_q)


def filter_dataset_rows_to_workspace(qs, workspace):
    """Keep the dataset rows the per-item add would accept for ``workspace``.

    A row's workspace is its dataset's workspace. It must equal ``workspace``;
    a dataset with no workspace is kept only when ``workspace`` is the default one.
    """
    workspace_q = Q(dataset__workspace=workspace)
    if getattr(workspace, "is_default", False):
        workspace_q |= Q(dataset__workspace__isnull=True)
    return qs.filter(workspace_q, dataset__deleted=False)


def _evaluate_rule_inner(
    rule, dry_run, user, cap, *, entitlement_cache=None, run_now=False
):
    if rule.destination == "dataset":
        from model_hub.services.automation_destinations import (
            evaluate_dataset_rule,
            rule_actor,
        )

        check = automation_rule_entitlement_check(rule, cache=entitlement_cache)
        if check is not None and not check.allowed:
            return {
                "matched": 0,
                "added": 0,
                "duplicates": 0,
                "error": AUTOMATION_RULE_ENTITLEMENT_ERROR,
            }
        actor = rule_actor(rule, user)
        if actor is None:
            return _automation_actor_refusal(rule)
        return evaluate_dataset_rule(rule, actor, dry_run=dry_run, cap=cap)

    if rule.destination in ("webhook", "add_tags"):
        from model_hub.services.automation_actions import (
            RUN_BUDGET_SECONDS,
            RUN_NOW_BUDGET_SECONDS,
            evaluate_action_rule,
        )
        from model_hub.services.automation_destinations import rule_actor

        check = automation_rule_entitlement_check(rule, cache=entitlement_cache)
        if check is not None and not check.allowed:
            return {
                "matched": 0,
                "added": 0,
                "duplicates": 0,
                "error": AUTOMATION_RULE_ENTITLEMENT_ERROR,
            }
        actor = rule_actor(rule, user)
        if actor is None:
            return _automation_actor_refusal(rule)
        return evaluate_action_rule(
            rule,
            actor,
            dry_run=dry_run,
            cap=cap,
            budget_seconds=RUN_NOW_BUDGET_SECONDS if run_now else RUN_BUDGET_SECONDS,
        )

    # Only a rule that fills its queue gets here, and it adds single items.
    if is_pairwise_queue(rule.queue):
        return {
            "matched": 0,
            "added": 0,
            "duplicates": 0,
            "error": PAIRWISE_SINGLE_ITEM_ERROR,
        }

    model = get_source_model(rule.source_type)
    if not model:
        return {
            "matched": 0,
            "added": 0,
            "duplicates": 0,
            "error": "Invalid source_type",
        }

    fk_field = get_fk_field_name(rule.source_type)
    if not fk_field:
        return {"matched": 0, "added": 0, "duplicates": 0, "error": "Invalid FK field"}

    # Build Django queryset filters from conditions, scoped to the rule's org.
    # A source type with no known path to its organization matches nothing.
    tenant = _source_organization_q(rule.source_type, model, rule.organization)
    if tenant is None:
        return {
            "matched": 0,
            "added": 0,
            "duplicates": 0,
            "error": "Invalid source_type",
        }
    from model_hub.services.automation_destinations import rule_sampling_rate

    if rule_sampling_rate(rule) <= 0:
        # Nothing can be routed, so read nothing. The run still counts, as for
        # the other destinations, or a scheduled rule would stay due.
        if not dry_run:
            _update_rule_stats(rule, added=0)
        return {"matched": 0, "sampled": 0, "added": 0, "duplicates": 0}

    qs = model.objects.all()
    qs = qs.filter(tenant, deleted=False)

    # Scope to the queue's project/dataset/agent_definition if set.
    queue = rule.queue
    if queue.project_id:
        # Traces, spans, sessions belong to a project
        if rule.source_type in ("trace", "observation_span", "trace_session"):
            qs = qs.filter(project_id=queue.project_id)
    if queue.dataset_id:
        # Rows belong to a dataset
        if rule.source_type == "dataset_row":
            qs = qs.filter(dataset_id=queue.dataset_id)
    if queue.agent_definition_id:
        # Call executions belong to an agent_definition via test_execution
        if rule.source_type == "call_execution":
            qs = qs.filter(
                test_execution__agent_definition_id=queue.agent_definition_id
            )
    if queue.workspace_id and rule.source_type == "call_execution":
        qs = filter_call_executions_to_workspace(qs, queue.workspace)
    if queue.workspace_id and rule.source_type == "dataset_row":
        qs = filter_dataset_rows_to_workspace(qs, queue.workspace)

    # High-water mark for scheduled rules: each tick rescans only rows newer
    # than the last run, with one interval of overlap to absorb clock skew +
    # late CDC replication. Manual runs intentionally skip this cutoff: the
    # manual endpoint uses ``last_triggered_at`` as a short duplicate-click
    # reservation before async work starts, and treating that reservation as
    # a data watermark would skip the existing backlog.
    frequency = getattr(rule, "trigger_frequency", None)
    uses_watermark = frequency != AutomationRuleTriggerFrequency.MANUAL.value
    if rule.last_triggered_at and not dry_run and uses_watermark:
        overlap = RULE_TRIGGER_INTERVALS.get(frequency or "", timedelta(minutes=5))
        qs = qs.filter(created_at__gte=rule.last_triggered_at - overlap)

    conditions = rule.conditions or {}
    has_filter_payload = "filter" in conditions or "filters" in conditions
    filter_payload = (
        conditions.get("filter")
        if "filter" in conditions
        else conditions.get("filters")
    )
    filter_scope = conditions.get("scope") or {}
    if rule.source_type in FILTER_MODE_SOURCE_TYPES and (
        has_filter_payload or filter_scope
    ):
        filter_result = _evaluate_filter_mode_rule(
            rule,
            filter_payload or [],
            filter_scope,
            dry_run=dry_run,
            user=user,
            cap=cap,
        )
        if filter_result is not None:
            return filter_result

    rules = conditions.get("rules", [])
    field_mapping = FIELD_MAPPING.get(rule.source_type, {})

    # Collect which ORM fields need annotation before filtering
    needed_orm_fields = set()
    for cond in rules:
        field = cond.get("field", "")
        orm_field = field_mapping.get(field)
        if orm_field:
            needed_orm_fields.add(orm_field)

    # Annotate computed fields before applying filter conditions
    qs = _annotate_for_rules(qs, rule.source_type, needed_orm_fields)

    skipped_fields = []
    rules_applied = 0
    for cond in rules:
        field = cond.get("field", "")
        op = cond.get("op", "eq")
        value = cond.get("value")

        # Map view-level field ID to Django ORM field
        django_field = field_mapping.get(field)
        if not django_field:
            logger.warning(
                "rule_field_not_mapped",
                field=field,
                source_type=rule.source_type,
            )
            skipped_fields.append(field)
            continue

        # Duration is stored as a DurationField annotation; convert seconds
        if django_field == "duration_seconds":
            django_field = "_session_duration"
            if op not in ("is_null", "is_not_null"):
                try:
                    if op in ("between", "not_between"):
                        start, end = _coerce_range_value(value)
                        value = (
                            duration_from_seconds(start),
                            duration_from_seconds(end),
                        )
                    else:
                        value = duration_from_seconds(value)
                except (ValueError, TypeError, OverflowError):
                    logger.warning(
                        "evaluate_rule_duration_parse_error",
                        value=value,
                        rule_id=str(rule.pk),
                    )
                    continue

        if op in ("between", "not_between"):
            start, end = _coerce_range_value(value)
            if start is None or end is None:
                logger.warning(
                    "evaluate_rule_between_parse_error",
                    field=field,
                    value=value,
                    rule_id=str(rule.pk),
                )
                continue
            lookup = f"{django_field}__range"
            try:
                if op == "not_between":
                    qs = qs.exclude(**{lookup: (start, end)})
                else:
                    qs = qs.filter(**{lookup: (start, end)})
                rules_applied += 1
            except Exception as exc:
                logger.warning(
                    "evaluate_rule_condition_skipped",
                    field=field,
                    op=op,
                    error=str(exc),
                    rule_id=str(rule.pk),
                )
            continue

        lookup, use_exclude = _op_to_lookup(django_field, op)
        if lookup:
            try:
                # is_null / is_not_null need boolean True for __isnull
                if op in ("is_null", "is_not_null"):
                    value = True
                if use_exclude:
                    qs = qs.exclude(**{lookup: value})
                else:
                    qs = qs.filter(**{lookup: value})
                rules_applied += 1
            except Exception as exc:
                logger.warning(
                    "evaluate_rule_condition_skipped",
                    field=field,
                    op=op,
                    error=str(exc),
                    rule_id=str(rule.pk),
                )
                continue

    # Fail closed: if the rule had N conditions but only some applied, the
    # queryset is broader than what the user wrote. Silently broadening
    # the match (e.g. a malformed `between` value or an unmapped field
    # being silently `continue`d) is worse than refusing to evaluate.
    if rules and rules_applied < len(rules):
        skipped = ", ".join(skipped_fields) if skipped_fields else "<n/a>"
        return {
            "matched": 0,
            "added": 0,
            "duplicates": 0,
            "error": (
                f"{len(rules) - rules_applied} of {len(rules)} rule "
                f"conditions could not be applied; refusing to evaluate. "
                f"unmapped/invalid fields: {skipped}"
            ),
        }

    return _run_condition_rule(
        rule, qs, cap=cap, dry_run=dry_run, uses_watermark=uses_watermark
    )


def _run_condition_rule(rule, qs, *, cap, dry_run, uses_watermark):
    """Add one batch of the new, sampled matches of a ``conditions.rules`` rule."""
    from model_hub.models.annotation_queues import PROJECT_SCOPED_QUEUE_FKS, QueueItem
    from model_hub.services.automation_destinations import (
        sample_rule_ids,
        select_rule_batch,
    )
    from tracer.selectors.eval_tasks.continuous_candidates import (
        ContinuousCandidateReadError,
    )

    fk_field = get_fk_field_name(rule.source_type)
    # Collector IDs are unique only within a project: identity is
    # (project, id) for them, as in add-items, and (None, id) otherwise.
    # Duplicates are refused by the (queue, project, id) unique index;
    # created rows are re-read by generated pk.
    scoped = fk_field in PROJECT_SCOPED_QUEUE_FKS

    def route_page(page):
        project_ids = {
            str(source_pk): project[0] if project else None
            for _, source_pk, *project in page
        }
        sampled = sample_rule_ids(rule, project_ids)
        if not sampled:
            return len(page), [], []
        sources = {f"{fk_field}_id__in": sampled}
        projects = {project_ids[pk] for pk in sampled if project_ids[pk]}
        keep_added_items(
            rule.queue,
            **sources,
            **({"project_id__in": projects} if scoped else {}),
        )
        existing_keys = {
            (str(project_id) if scoped and project_id else None, str(source_pk))
            for project_id, source_pk in QueueItem.objects.filter(
                queue=rule.queue, deleted=False, **sources
            ).values_list("project_id", f"{fk_field}_id")
        }
        candidates = [(project_ids[pk], pk) for pk in sampled]
        unrouted = [
            (project_id, pk)
            for project_id, pk in candidates
            if (str(project_id) if project_id else None, pk) not in existing_keys
        ]
        return len(page), candidates, unrouted

    pages = _iter_keyset_pages(
        qs,
        "created_at",
        *(["project_id"] if scoped else []),
        page_size=cap,
        descending=True,
    )
    try:
        if dry_run:
            # Capped match check — avoid an unbounded COUNT(*) on 10M+ row span
            # tables. We only need to know "≥ cap" to set the truncated flag;
            # the exact count for huge matches is not actionable here.
            candidate_ids = list(qs.values_list("pk", flat=True)[: cap + 1])
            return _preview_queue_run(rule, candidate_ids[:cap], len(candidate_ids))
        batch = select_rule_batch(rule, pages, route_page, cap=cap)
    except (ContinuousCandidateReadError, TimeoutError) as exc:
        logger.warning(
            "automation_rule_condition_selection_failed",
            rule_id=str(rule.pk),
            error_type=type(exc).__name__,
        )
        return {
            "matched": 0,
            "added": 0,
            "duplicates": 0,
            "error": _automation_rule_filter_error_message(exc),
        }

    created_items = []
    if batch.ids:
        max_order = (
            QueueItem.objects.filter(queue=rule.queue, deleted=False)
            .order_by("-order")
            .values_list("order", flat=True)
            .first()
        ) or 0
        items_to_create = [
            QueueItem(
                queue=rule.queue,
                source_type=rule.source_type,
                organization=rule.organization,
                workspace=rule.queue.workspace,
                project_id=project_id,
                order=order,
                **{f"{fk_field}_id": source_pk},
            )
            for order, (project_id, source_pk) in enumerate(batch.ids, max_order + 1)
        ]
        # ignore_conflicts so a concurrent evaluator that already wrote
        # the same (queue, project, id) doesn't fail this run with
        # IntegrityError. Re-read by generated pk so a lost race never
        # inflates `added`.
        QueueItem.objects.bulk_create(items_to_create, ignore_conflicts=True)
        created_items = list(
            QueueItem.objects.filter(
                queue=rule.queue,
                deleted=False,
                pk__in=[item.pk for item in items_to_create],
            )
        )
        # Wire automation-created items through the same finalize
        # path manual adds use: auto-assign by load-balancing
        # across queue annotators, and reactivate the queue if it
        # was previously marked complete.
        if created_items:
            _finalize_automation_items(rule, created_items)

    added = len(created_items)
    # Moving the watermark past a batch that left matches behind would hide them
    # from every later run. Hold it while batches still add items.
    _update_rule_stats(
        rule,
        added=added,
        keep_watermark=uses_watermark and batch.truncated and added > 0,
    )
    return _queue_run_result(rule, batch, added=added, lost=len(batch.ids) - added)


def _op_to_lookup(django_field, op):
    """Convert condition operator to a Django ORM lookup.

    Returns a ``(lookup_string, use_exclude)`` tuple.  When *use_exclude* is
    ``True`` the caller must use ``qs.exclude()`` instead of ``qs.filter()``.
    Returns ``(None, False)`` for unrecognised operators.
    """
    mapping = {
        # Short-form operators (original)
        "eq": (f"{django_field}", False),
        "ne": (f"{django_field}", True),
        "gt": (f"{django_field}__gt", False),
        "lt": (f"{django_field}__lt", False),
        "gte": (f"{django_field}__gte", False),
        "lte": (f"{django_field}__lte", False),
        "contains": (f"{django_field}__icontains", False),
        "in": (f"{django_field}__in", False),
        "not_in": (f"{django_field}__in", True),
        # Long-form operators (from frontend LLMFilterBox)
        "equals": (f"{django_field}", False),
        "not_equals": (f"{django_field}", True),
        "greater_than": (f"{django_field}__gt", False),
        "less_than": (f"{django_field}__lt", False),
        "greater_than_or_equal": (f"{django_field}__gte", False),
        "less_than_or_equal": (f"{django_field}__lte", False),
        "starts_with": (f"{django_field}__istartswith", False),
        "ends_with": (f"{django_field}__iendswith", False),
        "not_contains": (f"{django_field}__icontains", True),
        "is_null": (f"{django_field}__isnull", False),
        "is_not_null": (f"{django_field}__isnull", True),
        "before": (f"{django_field}__lt", False),
        "after": (f"{django_field}__gt", False),
        "on": (f"{django_field}", False),
    }
    return mapping.get(op, (None, False))


def _truncate(text, max_len):
    if len(text) <= max_len:
        return text
    return text[:max_len] + "..."


# ---------------------------------------------------------------------------
# Rule-completion email
# ---------------------------------------------------------------------------


def _rule_completion_recipients(rule, triggered_by_user_id=None):
    """Return list of email addresses to notify when a rule run completes.

    Recipients: rule.created_by + queue managers (AnnotatorRole.MANAGER on the
    queue). Triggering user is added so a manager who ran someone else's rule
    still gets the result. Dedup by user_id; skip users without an email.
    """
    from model_hub.models.annotation_queues import (
        active_queue_annotators,
        annotation_queue_role_q,
        annotation_queue_scope_users,
    )

    # The creator and the triggering user may have left the organization or
    # workspace since; mail only users still in the queue's scope.
    scope_ids = set(
        annotation_queue_scope_users(rule.queue).values_list("id", flat=True)
    )
    seen_ids = set()
    emails = []

    def _add(user):
        if not user or not getattr(user, "email", None):
            return
        if user.id in seen_ids or user.id not in scope_ids:
            return
        seen_ids.add(user.id)
        emails.append(user.email)

    _add(getattr(rule, "created_by", None))

    if triggered_by_user_id and triggered_by_user_id != getattr(
        rule.created_by, "id", None
    ):
        from django.contrib.auth import get_user_model

        try:
            _add(get_user_model().objects.get(pk=triggered_by_user_id))
        except Exception:
            pass

    manager_users = (
        active_queue_annotators(rule.queue)
        .filter(annotation_queue_role_q(AnnotatorRole.MANAGER.value))
        .select_related("user")
    )
    for ann in manager_users:
        _add(ann.user)

    return emails


def send_rule_completion_email(
    rule,
    result,
    *,
    triggered_by_user_id=None,
    error_message=None,
):
    """Send the rule-run completion email to creator + queue managers.

    ``result`` is the dict returned by ``evaluate_rule`` (or partial when the
    run failed). ``error_message`` overrides the success template with a
    failure variant. Failures here must not crash the activity — log and
    continue so the underlying queue writes (which succeeded) aren't rolled
    back.
    """
    from tfc.utils.email import email_helper
    from tfc.utils.email_unsubscribe import AUTOMATION_RULE_RUNS

    recipients = _rule_completion_recipients(
        rule, triggered_by_user_id=triggered_by_user_id
    )
    if not recipients:
        logger.info(
            "automation_rule_completion_email_no_recipients",
            rule_id=str(rule.pk),
        )
        return

    queue = rule.queue
    queue_id = str(queue.id)
    # This install's UI: a self-hosted one never names app.futureagi.com.
    queue_url = f"{settings.FRONTEND_BASE_URL}/dashboard/annotations/queues/{queue_id}"

    triggered_by_name = "the rule schedule"
    if triggered_by_user_id:
        from django.contrib.auth import get_user_model

        try:
            user = get_user_model().objects.get(pk=triggered_by_user_id)
            triggered_by_name = user.name or user.email or triggered_by_name
        except Exception:
            pass

    status = "error" if error_message else "ok"
    subject_prefix = "[failed] " if status == "error" else ""
    subject = (
        f"{subject_prefix}Rule run: {rule.name} added "
        f"{result.get('added', 0)} item(s) to {queue.name}"
    )

    try:
        email_helper(
            mail_subject=subject,
            template_name="automation_rule_completion.html",
            template_data={
                "rule_name": rule.name,
                "queue_name": queue.name,
                "source_type": rule.source_type,
                "matched": result.get("matched", 0),
                "added": result.get("added", 0),
                "duplicates": result.get("duplicates", 0),
                "failed": result.get("failed", 0),
                "waiting": result.get("deferred", 0),
                "more_waiting": bool(result.get("truncated")),
                "queue_url": queue_url,
                "triggered_by_name": triggered_by_name,
                "status": status,
                "error_message": error_message or "",
            },
            to_email_list=recipients,
            notification_category=AUTOMATION_RULE_RUNS,
        )
    except Exception as exc:
        logger.warning(
            "automation_rule_completion_email_send_failed",
            rule_id=str(rule.pk),
            recipients=len(recipients),
            error=str(exc),
        )


EvalOutputScalar = bool | float | int | str | list[str] | dict[str, Any] | None


class EvalMetricEntry(TypedDict):
    score: EvalOutputScalar
    explanation: str | None
    tags: list[str] | None
    error: bool | str | None
    error_message: str | None
    created_at: str | None


def eval_output_value(source: Any) -> EvalOutputScalar:
    """Resolve score scalar from an EvalLogger row or a call_execution eval_outputs entry."""
    if source is None:
        return None
    if isinstance(source, dict):
        if source.get("output_float") is not None:
            return source["output_float"]
        if source.get("output_bool") is not None:
            return source["output_bool"]
        output_str = source.get("output_str")
        if output_str not in (None, ""):
            return output_str
        if source.get("output_str_list"):
            return source["output_str_list"]
        output = source.get("output")
        if isinstance(output, dict):
            score = output.get("score")
            return score if score is not None else output.get("choice")
        return output
    if source.output_float is not None:
        return source.output_float
    if source.output_bool is not None:
        return source.output_bool
    if source.output_str not in (None, ""):
        return source.output_str
    return source.output_str_list


def eval_metrics_from_call_execution(
    call: Any,
) -> dict[str, list[EvalMetricEntry]]:
    if not call:
        return {}
    raw = getattr(call, "eval_outputs", {}) or {}
    metrics: dict[str, list[EvalMetricEntry]] = {}
    for eval_id, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        key = entry.get("name") or str(eval_id)
        error = entry.get("error")
        metric: EvalMetricEntry = {
            "score": eval_output_value(entry),
            "explanation": entry.get("reason") or entry.get("explanation"),
            "tags": entry.get("tags"),
            "error": error,
            "error_message": entry.get("error_message") if error else None,
            "created_at": entry.get("created_at"),
        }
        metrics.setdefault(key, []).append(metric)
    return metrics


def canonical_score_value(label: Any, raw: Any) -> Any:
    if raw is None or not isinstance(raw, dict):
        return raw
    label_type = getattr(label, "type", None) if label else None
    key = ANNOTATION_LABEL_VALUE_KEYS.get(label_type)
    if key and key in raw:
        return raw[key]
    logger.warning(
        "label_type_missing_in_value_map",
        label_type=label_type,
        label_id=str(getattr(label, "id", "")) or None,
    )
    return raw
