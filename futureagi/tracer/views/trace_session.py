import json
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from functools import wraps
from typing import Any

import structlog
from django.conf import settings
from django.db import (
    DatabaseError,
    IntegrityError,
    OperationalError,
    connection,
    transaction,
)
from django.db.models import Exists, OuterRef, Q
from django.http import Http404
from django.utils import timezone
from drf_yasg import openapi
from rest_framework import status as drf_status
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.utils.eval_list import derive_output_type
from tfc.utils.api_contracts import read_only_post, validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.base_viewset import (
    BaseModelViewSetMixin,
    no_rows_q,
    reads_every_workspace,
    withholds_workspace_rows,
)
from tfc.utils.general_methods import GeneralMethods
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import (
    EndUser,
    EvalEntryStatus,
    EvalLogger,
    ObservationSpan,
)
from tracer.models.project import Project, ProjectSourceChoices
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.models.why import NOT_A_RESCORE_COPY
from tracer.selectors.session_candidate_slice import read_candidate_slice_page
from tracer.selectors.trace_filter_reads import (
    PAGE_DEPTH_EXCEEDED_CODE,
    PAGE_DEPTH_EXCEEDED_MESSAGE,
    numbered_page_depth_exceeded,
)
from tracer.serializers.eval_task import PaginationQuerySerializer
from tracer.serializers.filters import (
    ObserveGraphDataErrorResponseSerializer,
    ObserveGraphDataQuerySerializer,
    ObserveGraphDataResponseSerializer,
    PageDepthExceededErrorSerializer,
)
from tracer.serializers.topics_assignments import (
    TraceSessionExportTopicQuerySerializer,
    TraceSessionListTopicQuerySerializer,
)
from tracer.serializers.trace import TraceSessionListResponseSerializer
from tracer.serializers.trace_session import (
    TraceSessionDetailResponseSerializer,
    TraceSessionFilterValuesQuerySerializer,
    TraceSessionGraphDataRequestSerializer,
    TraceSessionRetrieveQuerySerializer,
    TraceSessionSerializer,
)
from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.read_deadlines.graph_action_deadline import (
    GraphActionUnavailable,
    finish_graph_action_response,
    graph_action_postgres_budget,
    graph_action_remaining_ms,
    start_graph_action_deadline,
)
from tracer.services.read_deadlines.graph_metric_statistic import with_metric_statistic
from tracer.services.read_deadlines.list_cursor import (
    ListCursor,
    ListCursorError,
    cursor_scope_for_request,
    decode_list_cursor,
    encode_list_cursor,
    exact_total_explicitly_required,
    frozen_window_filter,
    list_cursor_boundary_fingerprint,
)
from tracer.services.read_deadlines.list_page_contract import list_page_exactness
from tracer.services.trajectdb.errors import (
    is_read_budget_error,
    is_read_unavailable_error,
)
from tracer.services.trajectdb.exact_graph_reads import (
    AnnotationLabelNotAvailableError,
)
from tracer.services.trajectdb.graph_dispatch import (
    degraded_graph_response,
    enforce_exact_graph_data_contract,
    expand_topic,
    fetch_annotation_graph_ch,
    fetch_eval_graph_ch,
    graph_payload_is_publishable,
)
from tracer.services.trajectdb.query_builders.session_trace_evidence import (
    MAX_PAGE_SESSIONS,
    session_evidence_key,
    session_trace_evidence_query,
)
from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
    SESSION_SYSTEM_METRICS,
    RequestWindow,
    SessionPage,
    UnsupportedFilterShapeError,
    eval_config_lookup,
    read_rows,
    root_attribute_rows,
    session_eval_count,
    session_eval_rows,
    session_name_values,
    session_newest_user,
    session_series_points,
    session_totals,
    session_trace_words,
    session_traces,
    skill_trace_lookup,
    trace_eval_scores,
    traces_of_sessions,
    traces_of_user_names,
    user_name_values,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.skill_replay_errors import (
    SKILL_LIST_TOO_LARGE_MESSAGE,
    is_skill_replay_overflow,
)
from tracer.services.trajectdb.span_reader import (
    NIL_UUID,
    SESSION_REMAP,
    TrajectDbSpanReader,
)
from tracer.services.trajectdb.span_selectors import bound_observe_list_value
from tracer.services.trajectdb.value_recording_gate import (
    value_holds_a_url,
    withheld_traces,
)
from tracer.services.trajectdb.writers import deletes as trajectdb_deletes
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)
from tracer.services.eval_tasks.entries import soft_delete_eval_results
from tracer.services.filter_attestation import (
    applied_filter_attestation,
    graph_execution_filters,
    graph_query_evidence,
)
from tracer.services.filter_principal_context import (
    FilterPrincipalContextError,
    bind_request_my_annotations_principal,
)
from tracer.services.postgres_read_policy import application_postgres_reads
from tracer.services.score_analytics import list_cell
from tracer.services.simulation_recordings import (
    RecordingLookupUnavailable,
    SpanEvidence,
    TraceEvidence,
    TraceEvidenceUnavailable,
    TraceKey,
    TracePageRecordingGate,
    read_trace_evidence,
    request_organization,
    request_recording_memo,
    spans_may_link_a_call,
    strict_mode_payload,
    trace_evidence_key,
)
from tracer.services.topics.observe_filter import (
    TOPIC_NOT_APPLIED_MESSAGE,
    TopicTooLarge,
    apply_topic_filter,
    attach_topic_meta,
    chart_topic_filters,
    holds_topic,
    project_of_query,
    topic_not_applied,
)
from tracer.services.user_filter_capabilities import is_native_user_id_filter
from tracer.utils.bounded_csv import (
    BOUNDED_SESSION_EXPORT_PAGE_SIZE,
    bounded_page_csv_response,
)
from tracer.utils.filters import FilterEngine
from tracer.utils.helper import (
    FieldConfig,
    ensure_project_session_property_identities,
    format_datetime_to_iso,
    get_annotation_labels_by_project,
    get_annotation_labels_for_project,
    get_default_project_session_config,
    get_session_annotation_labels_for_project,
)
from tracer.utils.property_registry import validate_property_graph_namespace
from tracer.utils.session import get_session_navigation
from tracer.utils.skill_files_read import stored_file_attributes

# Module loggers — declared AFTER all imports (E402). Both are the same
# structlog logger bound to this module; the two names are kept for the
# call-sites that historically used each.
logger = structlog.get_logger(__name__)
session_logger = structlog.get_logger(__name__)

# All interactive session-list reads share one environment-backed wall deadline.
# Individual phases receive only the request's remaining time, so concurrent
# finite enrichments cannot extend the endpoint beyond that ceiling.
SESSION_LIST_WALL_DEADLINE_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
SESSION_LIST_QUERY_TIMEOUT_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
SESSION_LIST_ENRICHMENT_TIMEOUT_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
SESSION_FILTER_VALUE_WALL_DEADLINE_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS


def _session_page_depth_exceeded(validated_data):
    """Whether a numbered page lies past what a list reads."""
    return numbered_page_depth_exceeded(
        page_number=validated_data.get("page_number", 0),
        page_size=validated_data.get("page_size", 30),
    )


def _skill_identities(project_ids):
    """``(skill, version, digest)`` of every skill version the workspaces of
    these projects may see: a recorded load counts when it names one."""
    from model_hub.selectors.skills_hub_v12 import cohort_skill_versions

    owners: dict[Any, list[Any]] = defaultdict(list)
    for organization_id, workspace_id in (
        Project.no_workspace_objects.filter(id__in=project_ids)
        .values_list("organization_id", "workspace_id")
        .distinct()
    ):
        if workspace_id is not None:
            owners[organization_id].append(workspace_id)
    return [
        (str(skill), str(version), digest)
        for organization_id, workspace_ids in owners.items()
        for skill, version, digest in cohort_skill_versions(
            organization_id=organization_id, workspace_ids=workspace_ids
        ).values_list("skill_id", "id", "digest")
    ]


def _session_page(project_ids, filters, *, annotation_labels=None, **options):
    """The session list of these projects with these filters."""
    window = RequestWindow.of(filters)
    return SessionPage(
        project_ids=project_ids,
        filters=filters,
        window=window,
        eval_configs=eval_config_lookup(project_ids),
        annotation_labels=annotation_labels,
        skill_traces=skill_trace_lookup(
            project_ids, window, filters, lambda: _skill_identities(project_ids)
        ),
        **options,
    )


@dataclass(frozen=True)
class SessionPageSelection:
    """One page of sessions in order, and where a cursor goes on from it."""

    page: SessionPage
    filters: list[dict]
    attested_filters: list[dict]
    page_candidates: list[dict]
    # Every session that matches, on this page or not.
    candidate_total_count: int
    has_more: bool
    cursor_enabled: bool
    cursor_state: ListCursor | None
    cursor_scope: dict
    cursor_query: dict
    end_user_display: dict | None

    def cursor(self, total_count: int | None) -> tuple[int, str | None, bool]:
        seen = (self.cursor_state.seen_rows if self.cursor_state else 0) + len(
            self.page_candidates
        )
        if not self.cursor_enabled or not self.has_more:
            return seen, None, False
        last = self.page_candidates[-1]
        token = encode_list_cursor(
            resource="observe_sessions",
            scope=self.cursor_scope,
            query=self.cursor_query,
            page_size=self.page.page_size,
            window_start=self.page.window.start,
            window_end=self.page.window.end,
            seen_rows=seen,
            order=(last["session_start"], str(last["session_id"])),
            total_rows=total_count,
        )
        return seen, token, True


def _read_session_filter_project_in_scope(*, request, project_id, deadline) -> bool:
    """Authorize the exact picker project without a statement timeout."""
    with _bounded_session_list_postgres_reads(deadline):
        return _project_queryset_for_request(request).filter(id=project_id).exists()


@contextmanager
def _bounded_session_list_postgres_reads(deadline):
    """Keep request checks separate from uncapped PostgreSQL statements."""
    with application_postgres_reads(
        connection=connection,
        atomic=transaction.atomic,
        check_request=lambda: deadline.remaining_ms(floor_ms=1),
        release_after_statement=True,
    ):
        yield


def _serve_session_rows_without_attachments(response) -> None:
    """A session list page, and the export built from it, with no attachment
    reference in any column of any row (``without_attachment_attributes``).
    Changes the page's rows in place."""
    from simulate.utils.recording_visibility import without_attachment_attributes

    data = getattr(response, "data", None)
    result = data.get("result") if isinstance(data, dict) else None
    table = result.get("table") if isinstance(result, dict) else None
    if not isinstance(table, list):
        return
    for row in table:
        if isinstance(row, dict):
            served = without_attachment_attributes(row)
            row.clear()
            row.update(served)


def _bounded_session_list_request(view_method):
    """Own one wall across session scope, overlay, page reads, and formatting."""

    @wraps(view_method)
    def wrapped(view, request, *args, **kwargs):
        deadline = ReadDeadline.start(SESSION_LIST_WALL_DEADLINE_MS)
        try:
            with _bounded_session_list_postgres_reads(deadline):
                response = view_method(
                    view,
                    request,
                    *args,
                    _session_list_read_deadline=deadline,
                    **kwargs,
                )
                _serve_session_rows_without_attachments(response)
                return response
        except (ReadDeadlineExceeded, DatabaseError) as exc:
            session_logger.warning(
                "session_list_request_deadline_exceeded",
                error_type=type(exc).__name__,
            )
            return view._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Session data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

    # Several focused unit boundaries intentionally use the historical
    # one-level ``.__wrapped__`` escape hatch to supply already-validated data.
    # The runtime closure still invokes ``view_method`` (the validated wrapper),
    # while introspection reaches the original action and its fallback deadline.
    wrapped.__wrapped__ = getattr(view_method, "__wrapped__", view_method)
    return wrapped


def _bounded_session_graph_request(view_method):
    """Start the session-graph wall before runtime request validation."""

    @wraps(view_method)
    def wrapped(view, request, *args, **kwargs):
        deadline = start_graph_action_deadline()
        kwargs.pop("_graph_action_deadline", None)
        try:
            response = view_method(
                view,
                request,
                *args,
                _graph_action_deadline=deadline,
                **kwargs,
            )
            return finish_graph_action_response(deadline, response)
        except GraphActionUnavailable:
            session_logger.warning(
                "session_graph_action_deadline_exceeded",
                project_id=str(
                    getattr(request, "validated_data", {}).get("project_id", "")
                ),
            )
            return view._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Session graph data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

    # Preserve the established direct unit boundary while the runtime closure
    # continues to execute the validated wrapper copied above.
    wrapped.__wrapped__ = getattr(view_method, "__wrapped__", view_method)
    return wrapped


def _session_system_graph(
    service: TrajectDbQueryService,
    project_id: str,
    filters: list[dict],
    *,
    interval: str,
    metric_id: str,
    timeout_ms: int,
) -> dict[str, Any]:
    """One session metric over time, of the sessions the list shows with these
    filters, each in the bucket it started in."""
    filters = expand_topic(project_id, filters)
    labels = None
    if any((item.get("column_id") or item.get("columnId")) == "has_annotation" for item in filters):
        labels = [str(label.id) for label in get_annotation_labels_for_project(project_id)]
    page = _session_page([project_id], filters, annotation_labels=labels)
    rows = (
        []
        if page.window.empty
        else read_rows(service, page.series(metric_id, interval), cap_ms=timeout_ms)
    )
    graph = {
        "metric_name": metric_id,
        "data": session_series_points(rows, metric_id, interval, page.window),
        "query_complete": True,
        "query_status": "complete",
        "query_exact": True,
        "query_sampled": False,
        "query_provenance": "exact_snapshot",
    }
    return with_metric_statistic(graph, "session", metric_id)


def _merge_session_attribute_sources(attr_row: dict) -> dict:
    """The attributes of one root (``root_attribute_rows``) as they are served.

    Skill file-read evidence is taken out, as every other attribute reader
    takes it out.
    """

    raw = attr_row.get("span_attributes_raw")
    attrs = dict(raw) if isinstance(raw, dict) else {}
    merged: dict = stored_file_attributes(attrs, ch_numbers=True)
    return merged


def _aggregate_session_attribute_rows(rows):
    """Preserve complete, distinct typed values from page-scoped latest roots."""
    aggregated: dict[str, dict] = {}
    for row in rows:
        attrs = aggregated.setdefault(str(row.get("session_id", "")), {})
        for key, value in _merge_session_attribute_sources(row).items():
            # JSON identity distinguishes false/0 and retains objects/arrays.
            identity = json.dumps(value, sort_keys=True, ensure_ascii=False)
            attrs.setdefault(key, {}).setdefault(identity, value)
    for attrs in aggregated.values():
        for key, values in attrs.items():
            ordered = [
                value
                for _, value in sorted(
                    values.items(), key=lambda item: (str(item[1]), item[0])
                )
            ]
            attrs[key] = ordered[0] if len(ordered) == 1 else ordered
    return aggregated


def _session_evidence_execute(
    sql: str,
    params: dict[str, Any],
    statement_settings: dict[str, Any],
    timeout_ms: int,
) -> list[dict[str, Any]]:
    """Run one statement of a session page's evidence read.

    As ``evidence_execute`` runs it, stopped at ``timeout_ms`` (what is left of
    the list's wall), never later than one enrichment read of the page.
    """
    # Looked up when the statement runs, so a stand-in for it is seen here.
    from tracer.services import simulation_recordings

    return simulation_recordings.evidence_execute(
        sql,
        params,
        statement_settings,
        min(int(timeout_ms), int(SESSION_LIST_ENRICHMENT_TIMEOUT_MS)),
    )


# What the words of a session give the count of its evals: it is stopped there.
_EVAL_COUNT_CAP_MS = 1_000


def _project_eval_config_ids(project_id: Any) -> list[str]:
    """The configs a session of this project can have results of. The eval
    table knows no project, so every read of it names them."""
    return eval_config_lookup([str(project_id)])("")[0]


def _count_session_evals(
    service: TrajectDbQueryService,
    session_ids: list[str],
    config_ids: list[str],
    timeout_ms: int,
) -> int:
    """How many eval results of the whole session its Evals tab lists. One
    statement and no Postgres read: it may run in a worker."""
    if not config_ids:
        return 0
    rows = read_rows(
        service, session_eval_count(session_ids, config_ids), cap_ms=timeout_ms
    )
    return int(rows[0]["cnt"]) if rows else 0


def _capture_coverage(row: dict[str, Any]) -> dict[str, Any]:
    """``capture_coverage`` of a session whose source says it summed usage we
    did not see span by span; nothing for any other."""
    if not row.get("source_summary_present"):
        return {}
    return {
        "capture_coverage": {
            "scope": "observed_requests",
            "source_summary_present": True,
            "request_count": int(row.get("observed_request_count") or 0),
            "coverage_unknown": True,
        }
    }


def _session_entry(row: dict[str, Any], words: dict[str, Any]) -> dict[str, Any]:
    """A session of the page as the list shows it."""
    cost = row["total_cost"]
    return {
        "session_id": str(row["session_id"]),
        "session_name": None,
        "start_time": row["session_start"].isoformat(),
        "end_time": row["session_end"].isoformat(),
        "duration": float(row["duration"] or 0),
        # None: a price is not known, which is not a zero.
        "total_cost": float(cost) if cost is not None else None,
        "total_tokens": int(row["total_tokens"] or 0),
        "total_traces_count": int(row["traces_count"] or 0),
        "first_message": words["first_message"] or "",
        "last_message": words["last_message"] or "",
        **_capture_coverage(row),
    }


def _output_labels(raw: Any) -> list[str]:
    """The labels of one stored ``output_str_list``: JSON text or a list."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(label) for label in raw if label not in (None, "")]


def _chosen_labels(str_lists: list[Any], output_type: str | None) -> list[str]:
    """What a choice eval chose over a trace, the most frequent first. Other
    evaluators also write lists, which are no choices."""
    kind = (output_type or "").replace("/", "_").replace(" ", "_").upper()
    if kind not in {"", "CHOICE", "CHOICES", "DETERMINISTIC"}:
        return []
    counts = Counter(label for raw in str_lists for label in set(_output_labels(raw)))
    return sorted(counts, key=lambda label: (-counts[label], label))


def _unfinished_eval_marker(row: dict[str, Any]) -> dict[str, Any] | None:
    """The state of an eval without a result: skipped, else running, else
    pending. None when it never ran."""
    for status in ("skipped", "running", "pending"):
        if row.get(f"{status}_count"):
            marker: dict[str, Any] = {"status": status}
            if status == "skipped" and row.get("skipped_reason"):
                marker["skipped_reason"] = row["skipped_reason"]
            return marker
    return None


_MAX_EVIDENCE_PAGE_SESSIONS = 500


def _asked_question(config: Any) -> dict[str, Any] | None:
    """The question an Instant eval's answer belongs to, or None for any other
    eval. Its score says which answer was given, not that one passed; only
    ``problem_answer``, where the question names one, says which is bad."""
    meta = (config.config or {}).get("instant_eval") if config else None
    if not isinstance(meta, dict) or not meta.get("question"):
        return None
    return {
        "question": meta["question"],
        "problem_answer": meta.get("problem_answer") or None,
    }


def _merge_trace_evidence(parts: list[TraceEvidence]) -> TraceEvidence:
    """Merge chunked session-page evidence reads, keeping strict verdicts dominant."""
    elements: dict[TraceKey, tuple[SpanEvidence, ...]] = {}
    strict: dict[TraceKey, str] = {}
    session_traces: dict[str, frozenset[TraceKey]] = {}
    strict_sessions: set[str] = set()
    for part in parts:
        for key, reason in part.strict.items():
            strict[key] = reason
            elements.pop(key, None)
        for key, spans in part.elements.items():
            if key in strict:
                continue
            existing = elements.get(key)
            elements[key] = (
                spans if existing is None else tuple(dict.fromkeys((*existing, *spans)))
            )
        for session_id, traces in part.session_traces.items():
            existing_traces = session_traces.get(session_id)
            session_traces[session_id] = (
                traces if existing_traces is None else existing_traces | traces
            )
        strict_sessions.update(part.strict_sessions)
    return TraceEvidence(
        elements=elements,
        strict=strict,
        session_traces=session_traces,
        strict_sessions=frozenset(strict_sessions),
    )


def _withheld_page_sessions(
    request: Any,
    *,
    attribute_rows: list[dict[str, Any]],
    candidates: list[tuple[str, str]],
    project_id: str | None,
    project_ids: list[str] | None,
    filters: list[dict[str, Any]],
    window: tuple[int, int] | None,
    read_deadline: ReadDeadline,
) -> set[str]:
    """The sessions of a hydrated page served in strict mode (no URL at all).

    A session is served in strict mode, its attributes and both messages
    included, where any trace it holds is withheld, as the trace detail
    withholds it; any other session is served as stored. Its traces are read
    only where the organization has any simulation call, or is unknown, or
    a root attribute row of the page names a call or a simulation mark
    (``spans_may_link_a_call``, asked here on the request thread into the
    request's memo) or holds a simulation mark among its resource paths (the
    ``has_resource_mark`` flag of the hydration row); elsewhere no session is
    withheld. The read's statements
    are built from the request inputs the view handed its builder and the
    page's ``(project_id, session_id)`` candidates
    (``session_trace_evidence_query``), and run in a worker after the
    hydration, under ``read_deadline``. The organization, the gate's call
    lookups (``TracePageRecordingGate``) and the fold run here, on the
    request thread. A read that fails, runs out of time or decides nothing
    of a session raises: the page has no verdict.
    """
    organization = request_organization(request)
    memo = request_recording_memo(request)
    roots = [
        (
            session_evidence_key(row.get("session_id", "")),
            _merge_session_attribute_sources(row),
        )
        for row in attribute_rows
    ]
    attributes = [row_attributes for _, row_attributes in roots]
    # A root whose resource paths hold a simulation mark starts the read too
    # (the flag is read from the hydration rows and is never served).
    if not any(row.get("has_resource_mark") for row in attribute_rows) and (
        not spans_may_link_a_call(
            organization,
            [(row_attributes, None) for row_attributes in attributes],
            memo,
        )
    ):
        return set()
    if len(candidates) > _MAX_EVIDENCE_PAGE_SESSIONS:
        raise TraceEvidenceUnavailable("session evidence scope out of bounds")
    chunks = [
        candidates[i : i + MAX_PAGE_SESSIONS]
        for i in range(0, len(candidates), MAX_PAGE_SESSIONS)
    ] or [candidates]
    scopes = [
        session_trace_evidence_query(
            project_id=project_id,
            project_ids=project_ids,
            filters=filters,
            candidates=chunk,
            window=window,
        )
        for chunk in chunks
    ]

    def _read_all_scopes():
        if len(scopes) == 1:
            return read_trace_evidence(
                scopes[0],
                execute=_session_evidence_execute,
                deadline=read_deadline,
            )
        return _merge_trace_evidence(
            [
                read_trace_evidence(
                    scope,
                    execute=_session_evidence_execute,
                    deadline=read_deadline,
                )
                for scope in scopes
            ]
        )

    # Statements only: no Postgres lookup runs in the worker.
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(_read_all_scopes)
        evidence = future.result(timeout=read_deadline.remaining_ms() / 1000)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    keys = sorted(
        {key for traces in evidence.session_traces.values() for key in traces}
    )
    # One gate for the page: each root attribute row by its own links, and
    # each trace of a session by every physical row of it. A trace the read
    # decided nothing of is withheld by the gate.
    gate = TracePageRecordingGate(
        organization,
        [*attributes, *({} for _ in keys)],
        [*(None for _ in attributes), *keys],
        evidence=evidence,
        memo=memo,
    )
    withheld = set(evidence.strict_sessions)
    for session_id, traces in evidence.session_traces.items():
        if any(gate.withholds_trace(key) for key in traces):
            withheld.add(session_id)
    for session_id, row_attributes in roots:
        if gate.withholds(row_attributes):
            withheld.add(session_id)
    # A page session the read decided nothing of has no verdict.
    withheld.update(
        session_evidence_key(session_id)
        for _, session_id in candidates
        if session_evidence_key(session_id) not in evidence.session_traces
    )
    return withheld


def _span_reader(
    service: TrajectDbQueryService,
    deadline: ReadDeadline | None,
    cap_ms: int | None = None,
) -> TrajectDbSpanReader:
    return TrajectDbSpanReader(service.client, deadline=deadline, timeout_ms=cap_ms)


def _resolve_session_ids_to_canonical(
    service,
    session_ids,
    *,
    deadline: ReadDeadline | None = None,
):
    """Map ``{input trace_session_id -> survivor (canonical old) id}``.

    A new id, an old one that was merged into another and the survivor itself
    all map to the survivor; an id that was never merged maps to itself.
    """
    ids = {str(s) for s in (session_ids or []) if s}
    if not ids:
        return {}
    reader = _span_reader(service, deadline, SESSION_LIST_ENRICHMENT_TIMEOUT_MS)
    return reader.resolve_session_ids_to_canonical(ids)


def _expand_session_group(
    service,
    requested_session_id: str,
    *,
    deadline: ReadDeadline | None = None,
) -> tuple[str, ...]:
    """Expand either an old or a new ID to its group; an unmapped ID stands alone."""
    _, aliases = _span_reader(service, deadline, 3_000).resolve_ids(
        SESSION_REMAP, [requested_session_id]
    )
    return tuple(sorted(aliases)) or (requested_session_id,)


# How many of its newest traces decide whether a value with a URL is served.
_URL_SOURCE_TRACES = 8


def _with_a_served_trace(sources, organization, deadline) -> set[str]:
    """The keys of ``sources`` with a trace that is served with its recordings.
    A key without a trace is not among them: nothing says its URL may be shown."""
    refused = withheld_traces(
        sources,
        attribute_key=None,
        organization=organization,
        execute=_session_evidence_execute,
        deadline=deadline,
        memo={},
    )
    return {
        name for name, keys in sources.items() if any(key not in refused for key in keys)
    }


def _sessions_with_a_served_trace(
    service, project_id, session_ids, organization, deadline
) -> set[str]:
    if not session_ids:
        return set()
    _, aliases = _span_reader(service, deadline).resolve_ids(SESSION_REMAP, session_ids)
    sources: dict[str, list[TraceKey]] = defaultdict(list)
    for row in read_rows(
        service,
        traces_of_sessions([project_id], list(aliases), per_session=_URL_SOURCE_TRACES),
        deadline=deadline,
    ):
        key = trace_evidence_key(row["project_id"], row["trace_id"])
        sources[aliases[str(row["raw"])]].append(key)
    return _with_a_served_trace(sources, organization, deadline)


def _user_names_with_a_served_trace(
    service, project_id, names, organization, deadline
) -> set[str]:
    if not names:
        return set()
    sources: dict[str, list[TraceKey]] = defaultdict(list)
    for row in read_rows(
        service,
        traces_of_user_names([project_id], sorted(names), per_name=_URL_SOURCE_TRACES),
        deadline=deadline,
    ):
        key = trace_evidence_key(row["project_id"], row["trace_id"])
        sources[str(row["val"])].append(key)
    return _with_a_served_trace(sources, organization, deadline)


def _get_request_organization(request):
    return getattr(request, "organization", None) or getattr(
        getattr(request, "user", None), "organization", None
    )


def _project_workspace_scope_q(request, project_prefix="project__"):
    organization = _get_request_organization(request)
    if organization is None:
        return no_rows_q()
    scope = Q(**{f"{project_prefix}organization": organization})
    workspace = getattr(request, "workspace", None)
    if not workspace and withholds_workspace_rows(request):
        # A request that reads no workspace rows reads no project.
        return no_rows_q()
    if workspace:
        if getattr(workspace, "is_default", False):
            scope &= (
                Q(**{f"{project_prefix}workspace": workspace})
                | Q(
                    **{
                        f"{project_prefix}workspace__is_default": True,
                        f"{project_prefix}workspace__organization": organization,
                    }
                )
                | Q(**{f"{project_prefix}workspace__isnull": True})
            )
        else:
            scope &= Q(**{f"{project_prefix}workspace": workspace})
    return scope


def _project_queryset_for_request(request):
    manager = getattr(Project, "no_workspace_objects", Project.objects)
    return manager.filter(
        _project_workspace_scope_q(request, project_prefix=""),
        deleted=False,
    )


def _session_graph_scope(request: Any, project: Any) -> tuple[str | None, str | None]:
    """Return ``(organization_id, workspace_id)`` for a session graph refresh.

    A request with a workspace uses that workspace's id (checking the id
    itself so a workspace object without one never becomes ``"None"``). When
    an organization Admin or Owner with global workspace access arrives with
    no workspace, fall back to the project's ``workspace_id`` within the same
    organization so snapshot-backed session charts still schedule and fill
    safely. Every other request without a workspace id returns ``(None, None)``
    and queues nothing.
    """
    organization_id = getattr(project, "organization_id", None)
    if not organization_id:
        return None, None
    request_workspace = getattr(request, "workspace", None)
    if request_workspace is not None:
        workspace_id = getattr(request_workspace, "id", None)
        if not workspace_id:
            return None, None
        return str(organization_id), str(workspace_id)
    if withholds_workspace_rows(request) or not reads_every_workspace(request):
        return None, None
    request_org = getattr(request, "organization", None) or getattr(
        getattr(request, "user", None), "organization", None
    )
    request_org_id = getattr(request_org, "id", None)
    if request_org_id is not None and str(request_org_id) != str(organization_id):
        return None, None
    project_workspace_id = getattr(project, "workspace_id", None)
    if not project_workspace_id:
        return None, None
    return str(organization_id), str(project_workspace_id)


def _trace_session_queryset_for_request(request):
    manager = getattr(TraceSession, "no_workspace_objects", TraceSession.objects)
    return manager.filter(
        _project_workspace_scope_q(request),
        project__deleted=False,
        deleted=False,
    )


def _resolve_ch_session_fields(request, trace_session_id):
    """Resolve a session PostgreSQL has no row of (the collector writes none).

    Returns the stored fields (``project_id``, ``display_name``,
    ``external_session_id``, …) when the session exists AND the caller's
    workspace can access its project. Returns ``None`` when the session is
    unknown or out of scope — callers map that to "not found".
    """
    from tracer.models.trace_session import TraceSessionOverlay
    from tracer.services.trajectdb.trace_session_dict_reader import (
        resolve_session_fields,
    )

    deleted_overlay_project_id = (
        TraceSessionOverlay._base_manager.using("default")
        .filter(trace_session_id=trace_session_id, deleted=True)
        .values_list("project_id", flat=True)
        .first()
    )
    if deleted_overlay_project_id is not None:
        req_user = getattr(request, "user", None)
        has_request_org = (
            getattr(request, "organization", None) is not None
            or getattr(req_user, "organization", None) is not None
        )
        if not has_request_org or (
            _project_queryset_for_request(request)
            .filter(id=deleted_overlay_project_id)
            .exists()
        ):
            return None
    # The session's project is not known before the read, but the projects the
    # gate below admits are. Scope the read to them: a session outside them was
    # denied by that gate anyway.
    # An empty scope would mean an unscoped read, and the gate admits nothing.
    request_project_ids = [
        str(value)
        for value in _project_queryset_for_request(request).values_list("id", flat=True)
    ]
    if not request_project_ids:
        return None
    session_fields = resolve_session_fields(
        [trace_session_id],
        project_ids=request_project_ids,
        include_canonical_id=True,
    ).get(str(trace_session_id))
    if not session_fields:
        return None
    project_id = session_fields["project_id"]
    if not _project_queryset_for_request(request).filter(id=project_id).exists():
        return None
    canonical_session_id = str(
        session_fields.get("canonical_session_id") or trace_session_id
    )
    if (
        canonical_session_id != str(trace_session_id)
        and TraceSessionOverlay._base_manager.using("default")
        .filter(
            trace_session_id=canonical_session_id,
            project_id=str(project_id),
            deleted=True,
        )
        .exists()
    ):
        return None
    return session_fields


def _resolve_end_user_ids_for_user_id(
    user_id,
    *,
    org,
    org_scope,
    project_id,
    deadline: ReadDeadline | None = None,
):
    """Resolve a string ``user_id`` to the set of ``end_user_id`` UUIDs.

    A span holds the UUID, not the name, so a filter on a name must be
    resolved first. An unknown name stays empty and a failed read propagates;
    PostgreSQL is not asked instead. A merged user is given by the one id all of
    its ids stand for: the session list knows it by no other.

    Returns ``(ids, display_row)`` where ``display_row`` is the first matched
    PG row's display fields (``user_id``/``user_id_type``/``user_id_hash``) or
    ``None`` — used to label the single-user (cross-project) detail page.
    """
    from tracer.services.trajectdb.end_user_dict_reader import (
        resolve_end_user_ids_by_user_id,
    )
    from tracer.services.trajectdb.span_reader import USER_REMAP, get_reader

    timeout_ms = (
        deadline.remaining_ms(SESSION_LIST_ENRICHMENT_TIMEOUT_MS)
        if deadline is not None
        else None
    )
    ids = resolve_end_user_ids_by_user_id(
        user_id,
        organization_id=org.id if org else None,
        project_id=(project_id if (not org_scope and project_id) else None),
        timeout_ms=timeout_ms,
    )
    if ids:
        with get_reader(deadline) as reader:
            reader.timeout_ms = timeout_ms
            survivors = reader.remap_groups(USER_REMAP, ids)
        ids = list(dict.fromkeys(survivors.get(one, one) for one in ids))

    display_row = None
    if ids:
        # This finite metadata read labels the single-user detail view only; it
        # never decides membership. Missing or stale metadata leaves the labels
        # to the page enrichment below.
        end_user_qs = EndUser.objects.filter(user_id=user_id)
        if org:
            end_user_qs = end_user_qs.filter(organization=org)
        if not org_scope and project_id:
            end_user_qs = end_user_qs.filter(project_id=project_id)
        display_row = end_user_qs.values(
            "id", "user_id", "user_id_type", "user_id_hash"
        ).first()
    return ids, display_row


def _retire_session_scores(project_id, organization_id, session_ids, *, trace_ids=()):
    """Soft-delete the scores on deleted sessions, and those on their Postgres
    traces ``trace_ids`` and the spans of these, as a trace delete does.

    ``session_ids`` are every id the sessions are stored under (``merged_ids``).
    The caller has entered ``cooperative_pg_response_writer()`` before its
    first row lock.
    """
    from tracer.services.trace_delete import retire_trace_scores, session_scores

    now = timezone.now()
    # updated_at moves too, as in retire_trace_scores.
    session_scores(project_id, organization_id, session_ids).update(
        deleted=True, deleted_at=now, updated_at=now
    )
    if trace_ids:
        retire_trace_scores(
            project_id,
            organization_id,
            trace_ids,
            span_ids=ObservationSpan._base_manager.filter(
                project_id=project_id, trace_id__in=trace_ids
            ).values("id"),
            match_unstamped=True,
        )


def _soft_delete_trace_session_tree(trace_sessions):
    """Delete sessions and their same-project descendants in one transaction."""
    from django.db.models import Q

    from tracer.services.analysis_retention import (
        merged_ids,
        read_session_aliases,
        retire_analysis_sources,
    )
    from tracer.services.attachments.retention import (
        run_deletion_hook,
        tombstone_deleted_traces,
    )
    from tracer.services.attachments.session_deletion import sweep_deleted_sessions
    from tracer.services.trace_delete import retire_merged_copies_later

    # Keep the request's project mapping before reading fresh database rows.
    authorized = {session.pk: session.project_id for session in trace_sessions}
    if not authorized:
        return
    # A read of the span store, so before the projects are locked.
    session_aliases = read_session_aliases(authorized)

    # The scores go in this transaction: their writer gate before any row.
    with cooperative_pg_response_writer(), transaction.atomic():
        # Match project deletion and analysis writers' project-first lock order.
        organization_of = dict(
            Project._base_manager.select_for_update(no_key=True)
            .filter(pk__in=set(authorized.values()))
            .order_by("pk")
            .values_list("pk", "organization_id")
        )
        sessions = list(
            TraceSession.no_workspace_objects.select_for_update()
            .filter(pk__in=authorized)
            .order_by("pk")
        )
        if {session.pk: session.project_id for session in sessions} != authorized:
            raise ValidationError("Session ownership changed; refresh and retry.")

        by_project = defaultdict(list)
        for session in sessions:
            by_project[session.project_id].append(session.pk)
        now = timezone.now()
        for project_id in sorted(by_project, key=str):
            session_ids = by_project[project_id]
            traces = Trace.no_workspace_objects.filter(
                session_id__in=session_ids,
                project_id=project_id,
            )
            trace_ids = list(
                traces.select_for_update().order_by("pk").values_list("pk", flat=True)
            )
            spans = ObservationSpan.no_workspace_objects.filter(
                trace_id__in=trace_ids,
                project_id=project_id,
                trace__project_id=project_id,
                trace__session_id__in=session_ids,
            )
            # Lock children before writing so their parent cannot change
            # between the project check and update.
            span_ids = list(
                spans.select_for_update(of=("self",))
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            spans.filter(pk__in=span_ids).update(deleted=True, deleted_at=now)
            # Queue the erasure of the traces' stored spans on commit.
            trajectdb_deletes.delete_traces_on_commit(project_id, trace_ids)

            # Mark the already-locked sessions deleted before retiring analysis
            # sources so deleted_source_ids() sees them and retires every change
            # explanation holding an example pair.
            TraceSession.no_workspace_objects.filter(
                pk__in=session_ids,
                project_id=project_id,
            ).update(deleted=True, deleted_at=now)

            # Retire Instant eval runs (InstantEvalRun -> EvalTask) before
            # locking EvalLogger entries so every path keeps the canonical
            # InstantEvalRun -> EvalTask -> EvalLogger -> InstantEvalAnswer order.
            project_trace_ids = list(
                Trace._base_manager.filter(
                    project_id=project_id, session_id__in=session_ids
                ).values_list("id", flat=True)
            )
            merged_session_ids, unchecked = merged_ids(session_ids, session_aliases)
            retire_analysis_sources(
                project_id=project_id,
                trace_ids=project_trace_ids,
                session_ids=merged_session_ids,
                unchecked=unchecked,
            )
            retire_merged_copies_later(project_id, unchecked, whole=True)
            _retire_session_scores(
                project_id,
                organization_of[project_id],
                merged_session_ids,
                trace_ids=trace_ids,
            )

            config_scope = Q(custom_eval_config__isnull=True) | Q(
                custom_eval_config__project_id=project_id,
            )
            # A span may be stored without a PostgreSQL row. A PostgreSQL span
            # from another project, even when deleted, is not an absent span.
            pg_span = ObservationSpan._base_manager.filter(
                pk=OuterRef("observation_span_id")
            )
            owned_span = pg_span.filter(
                project_id=project_id, trace_id=OuterRef("trace_id")
            )
            soft_delete_eval_results(
                EvalLogger.no_workspace_objects.filter(
                    config_scope,
                    ~Exists(pg_span) | Exists(owned_span),
                    trace_id__in=trace_ids,
                    trace__project_id=project_id,
                    trace__session_id__in=session_ids,
                    trace_session__isnull=True,
                ).order_by("pk")
            )
            # Materialize before the soft-delete manager hides the updated rows.
            deleted_traces = list(
                traces.filter(pk__in=trace_ids).only("id", "project_id")
            )
            traces.filter(pk__in=trace_ids).update(deleted=True, deleted_at=now)
            # Only the locked, same-project parents may tombstone attachment media.
            tombstone_deleted_traces(deleted_traces)
            soft_delete_eval_results(
                EvalLogger.no_workspace_objects.filter(
                    config_scope,
                    trace_session_id__in=session_ids,
                    trace_session__project_id=project_id,
                    trace__isnull=True,
                    observation_span__isnull=True,
                ).order_by("pk")
            )

            # The durable PG session marker denies grants even if cleanup fails.
            def _run_sweep(target_project_id: object = project_id) -> None:
                run_deletion_hook(sweep_deleted_sessions, project_id=target_project_id)

            transaction.on_commit(_run_sweep)


class TraceSessionView(BaseModelViewSetMixin, ModelViewSet):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()
    serializer_class = TraceSessionSerializer

    def _empty_session_list_response(self, project=None, *, export=False):
        if export:
            return self._gm.success_response(
                {
                    "table": {
                        "total_cost",
                        "duration",
                        "total_traces_count",
                        "start_time",
                        "end_time",
                        "first_message",
                        "last_message",
                        "session_id",
                        "created_at",
                    }
                }
            )

        return self._gm.success_response(
            {
                "metadata": {"total_rows": 0},
                "table": [],
                "config": ensure_project_session_property_identities(
                    (project.session_config if project else None)
                    or get_default_project_session_config()
                ),
            }
        )

    def get_queryset(self):
        trace_session_id = self.kwargs.get("pk")
        # Get base queryset with automatic filtering from mixin
        queryset = (
            super()
            .get_queryset()
            .filter(
                _project_workspace_scope_q(self.request),
                project__deleted=False,
            )
        )

        if trace_session_id:
            queryset = queryset.filter(id=trace_session_id)

        project_id = self.request.query_params.get("project_id")
        if project_id:
            queryset = queryset.filter(project_id=project_id)

        return queryset

    @staticmethod
    def _load_or_create_owned_overlay(
        trace_session_id,
        *,
        project_id,
        expected_project_id=None,
    ):
        """Lock or create the session overlay and enforce its owning project."""
        from tracer.models.trace_session import TraceSessionOverlay

        owner_project_id = (
            expected_project_id if expected_project_id is not None else project_id
        )
        overlay_manager = TraceSessionOverlay._base_manager.using("default")
        locked_qs = overlay_manager.select_for_update(of=("self",))
        overlay = locked_qs.filter(trace_session_id=trace_session_id).first()
        if overlay is None:
            try:
                with transaction.atomic():
                    overlay = overlay_manager.create(
                        trace_session_id=trace_session_id,
                        project_id=project_id,
                    )
                    return overlay, True
            except IntegrityError:
                overlay = locked_qs.filter(trace_session_id=trace_session_id).first()
                if overlay is None:
                    raise ValidationError(
                        "Session ownership changed; refresh and retry."
                    ) from None

        if str(overlay.project_id) != str(owner_project_id):
            raise ValidationError("Session ownership changed; refresh and retry.")
        return overlay, False

    @staticmethod
    def _upsert_overlay(
        trace_session_id,
        *,
        project_id,
        bookmarked,
        display_name,
        expected_project_id=None,
    ):
        """Single write path for the TraceSessionOverlay (DESIGN §5 / §5.1).

        Used by BOTH the PG-backed ``perform_update`` (post-save mirror) and
        the collector-session path (no PG ``TraceSession`` row). One invariant,
        one code path, no drift.
        """
        with transaction.atomic():
            overlay, created = TraceSessionView._load_or_create_owned_overlay(
                trace_session_id,
                project_id=project_id,
                expected_project_id=expected_project_id,
            )
            if overlay.deleted:
                raise Http404("Trace session not found")
            update_fields = ["bookmarked", "display_name", "updated_at"]
            if not created and str(overlay.project_id) != str(project_id):
                overlay.project_id = project_id
                update_fields.insert(0, "project_id")
            overlay.bookmarked = bookmarked
            overlay.display_name = display_name
            overlay.save(update_fields=update_fields)

    def perform_update(self, serializer):
        """Persist a TraceSession update AND mirror the UI overlay (slice 2b).

        The overlay fields are read from the POST-SAVE instance, never from
        ``validated_data``: a partial PATCH (e.g. only ``{"bookmarked": true}``)
        carries no ``name``, so sourcing ``display_name`` from ``validated_data``
        would clobber an existing rename. ``instance`` always reflects the full
        current state.
        """
        original_project_id = serializer.instance.project_id
        target_project = serializer.validated_data.get("project")
        target_project_id = (
            target_project.pk if target_project is not None else original_project_id
        )
        lock_project_ids = sorted(
            {pid for pid in (original_project_id, target_project_id) if pid},
            key=str,
        )
        # Saving the overlay takes the writer gate, which a session delete takes
        # before the project: in any other order the two could deadlock.
        with cooperative_pg_response_writer(), transaction.atomic():
            if lock_project_ids:
                list(
                    Project._base_manager.select_for_update(no_key=True)
                    .filter(pk__in=lock_project_ids)
                    .order_by("pk")
                    .values_list("pk", flat=True)
                )
            locked_session = (
                TraceSession.no_workspace_objects.select_for_update()
                .filter(pk=serializer.instance.pk)
                .first()
            )
            if locked_session is None or str(locked_session.project_id) != str(
                original_project_id
            ):
                raise ValidationError("Session ownership changed; refresh and retry.")
            instance = serializer.save()
            self._upsert_overlay(
                instance.id,
                project_id=instance.project_id,
                expected_project_id=original_project_id,
                bookmarked=instance.bookmarked,
                display_name=instance.name,
            )

    @staticmethod
    def _build_update_response(session_id, *, project_id, bookmarked, name, created_at):
        """Shared response builder for PATCH — same shape for PG and collector sessions.

        Uses ``TraceSessionSerializer``'s ``DateTimeField`` to format
        ``created_at`` so both paths produce the same ISO representation.
        """
        from rest_framework.fields import DateTimeField

        dt_field = DateTimeField()
        return Response(
            {
                "id": str(session_id),
                "project": str(project_id),
                "bookmarked": bookmarked,
                "name": name,
                "created_at": dt_field.to_representation(created_at),
            }
        )

    def update(self, request, *args, **kwargs):
        # Narrow the Http404 catch to the object lookup ONLY. Any 404 from
        # validation, signals, or nested lookups must propagate normally.
        partial = kwargs.get("partial", False)
        try:
            instance = self.get_object()
        except Http404:
            return self._update_ch_only_session(request, partial=partial)
        # PG path — standard DRF validate+save, then the shared response
        # builder so both paths produce byte-identical JSON shapes.
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        instance = serializer.instance
        return self._build_update_response(
            instance.id,
            project_id=instance.project_id,
            bookmarked=instance.bookmarked,
            name=instance.name,
            created_at=instance.created_at,
        )

    def _update_ch_only_session(self, request, *, partial):
        """Overlay-only write path for a collector session (no PG row)."""
        trace_session_id = self.kwargs.get("pk")
        session_fields = _resolve_ch_session_fields(request, trace_session_id)
        if not session_fields:
            raise Http404("Trace session not found")

        serializer = self.get_serializer(data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data

        project_id = session_fields["project_id"]
        requested_project = validated.get("project")
        if requested_project is not None and str(requested_project.pk) != str(
            project_id
        ):
            raise ValidationError("Session ownership changed; refresh and retry.")

        canonical_session_id = str(
            session_fields.get("canonical_session_id") or trace_session_id
        )
        current_bookmarked = bool(session_fields.get("bookmarked"))
        current_name = session_fields.get("display_name")
        new_bookmarked = (
            validated["bookmarked"]
            if validated.get("bookmarked") is not None
            else current_bookmarked
        )
        new_name = validated.get("name", current_name)

        # The writer gate before the project, as in perform_update().
        with cooperative_pg_response_writer(), transaction.atomic():
            list(
                Project._base_manager.select_for_update(no_key=True)
                .filter(pk=project_id)
                .values_list("pk", flat=True)
            )
            pg_session = (
                TraceSession._base_manager.using("default")
                .select_for_update()
                .filter(pk=canonical_session_id)
                .first()
            )
            if pg_session is not None:
                if str(pg_session.project_id) != str(project_id):
                    raise ValidationError(
                        "Session ownership changed; refresh and retry."
                    )
                if pg_session.deleted:
                    raise Http404("Trace session not found")
            self._upsert_overlay(
                canonical_session_id,
                project_id=project_id,
                bookmarked=new_bookmarked,
                display_name=new_name,
            )

        return self._build_update_response(
            canonical_session_id,
            project_id=project_id,
            bookmarked=new_bookmarked,
            name=new_name,
            created_at=session_fields.get("first_seen"),
        )

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
        except Http404:
            return self._destroy_ch_only_session(request)
        self.perform_destroy(instance)
        return Response(status=drf_status.HTTP_204_NO_CONTENT)

    @staticmethod
    def _retire_deleted_session_again(request, trace_session_id) -> bool:
        """Queue the span tombstones of an already deleted collector session.

        The list, count and export show a session while it has live spans. If
        the task queued by its delete was lost, the session stays there, and
        deleting it again is what a person does next. Only a deletion marker
        in the caller's projects counts; ``False`` means there is none. With
        no live span left, the task only has the eval results swept again.
        """
        from tracer.models.trace_session import TraceSessionOverlay

        project_id = (
            TraceSessionOverlay._base_manager.using("default")
            .filter(
                trace_session_id=trace_session_id,
                deleted=True,
                project_id__in=_project_queryset_for_request(request).values("id"),
            )
            .values_list("project_id", flat=True)
            .first()
        )
        if project_id is None:
            return False
        trajectdb_deletes.delete_sessions_on_commit(project_id, [trace_session_id])
        return True

    def _destroy_ch_only_session(self, request):
        """Soft-delete a collector session (no PG row) under the same tenant gate."""
        from datetime import UTC, datetime

        from tracer.models.trace_session import TraceSessionOverlay
        from tracer.services.trajectdb.client import get_trajectdb_client
        from tracer.services.trajectdb.errors import TrajectDbError
        from tracer.services.trajectdb.writers.adapter import epoch_ns
        from tracer.services.trajectdb.writers.dimensions import (
            CuratedSession,
            session_row,
        )

        trace_session_id = self.kwargs.get("pk")
        session_fields = _resolve_ch_session_fields(request, trace_session_id)
        if not session_fields:
            if self._retire_deleted_session_again(request, trace_session_id):
                return Response(status=drf_status.HTTP_204_NO_CONTENT)
            raise Http404("Trace session not found")

        project_id = session_fields["project_id"]
        canonical_session_id = str(
            session_fields.get("canonical_session_id") or trace_session_id
        )

        from tracer.services.analysis_retention import (
            merged_ids,
            read_session_aliases,
            retire_analysis_sources,
        )
        from tracer.services.trace_delete import retire_merged_copies_later

        # A read of the span store, so before the project is locked.
        merged_session_ids, unchecked = merged_ids(
            [canonical_session_id], read_session_aliases([canonical_session_id])
        )

        # Commit the local marker and analysis cleanup together before publishing
        # the stored marker. Keep any existing overlay in its original project.
        # The scores go too: their writer gate before any row.
        with cooperative_pg_response_writer(), transaction.atomic():
            organization_id = (
                Project._base_manager.select_for_update(no_key=True)
                .filter(pk=project_id)
                .values_list("organization_id", flat=True)
                .first()
            )
            pg_session = (
                TraceSession._base_manager.using("default")
                .select_for_update()
                .filter(pk=canonical_session_id)
                .first()
            )
            if pg_session is not None:
                if str(pg_session.project_id) != str(project_id):
                    raise ValidationError(
                        "Session ownership changed; refresh and retry."
                    )
            overlay, _ = self._load_or_create_owned_overlay(
                canonical_session_id,
                project_id=project_id,
            )
            now = timezone.now()
            TraceSessionOverlay._base_manager.filter(
                pk=overlay.pk, project_id=project_id
            ).update(
                deleted=True,
                deleted_at=now,
                display_name=None,
                bookmarked=False,
                updated_at=now,
            )
            retire_analysis_sources(
                project_id=project_id,
                session_ids=merged_session_ids,
                unchecked=unchecked,
            )
            retire_merged_copies_later(project_id, unchecked, whole=True)
            _retire_session_scores(project_id, organization_id, merged_session_ids)
            # The session list, count and export aggregate live spans, so the
            # session only leaves them once its spans are erased, as the public
            # thread delete does. Queued on commit; the task widens the
            # survivor id to its remap group. PG Trace rows stamped with this
            # session id (if any) are not soft-deleted.
            trajectdb_deletes.delete_sessions_on_commit(
                project_id, [canonical_session_id]
            )

        # The stored session is replaced by a deleted row of a newer version.
        now = datetime.now(UTC)
        marker = session_row(
            CuratedSession(
                project_id,
                canonical_session_id,
                session_fields.get("external_session_id") or "",
            ),
            version_ns=epoch_ns(now),
            first_seen=session_fields.get("first_seen") or now,
            deleted=True,
        )
        try:
            get_trajectdb_client().insert_rows("curated_trace_sessions", [marker])
        except TrajectDbError as e:
            logger.warning(
                "stored_session_delete_marker_failed",
                trace_session_id=str(canonical_session_id),
                error_type=type(e).__name__,
            )
        from tracer.services.attachments.retention import run_deletion_hook
        from tracer.services.attachments.session_deletion import sweep_deleted_sessions

        # The committed PG marker denies existing grants, whatever became of the row.
        # Queue bounded erasure now; the lifecycle sweep retries outages and the tail.
        run_deletion_hook(sweep_deleted_sessions, project_id=project_id)

        return Response(status=drf_status.HTTP_204_NO_CONTENT)

    def perform_destroy(self, instance):
        _soft_delete_trace_session_tree([instance])

    @validated_request(
        read_post=True,
        query_serializer=TraceSessionRetrieveQuerySerializer,
        responses={
            200: TraceSessionDetailResponseSerializer,
            400: ApiErrorResponseSerializer,
        },
    )
    @action(
        detail=True, methods=["get", "post"], url_path="query", pagination_class=None
    )
    def retrieve_query(self, request, *args, **kwargs):
        """Read the same authorized detail without putting filters in the URL."""
        return self.retrieve(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        try:
            query_data = getattr(request, "validated_query_data", None)
            if query_data is None:
                query_serializer = TraceSessionRetrieveQuerySerializer(
                    data=request.query_params
                )
                if not query_serializer.is_valid():
                    return self._gm.bad_request(query_serializer.errors)
                query_data = query_serializer.validated_data

            trace_session_id = self.kwargs.get("pk")

            service = TrajectDbQueryService()

            try:
                trace_session = self.get_queryset().get(id=trace_session_id)
                project_id = trace_session.project.id
                session_name = trace_session.name
            except TraceSession.DoesNotExist:
                session_fields = _resolve_ch_session_fields(request, trace_session_id)
                if not session_fields:
                    return self._gm.bad_request("Session not found.")
                project_id = session_fields["project_id"]
                session_name = session_fields.get("display_name") or session_fields.get(
                    "external_session_id"
                )

            return self._retrieve_detail(
                request,
                trace_session_id,
                project_id,
                service,
                query_data,
                session_name=session_name,
            )
        except OperationalError as e:
            logger.exception(
                "trace_session_retrieve_timeout",
                session_id=str(self.kwargs.get("pk")),
                error=str(e),
            )
            return Response(
                {
                    "status": False,
                    "result": (
                        "Session detail unavailable: query exceeded time "
                        "budget. Retry shortly."
                    ),
                },
                status=drf_status.HTTP_504_GATEWAY_TIMEOUT,
            )
        except Exception as e:
            if is_read_unavailable_error(e):
                logger.warning(
                    "trace_session_detail_unavailable",
                    session_id=str(self.kwargs.get("pk")),
                    error_type=type(e).__name__,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Session details are temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            logger.exception(
                "trace_session_retrieve_failed",
                session_id=str(self.kwargs.get("pk")),
                error=str(e),
            )
            return self._gm.bad_request("Error retrieving trace session.")

    def _retrieve_detail(
        self,
        request,
        trace_session_id,
        project_id,
        service,
        query_data,
        session_name=None,
    ):
        """Read a session's detail. ``session_name`` is the session's own ID, as
        the customer's app sent it and the list of sessions shows it."""
        page_number = query_data["page_number"]
        page_size = query_data["page_size"]
        page_start = page_number * page_size
        navigation = query_data.get("navigation", "list")
        read_deadline = ReadDeadline.start(SESSION_LIST_WALL_DEADLINE_MS)

        def neighbours():
            next_session_id, previous_session_id = get_session_navigation(
                request,
                project_id,
                trace_session_id,
                query_data,
                deadline=read_deadline,
            )
            return {
                "next_session_id": next_session_id,
                "previous_session_id": previous_session_id,
            }

        # A reader who has the words already asks for the neighbours alone:
        # no totals and no traces are read again for them.
        if navigation == "only":
            return self._gm.success_response(
                {
                    "session_metadata": {
                        "session_id": str(trace_session_id),
                        **neighbours(),
                    },
                    "response": [],
                    "next": False,
                }
            )
        with_neighbours = page_number == 0 and navigation == "list"

        session_group_ids = _expand_session_group(
            service, str(trace_session_id), deadline=read_deadline
        )

        # The first words say how many evals the session's tab lists, so that
        # nobody asks for them to show their number. Counted beside the other
        # reads; the words never fail for it, nor wait long, and the count is
        # cancelled once nobody waits for it any more.
        counting = None
        if page_number == 0 and navigation == "none":
            own_config_ids = _project_eval_config_ids(project_id)
            pool = ThreadPoolExecutor(max_workers=1)
            counting = pool.submit(
                _count_session_evals,
                service,
                list(session_group_ids),
                own_config_ids,
                read_deadline.remaining_ms(_EVAL_COUNT_CAP_MS),
            )
            pool.shutdown(wait=False)

        def eval_count():
            if counting is None:
                return {}
            try:
                seconds = read_deadline.remaining_ms(_EVAL_COUNT_CAP_MS) / 1000
                return {"total_evals": counting.result(timeout=seconds)}
            except Exception as exc:
                logger.warning(
                    "session_retrieve_eval_count_unavailable",
                    error_type=type(exc).__name__,
                    exc_info=True,
                )
                return {"total_evals": None}

        def read(statement, cap_ms=SESSION_LIST_QUERY_TIMEOUT_MS):
            return read_rows(service, statement, deadline=read_deadline, cap_ms=cap_ms)

        totals = read(session_totals(project_id, session_group_ids), 5_000)[0]
        capture_fields = _capture_coverage(totals)
        session_start = totals["session_start"]
        session_end = totals["session_end"]
        duration = 0
        if session_start and session_end:
            duration = (session_end - session_start).total_seconds()

        user_id_label = None
        try:
            from tracer.services.trajectdb.end_user_dict_reader import (
                resolve_end_user_fields,
            )

            newest = read(session_newest_user(project_id, session_group_ids), 1_500)
            if newest:
                end_user_id = str(newest[0]["end_user_id"])
                user_map = resolve_end_user_fields(
                    [end_user_id],
                    project_ids=[project_id],
                    timeout_ms=read_deadline.remaining_ms(1_500),
                )
                user_id_label = (user_map.get(end_user_id) or {}).get("user_id")
        except Exception as exc:
            # A label only: the session is shown without it.
            logger.warning(
                "session_retrieve_user_id_resolve_failed",
                error_type=type(exc).__name__,
            )

        session_metadata = {
            "session_id": str(trace_session_id),
            "session_name": session_name or None,
            "duration": duration,
            "total_cost": totals["total_cost"] if totals["total_traces"] else 0,
            "total_traces": totals["total_traces"] or 0,
            "start_time": format_datetime_to_iso(session_start),
            "end_time": format_datetime_to_iso(session_end),
            "total_tokens": totals["total_tokens"] or 0,
            "user_id": user_id_label,
        }

        found = read(
            session_traces(
                project_id, session_group_ids, limit=page_size + 1, offset=page_start
            )
        )
        has_next = len(found) > page_size
        traces_data = found[:page_size]
        if traces_data:
            words = {
                row["trace_id"]: row
                for row in read(
                    session_trace_words(
                        project_id,
                        session_group_ids,
                        [row["trace_id"] for row in traces_data],
                    )
                )
            }
            for row in traces_data:
                row.update(words.get(row["trace_id"], {}))

        if not traces_data:
            if with_neighbours:
                session_metadata.update(neighbours())
            session_metadata.update(eval_count())
            return self._gm.success_response(
                {
                    "session_metadata": session_metadata,
                    **capture_fields,
                    "response": [],
                    "next": False,
                }
            )

        # The eval table has no project_id and customer trace IDs are not
        # globally unique, so the read names the project's own configs. A failed
        # read must surface, not look like "this session has no eval scores".
        trace_ids = [r["trace_id"] for r in traces_data]
        own_configs = CustomEvalConfig.objects.filter(
            NOT_A_RESCORE_COPY, project_id=project_id, deleted=False
        )
        own_ids = [str(config_id) for config_id in own_configs.values_list("id", flat=True)]
        eval_rows = (
            read(trace_eval_scores(trace_ids, own_ids), 5_000) if own_ids else []
        )
        eval_configs = (
            list(
                own_configs.filter(
                    id__in={row["config_id"] for row in eval_rows}
                ).select_related("eval_template")
            )
            if eval_rows
            else []
        )

        eval_map = {}
        if eval_configs:
            # Pass/Fail, reason and numeric evaluators also write
            # output_str_list: only choice templates read it as choices.
            output_types = {
                str(c.id): (
                    derive_output_type(c.eval_template) if c.eval_template else None
                )
                for c in eval_configs
            }
            for row in eval_rows:
                key = (row["trace_id"], row["config_id"])
                # Choices first, as the trace list does: a CHOICES row can
                # carry a coerced 0 bool/float that is not its result.
                choices = _chosen_labels(
                    row.get("str_lists") or [], output_types.get(row["config_id"])
                )
                if choices:
                    eval_map[key] = {"score": choices, "type": "choices"}
                elif row.get("float_count", 0) > 0:
                    eval_map[key] = {"score": row["float_score"], "type": "float"}
                elif row.get("bool_count", 0) > 0:
                    eval_map[key] = {"score": row["bool_score"], "type": "bool"}
                elif (row.get("error_count", 0) or 0) > 0:
                    # No completed score but the eval errored — surface an error
                    # marker (errored wins over the non-terminal states).
                    eval_map[key] = {"type": "error"}
                else:
                    # No completed score: surface the eval's lifecycle status
                    # (skipped > running > pending) so the cell renders a
                    # loading / pending / skipped state instead of vanishing.
                    marker = _unfinished_eval_marker(row)
                    if marker is not None:
                        eval_map[key] = {"type": "status", **marker}

        # The session's traces are served as a list is: with no attachment
        # reference in their content.
        from simulate.utils.recording_visibility import without_attachment_references

        response = []
        for trace_row in traces_data:
            trace_id_str = trace_row["trace_id"]
            result = {
                "trace_id": trace_id_str,
                "input": without_attachment_references(trace_row.get("input")),
                "output": without_attachment_references(trace_row.get("output")),
                "system_metrics": {
                    "total_latency_ms": trace_row.get("root_latency_ms", 0),
                    "user_id": user_id_label,
                    "total_cost": trace_row.get("total_cost", 0),
                    "start_time": format_datetime_to_iso(
                        trace_row.get("trace_min_start_time")
                    ),
                    "total_tokens": trace_row.get("total_tokens", 0),
                    "input_tokens": trace_row.get("input_tokens", 0),
                    "output_tokens": trace_row.get("output_tokens", 0),
                },
                "tool_count": trace_row.get("tool_count"),
                "failed_tool_count": trace_row.get("failed_tool_count"),
                "failed_tools": list(trace_row.get("failed_tools") or []),
                "run_failed": bool(trace_row.get("run_failed")),
            }

            eval_metrics = {}
            for config in eval_configs:
                config_id_str = str(config.id)
                key = (trace_id_str, config_id_str)
                data = eval_map.get(key)
                if data and data["type"] in ("float", "bool", "choices"):
                    eval_metrics[config_id_str] = {
                        "score": data["score"],
                        "name": config.name,
                        "explanation": None,
                    }
                elif data and data["type"] == "error":
                    eval_metrics[config_id_str] = {
                        "score": None,
                        "name": config.name,
                        "explanation": None,
                        "error": True,
                    }
                elif data and data["type"] == "status":
                    entry = {
                        "score": None,
                        "name": config.name,
                        "explanation": data.get("skipped_reason"),
                        "status": data["status"],
                    }
                    if data.get("skipped_reason"):
                        entry["skipped_reason"] = data["skipped_reason"]
                    eval_metrics[config_id_str] = entry

            result["evals_metrics"] = eval_metrics
            response.append(result)

        if with_neighbours:
            session_metadata.update(neighbours())
        session_metadata.update(eval_count())

        return self._gm.success_response(
            {
                "session_metadata": session_metadata,
                **capture_fields,
                "response": response,
                "next": has_next,
            }
        )

    @validated_request(
        query_serializer=TraceSessionFilterValuesQuerySerializer,
        responses={
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    def get_session_filter_values(self, request, *args, **kwargs):
        """
        Return distinct values for a session-level column.
        Used by the filter panel's value picker for session-specific fields
        (session_id, user_id, first_message, etc.).

        Query params:
            project_id: required
            column: canonical session column name, e.g. "session_id"
            search: optional search substring
            page: page number (0-based), default 0
            page_size: default 50
        """
        read_deadline = ReadDeadline.start(SESSION_FILTER_VALUE_WALL_DEADLINE_MS)
        try:
            query_serializer = TraceSessionFilterValuesQuerySerializer(
                data=request.query_params
            )
            if not query_serializer.is_valid():
                return self._gm.bad_request(query_serializer.errors)

            query_params = query_serializer.validated_data
            project_id = str(query_params["project_id"])
            if not _read_session_filter_project_in_scope(
                request=request,
                project_id=project_id,
                deadline=read_deadline,
            ):
                return self._gm.bad_request("Project not found")
            column = query_params["column"]
            search = query_params.get("search", "")
            page = query_params.get("page", 0)
            page_size = query_params.get("page_size", 50)

            if column not in {"session_id", "user_id", "first_message", "last_message"}:
                return self._gm.bad_request("Unsupported session filter column.")

            service = TrajectDbQueryService()
            position = {"limit": page_size + 1, "offset": page * page_size}
            organization = request_organization(request)

            def read(statement):
                return read_rows(
                    service,
                    statement,
                    deadline=read_deadline,
                    cap_ms=SESSION_LIST_QUERY_TIMEOUT_MS,
                )

            if column == "session_id":
                # A merged session is stored under each of its ids and listed
                # once, under the surviving one.
                found = read(session_name_values(project_id, search=search, **position))
                has_more = len(found) > page_size
                page_rows = found[:page_size]
                session_ids = [str(row["val"]) for row in page_rows]
                from tracer.services.trajectdb.trace_session_dict_reader import (
                    resolve_session_fields,
                )

                if session_ids:
                    read_deadline.remaining_ms(floor_ms=1)
                from tracer.services.attachments import session_deletion

                deleted_ids = session_deletion.deleted_survivor_ids(
                    [project_id], session_ids, deadline=read_deadline
                )
                session_fields = resolve_session_fields(
                    session_ids,
                    project_id=project_id,
                    deadline=read_deadline,
                )
                values = []
                for row in page_rows:
                    value = str(row["val"])
                    if value in deleted_ids:
                        continue
                    fields = session_fields.get(value, {})
                    label = (
                        fields.get("display_name")
                        or fields.get("external_session_id")
                        or row.get("label")
                        or value
                    )
                    values.append({"value": value, "label": str(label)})
                # An option is known by its session: a URL in its name is served
                # when a trace of the session is.
                named = {
                    one["value"] for one in values if value_holds_a_url(one["label"])
                }
                hidden = named - _sessions_with_a_served_trace(
                    service, project_id, named, organization, read_deadline
                )
                values = [one for one in values if one["value"] not in hidden]
                return self._gm.success_response({"values": values, "next": has_more})

            if column in {"first_message", "last_message"}:
                window = RequestWindow.of([])
                messages = SessionPage(project_ids=[project_id], filters=[], window=window)
                found = read(
                    messages.message_values(
                        "first" if column == "first_message" else "last",
                        search=search,
                        **position,
                    )
                )
                has_more = len(found) > page_size
                page_rows = found[:page_size]
                named = {
                    str(row["session_id"])
                    for row in page_rows
                    if value_holds_a_url(row["val"])
                }
                hidden = named - _sessions_with_a_served_trace(
                    service, project_id, named, organization, read_deadline
                )
                return self._gm.success_response(
                    {
                        "values": [
                            row["val"]
                            for row in page_rows
                            if str(row["session_id"]) not in hidden
                            or not value_holds_a_url(row["val"])
                        ],
                        "next": has_more,
                        "query_complete": True,
                        "query_status": "complete",
                        "query_window_start": window.start.isoformat(),
                        "query_window_end": window.end.isoformat(),
                    }
                )

            found = read(user_name_values(project_id, search=search, **position))
            has_more = len(found) > page_size
            user_values = [str(row["val"]) for row in found[:page_size]]
            named = {value for value in user_values if value_holds_a_url(value)}
            hidden = named - _user_names_with_a_served_trace(
                service, project_id, named, organization, read_deadline
            )
            user_values = [value for value in user_values if value not in hidden]
            return self._gm.success_response({"values": user_values, "next": has_more})

        except Exception as exc:
            if is_read_budget_error(exc):
                session_logger.warning(
                    "session_filter_values_deadline_exceeded",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Session filter values are temporarily unavailable. Please retry.",
                    code="read_budget_exceeded",
                )
            if is_read_unavailable_error(exc):
                session_logger.warning(
                    "session_filter_values_query_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Session filter values are temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            session_logger.exception(
                "session_filter_values_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                drf_status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Session filter values could not be loaded",
                code="server_error",
            )

    # The POST body carries graph filters only and the handler writes nothing,
    # so workspace Viewers may call it.
    @read_only_post
    @_bounded_session_graph_request
    @validated_request(
        query_serializer=ObserveGraphDataQuerySerializer,
        request_serializer=TraceSessionGraphDataRequestSerializer,
        responses={
            200: ObserveGraphDataResponseSerializer,
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ObserveGraphDataErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["post"])
    def get_session_graph_data(self, request, *args, **kwargs):
        """
        Fetch time-series session metrics for the observe graph.

        Supports the same metric types as the trace graph endpoint:
        - SYSTEM_METRIC: latency, tokens, cost, error_rate, session_count,
          avg_duration (also as duration), avg_traces_per_session,
          total_cost, total_traces_count — all aggregated at session level
        - EVAL: eval scores averaged across sessions
        - ANNOTATION: annotation scores averaged across sessions

        Response shape matches trace graph: {metric_name, data: [{timestamp, value, primary_traffic}]}
        """
        deadline = kwargs.pop("_graph_action_deadline", None)
        deadline_injected = deadline is not None
        if deadline is None:
            deadline = start_graph_action_deadline()

        def finish(response):
            if deadline_injected:
                return response
            return finish_graph_action_response(deadline, response)

        try:
            body = request.validated_data
            refresh = request.validated_query_data.get("refresh", False)
            project_id = str(body["project_id"])
            with graph_action_postgres_budget(deadline):
                project = _project_queryset_for_request(request).get(id=project_id)
            req_data_config = body["req_data_config"]
            try:
                validate_property_graph_namespace(
                    req_data_config.get("property_id"),
                    expected_definition_source="sessions",
                )
            except ValueError:
                return finish(
                    self._gm.bad_request(
                        "property_id is not valid for this graph endpoint"
                    )
                )
            metric_type = req_data_config.get("type")
            metric_id = str(req_data_config.get("id") or "session_count")
            if metric_type == "SYSTEM_METRIC" and metric_id == "duration":
                metric_id = "avg_duration"
            if project.trace_type != "observe":
                return finish(
                    self._gm.bad_request(
                        "Project id is required and project should be of type observe"
                    )
                )
            if metric_type not in {"SYSTEM_METRIC", "EVAL", "ANNOTATION"}:
                return finish(self._gm.bad_request("Filter property type is not valid"))
            if (
                metric_type == "SYSTEM_METRIC"
                and metric_id not in SESSION_SYSTEM_METRICS
            ):
                return finish(self._gm.bad_request("Session graph metric is not valid"))
            # PostgreSQL is asked only who owns the config; every value of the
            # chart is read from TrajectDB.
            if metric_type == "EVAL":
                with graph_action_postgres_budget(deadline):
                    eval_config_available = CustomEvalConfig.objects.filter(
                        id=metric_id,
                        project_id=project_id,
                        deleted=False,
                    ).exists()
                if not eval_config_available:
                    return finish(
                        self._gm.bad_request(
                            "Evaluation config is not available for this project"
                        )
                    )

            filters = bind_request_my_annotations_principal(
                request,
                body["filters"],
            )
            filters = graph_execution_filters(filters)
            # A list opened from a topic holds the topic's sessions: so does
            # the chart over it. Only ``topic`` names one, never a filter.
            if holds_topic(filters):
                return finish(self._gm.bad_request("Filter column is not valid"))
            if body.get("topic"):
                with graph_action_postgres_budget(deadline):
                    filters += chart_topic_filters(request, project_id, body["topic"])
            graph_organization_id, graph_workspace_id = _session_graph_scope(
                request, project
            )
            service = TrajectDbQueryService()
            interval = body["interval"]
            try:
                if metric_type == "SYSTEM_METRIC":
                    graph = _session_system_graph(
                        service,
                        project_id,
                        filters,
                        interval=interval,
                        metric_id=metric_id,
                        timeout_ms=graph_action_remaining_ms(deadline),
                    )
                else:
                    fetch = (
                        fetch_eval_graph_ch
                        if metric_type == "EVAL"
                        else fetch_annotation_graph_ch
                    )
                    graph = fetch(
                        analytics=service,
                        project_id=project_id,
                        filters=filters,
                        interval=interval,
                        req_data_config=req_data_config,
                        observe_type="session",
                        aggregation_context="session",
                        timeout_ms=graph_action_remaining_ms(deadline),
                        refresh=refresh,
                        organization_id=graph_organization_id,
                        workspace_id=graph_workspace_id,
                    )
            except Exception as exc:
                if not is_read_unavailable_error(exc):
                    raise
                session_logger.warning(
                    "session_graph_query_degraded",
                    project_id=project_id,
                    metric_type=metric_type,
                    metric_id=metric_id,
                    error_type=type(exc).__name__,
                )
                graph = degraded_graph_response(metric_id, exc)
                if metric_type == "SYSTEM_METRIC":
                    # The dispatcher stamps every envelope it returns; this one
                    # is built here, so it names its statistic here.
                    graph = with_metric_statistic(graph, "session", metric_id)

            graph.update(
                graph_query_evidence(
                    project_id=project_id,
                    observe_type="session",
                    filters=filters,
                )
            )
            graph = enforce_exact_graph_data_contract(graph)

            # A fully executed, explicitly labelled sample is a usable bounded
            # graph response. Partial/failed reads remain a typed retryable error
            # with no diagnostics of the store exposed to the frontend.
            if not graph_payload_is_publishable(
                graph,
                allow_sampled=False,
            ):
                graph = {
                    **graph,
                    "data": [],
                    "query_complete": False,
                    "query_status": "degraded",
                    "query_sampled": False,
                    "message": (
                        "Session graph data is temporarily unavailable. Please retry."
                    ),
                }
                return finish(
                    self._gm.custom_error_response(
                        drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                        graph,
                        code="service_unavailable",
                    )
                )
            return finish(self._gm.success_response(graph))
        except GraphActionUnavailable:
            if deadline_injected:
                raise
            session_logger.warning(
                "session_graph_action_deadline_exceeded",
                project_id=str(
                    getattr(request, "validated_data", {}).get("project_id", "")
                ),
            )
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Session graph data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Project.DoesNotExist:
            return self._gm.bad_request("Project not found")
        except TopicTooLarge as exc:
            return self._gm.custom_error_response(
                drf_status.HTTP_400_BAD_REQUEST, exc.message, code=exc.code
            )
        except AnnotationLabelNotAvailableError:
            return self._gm.bad_request(
                "Annotation label is not available for this project"
            )
        except UnsupportedFilterShapeError:
            return self._gm.bad_request("Graph filter configuration is invalid")
        except FilterPrincipalContextError as exc:
            return self._gm.bad_request(str(exc))
        except Exception as exc:
            if is_read_unavailable_error(exc):
                session_logger.warning(
                    "session_graph_query_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Session graph data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            session_logger.exception(
                "session_graph_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                drf_status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Session graph data could not be loaded",
                code="server_error",
            )

    @_bounded_session_list_request
    @validated_request(
        read_post=True,
        query_serializer=TraceSessionListTopicQuerySerializer,
        responses={
            200: TraceSessionListResponseSerializer,
            400: ApiErrorResponseSerializer,
            422: PageDepthExceededErrorSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get", "post"], pagination_class=None)
    def list_sessions(self, request, *args, **kwargs):
        """
        List traces filtered by project ID and project version ID with optimized queries.
        """
        try:
            read_deadline = kwargs.pop("_session_list_read_deadline", None)
            if read_deadline is None:
                # ``inspect.unwrap``-based unit boundaries intentionally call
                # this original method without its public wrapper. Preserve a
                # finite read/enrichment budget for that path instead of raising
                # KeyError; real HTTP calls always receive the outer wrapper's
                # earlier deadline and PostgreSQL execute wrapper.
                read_deadline = ReadDeadline.start(SESSION_LIST_WALL_DEADLINE_MS)
            topic_meta = apply_topic_filter(request, project_of_query)
            validated_data = dict(request.validated_query_data)
            if kwargs.get("bounded_export"):
                validated_data.update(
                    page_number=0,
                    page_size=BOUNDED_SESSION_EXPORT_PAGE_SIZE,
                    cursor_mode=True,
                    # Rule B's wall bounds an interactive page, not a
                    # download. The users export already opts out this way.
                    page_wall=False,
                    # TODO: the CSV export ignores custom attribute columns
                    # until its catalog offers them.
                    attribute_keys=[],
                )
            validated_data["filters"] = bind_request_my_annotations_principal(
                request,
                validated_data.get("filters", []),
            )
            filters = list(validated_data.get("filters", []) or [])
            page_number = validated_data.get("page_number", 0)
            page_size = validated_data.get("page_size", 30)
            if _session_page_depth_exceeded(validated_data):
                session_logger.info(
                    "session_list_page_depth_exceeded",
                    page_number=page_number,
                    page_size=page_size,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_422_UNPROCESSABLE_ENTITY,
                    PAGE_DEPTH_EXCEEDED_MESSAGE,
                    code=PAGE_DEPTH_EXCEEDED_CODE,
                )
            export = kwargs.get("export", False) if kwargs else False
            project_id = (
                str(validated_data["project_id"])
                if validated_data.get("project_id")
                else None
            )

            # Org-scoped mode: when no project_id is supplied, list sessions
            # from every project in the org. Used by the cross-project user
            # detail page.
            org_scope = not project_id
            if org_scope:
                org_project_ids = list(
                    _project_queryset_for_request(request)
                    .filter(
                        deleted=False,
                        trace_type__in=("observe", "experiment"),
                    )
                    .exclude(source=ProjectSourceChoices.SIMULATOR.value)
                    .values_list("id", flat=True)
                )
                project = None
                # An organization with no Observe/Experiment projects has an
                # exact empty result. Do not construct a page with
                # ``project_id=None`` (which stringifies to the invalid
                # ``"None"`` scope) or issue any database query.
                if not org_project_ids:
                    return self._empty_session_list_response(export=export)
            else:
                project = _project_queryset_for_request(request).get(id=project_id)
                if project.source == ProjectSourceChoices.SIMULATOR.value:
                    return attach_topic_meta(
                        self._empty_session_list_response(project, export=export),
                        topic_meta,
                    )
                org_project_ids = None

            # A window no span can start in is an exact empty result.
            if RequestWindow.of(filters).empty:
                return attach_topic_meta(
                    self._empty_session_list_response(project, export=export),
                    topic_meta,
                )

            service = TrajectDbQueryService()
            # A THREE-state flag: None = no filter, True = bookmarked only,
            # False = NON-bookmarked only. The bookmarked sessions come from
            # the PG ``TraceSessionOverlay`` and become one more filter on the
            # session's id.
            bookmark_filter = self._build_bookmark_filter(
                validated_data.get("bookmarked"),
                org_project_ids if org_scope else [project_id],
                service=service,
                deadline=read_deadline,
            )
            try:
                session_page = self._list_sessions_page(
                    request,
                    project_id,
                    project,
                    service,
                    validated_data,
                    org_project_ids=org_project_ids,
                    bookmark_filter=bookmark_filter,
                    read_deadline=read_deadline,
                    export=export,
                )
                return attach_topic_meta(session_page, topic_meta)
            except UnsupportedFilterShapeError:
                raise
            except Exception as e:
                if is_skill_replay_overflow(e):
                    raise  # A size refusal, not a failure; answered below.
                logger.exception(
                    "session_list_read_failed",
                    error_type=type(e).__name__,
                )
                if not (is_read_unavailable_error(e)):
                    raise
                # There is one source of sessions and no other to ask: fail
                # closed with a sanitized retryable response.
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Session data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )

        except Project.DoesNotExist:
            return self._gm.bad_request("Project not found")
        except ListCursorError as exc:
            return self._gm.custom_error_response(
                drf_status.HTTP_400_BAD_REQUEST, str(exc), code=exc.code
            )
        except UnsupportedFilterShapeError:
            return self._gm.bad_request("Session filter configuration is invalid")
        except FilterPrincipalContextError as exc:
            return self._gm.bad_request(str(exc))
        except Exception as exc:
            if is_skill_replay_overflow(exc):
                # A SKILL filter over more load keys than one exact replay
                # admits: a fixed size refusal, so retrying cannot help.
                session_logger.warning(
                    "session_list_skill_replay_too_large",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    SKILL_LIST_TOO_LARGE_MESSAGE,
                    code="runtime_read_too_large",
                )
            if is_read_unavailable_error(exc):
                session_logger.warning(
                    "session_list_query_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Session data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            session_logger.exception(
                "session_list_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                drf_status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Session data could not be loaded",
                code="server_error",
            )

    @staticmethod
    def _fetch_end_user_info(
        service,
        page: SessionPage,
        raw_ids: list[str],
        deadline: ReadDeadline,
    ):
        """``{session_id: {user_id, user_id_type, user_id_hash}}`` of a page.

        A session's user is that of its newest span that has one. A session
        without one is absent; a user without a stored name has None for each.
        """
        from tracer.services.trajectdb.end_user_dict_reader import (
            resolve_end_user_fields,
        )

        users = {
            str(row["session_id"]): str(row["end_user_id"])
            for row in read_rows(
                service,
                page.newest_users(raw_ids),
                deadline=deadline,
                cap_ms=SESSION_LIST_ENRICHMENT_TIMEOUT_MS,
            )
        }
        if not users:
            return {}
        fields = resolve_end_user_fields(
            set(users.values()),
            project_ids=page.project_ids,
            timeout_ms=deadline.remaining_ms(SESSION_LIST_ENRICHMENT_TIMEOUT_MS),
        )
        return {session_id: fields[user] for session_id, user in users.items()}

    @staticmethod
    def _fetch_session_names(
        session_ids,
        project_ids=None,
        deadline: ReadDeadline | None = None,
        *,
        project_id_by_session=None,
    ):
        """Resolve ``{session_id -> display name}`` for a page of session ids.

        The name a user gave the session (PG ``TraceSessionOverlay``), else the
        sender's own id of it (``curated_trace_sessions``). ``project_ids``
        keeps both reads to the caller's projects. A session absent from both
        is ``None``.
        """
        from tracer.models.trace_session import TraceSessionOverlay
        from tracer.services.trajectdb.trace_session_dict_reader import (
            resolve_external_session_ids,
        )

        ids = [str(s) for s in (session_ids or []) if s]
        if not ids:
            return {}

        proj_list = [str(p) for p in (project_ids or []) if p]
        session_project_map = {
            str(sid): str(pid)
            for sid, pid in (project_id_by_session or {}).items()
            if sid and pid
        }
        if not proj_list and session_project_map:
            proj_list = sorted(set(session_project_map.values()))

        external_map = resolve_external_session_ids(
            ids,
            project_ids=proj_list or None,
            timeout_ms=(
                deadline.remaining_ms(SESSION_LIST_ENRICHMENT_TIMEOUT_MS)
                if deadline is not None
                else None
            ),
        )

        # display_name override from the PG overlay (UI rename). Soft-id by
        # trace_session_id; always bound by authorized project(s), and matched
        # against the session's actual project when per-session projects exist.
        display_map: dict[str, str | None] = {}
        if proj_list:
            overlay_qs = TraceSessionOverlay.objects.filter(
                trace_session_id__in=ids,
                project_id__in=proj_list,
                deleted=False,
            )
            for tsid, ov_project_id, name in overlay_qs.values_list(
                "trace_session_id", "project_id", "display_name"
            ):
                sid_str = str(tsid)
                expected_pid = session_project_map.get(sid_str)
                if expected_pid is not None and str(ov_project_id) != expected_pid:
                    continue
                display_map[sid_str] = name

        out: dict[str, str | None] = {}
        for sid in ids:
            override = display_map.get(sid)
            out[sid] = override if override else external_map.get(sid)
        return out

    @staticmethod
    def _build_bookmark_filter(
        bookmarked,
        project_ids,
        service=None,
        *,
        deadline: ReadDeadline | None = None,
    ):
        """Build the synthetic ``trace_session_id`` IN/NOT-IN filter for the
        three-state ``bookmarked`` flag, or ``None`` for no filter.

        A bookmark is a PG ``TraceSessionOverlay`` row (``bookmarked=True``):

          • ``None``  → ``None`` (no filter; the list shows everything).
          • ``True``  → ``trace_session_id IN  (overlay bookmarked ids)``. When
            no session is bookmarked the id set is empty; we emit ``[NIL_UUID]``
            so the ``in`` filter matches NOTHING (never silently lists all).
          • ``False`` → ``trace_session_id NOT IN (overlay bookmarked ids)``.
            An empty id set makes ``not_in`` a no-op (``1 = 1``) → all sessions,
            which is correct (nothing is bookmarked ⇒ everything is non-bookmarked).

        The id set is scoped to the request's project(s) so one tenant's read can
        never select another tenant's bookmarked sessions.
        """
        if bookmarked is None:
            return None

        from tracer.models.trace_session import TraceSessionOverlay

        proj_list = [str(p) for p in (project_ids or []) if p]
        if proj_list:
            overlay_qs = TraceSessionOverlay.objects.filter(
                bookmarked=True,
                deleted=False,
                project_id__in=proj_list,
            )
            raw_ids = overlay_qs.values_list("trace_session_id", flat=True)
            ids = [str(t) for t in raw_ids]
        else:
            ids = []
        if ids and service is not None:
            canonical_ids = _resolve_session_ids_to_canonical(
                service, ids, deadline=deadline
            )
            ids = sorted({canonical_ids.get(sid, sid) for sid in ids})

        if bookmarked:
            # IN over an empty set must match nothing — use the NIL sentinel
            # (the filter builder turns `in []` into 0=1, but going through the
            # sentinel keeps a uniform non-empty value list either way).
            return {
                "column_id": "trace_session_id",
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "in",
                    "filter_value": ids or [NIL_UUID],
                },
            }
        # bookmarked is False → NON-bookmarked only. NOT IN over an empty set is
        # a no-op (all sessions), which is the correct semantics.
        return {
            "column_id": "trace_session_id",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "not_in",
                "filter_value": ids,
            },
        }

    def _select_session_page(
        self,
        request,
        project_id,
        project,
        service,
        validated_data,
        org_project_ids=None,
        bookmark_filter=None,
        read_deadline: ReadDeadline | None = None,
        export: bool = False,
    ):
        """Read one page of sessions, without what a row shows beside its numbers.

        When ``org_project_ids`` is provided the list spans all of them.

        ``bookmark_filter`` is the optional synthetic ``trace_session_id``
        IN/NOT-IN filter of ``_build_bookmark_filter``.

        Export responses must be complete. A numbered or lower-bound page is
        therefore rejected instead of being serialized as a silently truncated
        CSV file.
        """
        if _session_page_depth_exceeded(validated_data):
            return self._gm.custom_error_response(
                drf_status.HTTP_422_UNPROCESSABLE_ENTITY,
                PAGE_DEPTH_EXCEEDED_MESSAGE,
                code=PAGE_DEPTH_EXCEEDED_CODE,
            )
        if read_deadline is None:
            read_deadline = ReadDeadline.start(SESSION_LIST_WALL_DEADLINE_MS)

        org_scope = bool(org_project_ids)
        # Organization in scope — the canonical resolver used across this view
        # (request is a param here; the helper is pure getattr, no query). Needed
        # by the user_id → end_user_id resolution below.
        org = _get_request_organization(request)
        filters = list(validated_data.get("filters", []) or [])
        attested_filters = list(filters)
        sort_params = validated_data.get("sort_params", [])
        page_number = validated_data.get("page_number", 0)
        page_size = validated_data.get("page_size", 30)
        user_id_qp = validated_data.get("user_id") or getattr(
            request, "query_params", {}
        ).get("user_id")

        # Resolve each native user leaf independently: leaves are ANDed, while
        # values within one leaf form a set. Keep custom user_id properties intact.
        user_filters = []
        _remaining = []
        for _f in filters:
            if is_native_user_id_filter(_f):
                _, _cfg = FilterEngine._normalize_filter_params(_f)
                user_filters.append(_cfg)
            else:
                _remaining.append(_f)
        filters = _remaining

        # Query-param scope is another AND leaf, never part of an extra filter's set.
        if user_id_qp:
            user_filters.insert(0, {"filter_op": "in", "filter_value": str(user_id_qp)})

        # The existing tenant-scoped resolver yields curated IDs; the builder
        # binds each synthetic leaf to its id-remap-resolved end_user_id column.
        _NULL_USER_OPS = {"is_null", "is_not_null"}
        _NEGATED_USER_OPS = {"not_in", "not_equals"}
        _SUPPORTED_USER_OPS = _NULL_USER_OPS | _NEGATED_USER_OPS | {"in", "equals"}
        resolved_users = {}
        end_user_display = None
        for _cfg in user_filters:
            user_id_op = _cfg.get("filter_op") or "in"
            if user_id_op not in _SUPPORTED_USER_OPS:
                return self._gm.bad_request(
                    f"Unsupported operator '{user_id_op}' for user_id filter. "
                    f"Supported: {sorted(_SUPPORTED_USER_OPS)}"
                )
            resolved_config = {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": user_id_op,
            }
            if user_id_op not in _NULL_USER_OPS:
                _values = _cfg.get("filter_value")
                if not isinstance(_values, list):
                    _values = [_values]
                _values = [str(v) for v in _values if v not in (None, "")]
                if not _values:
                    continue
                _ids: list[str] = []
                for _uv in dict.fromkeys(_values):
                    if _uv not in resolved_users:
                        resolved_users[_uv] = _resolve_end_user_ids_for_user_id(
                            _uv,
                            org=org,
                            org_scope=org_scope,
                            project_id=project_id,
                            deadline=read_deadline,
                        )
                    _resolved, _display = resolved_users[_uv]
                    _ids.extend(_resolved)
                    # Only the query-param user labels the displayed rows.
                    if (
                        _display is not None
                        and end_user_display is None
                        and user_id_qp is not None
                        and _uv == str(user_id_qp)
                    ):
                        end_user_display = _display
                _out_op = "not_in" if user_id_op in _NEGATED_USER_OPS else "in"
                # Unknown positive sets match nothing; unknown negative sets
                # add no restriction, without discarding any other AND leaf.
                if not _ids:
                    if _out_op == "not_in":
                        continue
                    _ids = [NIL_UUID]
                resolved_config["filter_op"] = _out_op
                resolved_config["filter_value"] = list(dict.fromkeys(_ids))
            filters.append(
                {"column_id": "end_user_id", "filter_config": resolved_config}
            )

        if bookmark_filter is not None:
            filters.append(bookmark_filter)

        cursor_token = validated_data.get("cursor")
        cursor_requested = bool(cursor_token or validated_data.get("cursor_mode"))
        cursor_supported = not sort_params and not export
        if cursor_token and not cursor_supported:
            raise ListCursorError(
                "cursor_unsupported",
                "Cursor pagination is unavailable for this query shape.",
            )
        cursor_enabled = cursor_requested and cursor_supported
        cursor_scope = cursor_scope_for_request(
            request,
            project_ids=[
                str(value)
                for value in (org_project_ids or ([project_id] if project_id else []))
            ],
        )
        # Bind the token to resolved end-user/bookmark membership as well as
        # the public request. If either independently mutable lookup changes,
        # the continuation fails closed instead of changing membership mid-page.
        cursor_query = {
            **validated_data,
            "filters": list(filters),
            # Bound before both decode and encode, so a token of an earlier
            # order fails closed instead of being read as a place in this one.
            "session_order_contract": "session-start-us-v3",
        }
        cursor_state = None
        if cursor_token:
            cursor_state = decode_list_cursor(
                cursor_token,
                resource="observe_sessions",
                scope=cursor_scope,
                query=cursor_query,
                page_size=page_size,
            )
            filters.append(frozen_window_filter(cursor_state))
            page_number = 0

        needs_annotation_completeness = any(
            (item.get("column_id") or item.get("columnId")) == "has_annotation"
            for item in filters
            if isinstance(item, dict)
        )
        scoped_project_ids = [
            str(value) for value in (org_project_ids if org_scope else [project_id])
        ]
        annotation_label_ids = None
        if needs_annotation_completeness:
            if org_scope:
                labels_by_project = get_annotation_labels_by_project(
                    scoped_project_ids, organization=org
                )
                annotation_label_ids = {
                    one: [str(label.id) for label in labels_by_project.get(one, ())]
                    for one in scoped_project_ids
                }
            else:
                annotation_label_ids = [
                    str(label.id)
                    for label in get_annotation_labels_for_project(project_id)
                ]

        page = _session_page(
            scoped_project_ids,
            filters,
            annotation_labels=annotation_label_ids,
            page_number=page_number,
            page_size=page_size,
            sort_params=sort_params,
        )
        before_time, before_id = (
            (cursor_state.order[0], str(cursor_state.order[1]))
            if cursor_state is not None
            else (None, None)
        )
        found = read_candidate_slice_page(
            page=page,
            service=service,
            deadline=read_deadline,
            query_timeout_ms=SESSION_LIST_QUERY_TIMEOUT_MS,
            before_start_time=before_time,
            before_session_id=before_id,
        )
        page_candidates = found.rows
        seen_before = cursor_state.seen_rows if cursor_state is not None else 0
        total_count = seen_before + found.remaining_count
        has_more = seen_before + page_number * page_size + len(page_candidates) < (
            total_count
        )
        if not page_candidates and page_number:
            # A page past the end has no row to carry the total.
            counted = read_rows(
                service,
                page.count(),
                deadline=read_deadline,
                cap_ms=SESSION_LIST_QUERY_TIMEOUT_MS,
            )
            total_count = int(counted[0]["total"]) if counted else 0
            has_more = False

        collisions = sum(int(row["project_count"]) > 1 for row in page_candidates)
        if collisions:
            # Session IDs are the public/enrichment key.  Never merge data from
            # two projects if a malformed import reused that UUID.
            session_logger.warning(
                "organization_session_identity_collision",
                collision_count=collisions,
            )
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Session data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

        return SessionPageSelection(
            page=page,
            filters=filters,
            attested_filters=attested_filters,
            page_candidates=page_candidates,
            candidate_total_count=total_count,
            has_more=has_more,
            cursor_enabled=cursor_enabled,
            cursor_state=cursor_state,
            cursor_scope=cursor_scope,
            cursor_query=cursor_query,
            end_user_display=end_user_display,
        )

    def _list_sessions_page(
        self,
        request,
        project_id,
        project,
        service,
        validated_data,
        org_project_ids=None,
        bookmark_filter=None,
        read_deadline: ReadDeadline | None = None,
        export: bool = False,
    ):
        """One page of sessions with all that its rows show."""
        read_deadline = read_deadline or ReadDeadline.start(
            SESSION_LIST_WALL_DEADLINE_MS
        )
        selection = self._select_session_page(
            request,
            project_id,
            project,
            service,
            validated_data,
            org_project_ids,
            bookmark_filter,
            read_deadline,
            export,
        )
        if not isinstance(selection, SessionPageSelection):
            return selection
        page = selection.page
        attested_filters = selection.attested_filters
        page_candidates = selection.page_candidates
        total_count = selection.candidate_total_count
        cursor_enabled = selection.cursor_enabled
        end_user_display = selection.end_user_display
        org_scope = bool(org_project_ids)
        page_number = page.page_number

        candidate_ids = [str(row["session_id"]) for row in page_candidates]
        curated_project_ids = page.project_ids
        project_id_by_session = {
            str(row["session_id"]): str(row["project_id"]) for row in page_candidates
        }

        # Requested custom columns a root may not carry: read each from the
        # session's member spans. Attachment keys are never served.
        from simulate.utils.recording_visibility import names_attachment

        member_attribute_keys = list(
            dict.fromkeys(
                key
                for key in validated_data.get("attribute_keys") or ()
                if not names_attachment(key)
            )
        )

        # Once the page's sessions are known, every other read is independent
        # and limited to them. They run at once under the request's one wall.
        completed: dict[str, Any] = {}
        if candidate_ids:
            raw_ids = page.raw_ids(
                _span_reader(service, read_deadline, SESSION_LIST_ENRICHMENT_TIMEOUT_MS),
                candidate_ids,
            )
            statements = {
                "messages": page.messages(raw_ids),
                "attributes": page.root_attributes(raw_ids),
            }
            if member_attribute_keys:
                statements["members"] = page.member_attributes(
                    raw_ids, member_attribute_keys
                )
            pool = ThreadPoolExecutor(max_workers=len(statements))
            futures = {
                pool.submit(
                    read_rows,
                    service,
                    statement,
                    deadline=read_deadline,
                    cap_ms=SESSION_LIST_ENRICHMENT_TIMEOUT_MS,
                ): phase
                for phase, statement in statements.items()
            }
            try:
                # These two also read PostgreSQL or share the request's
                # connection, so they stay on the request thread.
                try:
                    completed["names"] = self._fetch_session_names(
                        candidate_ids,
                        curated_project_ids,
                        read_deadline,
                        project_id_by_session=project_id_by_session,
                    )
                except Exception as exc:
                    if not is_read_unavailable_error(exc):
                        raise
                    # A display name is optional: the page itself is exact.
                    # Keep the rows and the cursor, without the labels.
                    session_logger.warning(
                        "session_list_name_enrichment_unavailable",
                        project_id=str(project_id) if project_id else None,
                        page_number=page_number,
                        error_type=type(exc).__name__,
                    )
                    completed["names"] = {}
                try:
                    completed["end_users"] = self._fetch_end_user_info(
                        service, page, raw_ids, read_deadline
                    )
                except Exception as exc:
                    if not is_read_unavailable_error(exc):
                        raise
                    # User labels are likewise presentation only.
                    session_logger.warning(
                        "session_list_end_user_enrichment_unavailable",
                        project_id=str(project_id) if project_id else None,
                        page_number=page_number,
                        error_type=type(exc).__name__,
                    )
                    completed["end_users"] = {}
                for future, phase in futures.items():
                    completed[phase] = future.result(
                        timeout=read_deadline.remaining_ms() / 1000
                    )
                read_deadline.remaining_ms()
            except (FuturesTimeoutError, ReadDeadlineExceeded) as exc:
                logger.warning(
                    "session_list_deadline_exceeded",
                    project_id=str(project_id) if project_id else None,
                    page_number=page_number,
                    error_type=type(exc).__name__,
                )
                raise
            except Exception as exc:
                logger.warning(
                    "session_list_enrichment_failed",
                    project_id=str(project_id) if project_id else None,
                    page_number=page_number,
                    error_type=type(exc).__name__,
                    exc_info=True,
                )
                raise
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

        words = {str(row["session_id"]): row for row in completed.get("messages") or ()}
        if len(words) != len(candidate_ids):
            # A session of the page lost its spans between the two reads.
            session_logger.warning(
                "session_list_metrics_hydration_incomplete",
                expected_rows=len(candidate_ids),
                actual_rows=len(words),
            )
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Session data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        session_ids_page = candidate_ids
        formatted = [
            _session_entry(row, words[str(row["session_id"])]) for row in page_candidates
        ]
        name_map = completed.get("names") or {}
        end_user_map = completed.get("end_users") or {}
        attr_result_data = root_attribute_rows(completed.get("attributes") or ())
        for entry in formatted:
            session_id = str(entry.get("session_id", ""))
            entry["project_id"] = project_id_by_session[session_id]
            entry["session_name"] = name_map.get(session_id)
            entry["created_at"] = entry.get("start_time")
            end_user = end_user_map.get(session_id, {})
            entry["user_id"] = end_user.get("user_id")
            entry["user_id_type"] = end_user.get("user_id_type")
            entry["user_id_hash"] = end_user.get("user_id_hash")

        # Inject user info when a user_id filter is active. The EndUser
        # row was already resolved above when we built the synthetic
        # filter, so no extra DB hit is needed here. In org-scoped mode
        # multiple EndUser rows can match (one per project) — we pick
        # the first; the display fields are typically identical across
        # rows for the same logical user.
        if end_user_display and formatted:
            for entry in formatted:
                entry["user_id"] = end_user_display["user_id"]
                entry["user_id_type"] = end_user_display["user_id_type"]
                entry["user_id_hash"] = end_user_display["user_id_hash"]

        # Phase 3: retain complete typed values for the already selected page.
        # Display truncation belongs in the UI, not in query/result semantics.
        preview_keys: dict[str, set[str]] = {}
        if session_ids_page and attr_result_data:
            aggregated_attrs = _aggregate_session_attribute_rows(attr_result_data)
            for entry in formatted:
                sid = entry.get("session_id", "")
                session_attrs = aggregated_attrs.get(sid, {})
                added_keys = preview_keys.setdefault(sid, set())
                for key, values in session_attrs.items():
                    if key not in entry:
                        entry[key] = values
                        added_keys.add(key)

        # A requested key no root carries: the latest live member span's value.
        # The rows also feed the recording gate below, as root rows do.
        member_attribute_rows: list[dict[str, Any]] = []
        if completed.get("members"):
            member_values: dict[str, dict[str, Any]] = {}
            member_marks: set[str] = set()
            for row in completed["members"]:
                sid = str(row["session_id"])
                if row["marked"]:
                    member_marks.add(sid)
                found_values = {
                    key: json.loads(row[f"value_{number}"])
                    for number, key in enumerate(member_attribute_keys)
                    if row[f"value_{number}"]
                }
                # Skill file-read evidence is taken out here too.
                member_values[sid] = stored_file_attributes(found_values, ch_numbers=True)
            for entry in formatted:
                sid = str(entry.get("session_id", ""))
                values = member_values.get(sid) or {}
                if not values and sid not in member_marks:
                    continue
                added_keys = preview_keys.setdefault(sid, set())
                for key, value in values.items():
                    if key not in entry:
                        entry[key] = value
                        added_keys.add(key)
                member_attribute_rows.append(
                    {
                        "session_id": sid,
                        "span_attributes_raw": dict(values),
                        "has_resource_mark": sid in member_marks,
                    }
                )

        # The recording gate, after the hydration: a session any trace of
        # which is withheld is served in strict mode, its attributes and both
        # messages included. A page whose read reaches no verdict is
        # unavailable, as an incomplete hydration is.
        if formatted:
            page_pairs = [
                (project_id_by_session.get(sid, ""), sid) for sid in session_ids_page
            ]
            evidence_project_ids = (
                [str(value) for value in org_project_ids] if org_scope else None
            )
            try:
                withheld_sessions = _withheld_page_sessions(
                    request,
                    attribute_rows=[
                        *(attr_result_data or []),
                        *member_attribute_rows,
                    ],
                    candidates=page_pairs,
                    project_id=None if org_scope else str(project_id),
                    project_ids=evidence_project_ids,
                    filters=list(selection.filters),
                    window=page.window_ns,
                    read_deadline=read_deadline,
                )
            except (
                TraceEvidenceUnavailable,
                RecordingLookupUnavailable,
                FuturesTimeoutError,
                ReadDeadlineExceeded,
            ) as exc:
                session_logger.warning(
                    "session_list_trace_evidence_unavailable",
                    project_id=str(project_id) if project_id else None,
                    page_number=page_number,
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Session data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            for entry in formatted:
                entry_session = session_evidence_key(entry.get("session_id", ""))
                if entry_session in withheld_sessions:
                    strict_mode_payload(entry)

            from simulate.utils.recording_visibility import (
                preview_without_attachment_markers,
                without_attachment_references,
            )

            for entry in formatted:
                sid = entry.get("session_id", "")
                for key in (
                    "first_message",
                    "last_message",
                    *preview_keys.get(sid, ()),
                ):
                    if key not in entry:
                        continue
                    stripped = without_attachment_references(entry[key])
                    bounded = bound_observe_list_value(stripped)
                    if bounded is not stripped:
                        bounded = preview_without_attachment_markers(bounded)
                    entry[key] = bounded

        # Build config with annotation metric columns (mirrors the PG path)
        config = ensure_project_session_property_identities(
            (project.session_config if project else None)
            or get_default_project_session_config()
        )
        _pid = project_id or (project.id if project else None)
        annotation_labels = (
            list(
                get_session_annotation_labels_for_project(
                    _pid, label_model=AnnotationsLabels
                )
            )
            if _pid
            else []
        )
        if annotation_labels:
            score_configs = self._build_score_column_config(
                annotation_labels, project_id=_pid
            )
            for sc in score_configs:
                if not any(c["id"] == sc["id"] for c in config):
                    config.append(sc)

            # Attach score data to each session row
            if session_ids_page:
                scores_map = self._fetch_session_scores(
                    session_ids_page, annotation_labels
                )
                for entry in formatted:
                    sid = entry.get("session_id", "")
                    session_scores = scores_map.get(sid, {})
                    for label in annotation_labels:
                        lid = str(label.id)
                        entry[lid] = session_scores.get(lid)

        _, next_cursor, _ = selection.cursor(total_count)

        # The page is the exact ordered prefix and its total is exact: a read
        # that could not finish raised instead of getting here.
        metadata = {
            "total_rows": total_count,
            "total_rows_exact": total_count,
            "total_rows_is_lower_bound": False,
            "has_more": selection.has_more,
            "query_complete": True,
            "query_status": "complete",
            "query_error_code": None,
            **list_page_exactness(complete=True),
        }
        if cursor_enabled:
            metadata.update(
                next_cursor=next_cursor,
                next_cursor_fingerprint=list_cursor_boundary_fingerprint(next_cursor),
            )
        if export and (
            page_number != 0
            or metadata.get("total_rows_is_lower_bound")
            or total_count != len(formatted)
        ):
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "A complete session export is temporarily unavailable. Narrow the filters and retry.",
                code="service_unavailable",
            )
        if metadata.get(
            "total_rows_is_lower_bound"
        ) and exact_total_explicitly_required(
            request,
            validated_data,
            allow_exact_cursor_lower_bound=True,
        ):
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Session data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        if project_id:
            filter_evidence = applied_filter_attestation(
                project_id=project_id,
                observe_type="session",
                filters=attested_filters,
            )
            if filter_evidence["query_applied_filter_count"]:
                metadata.update(filter_evidence)

        return self._gm.success_response(
            {
                "metadata": metadata,
                "table": formatted,
                "config": config,
            }
        )

    @staticmethod
    def _fetch_session_scores(session_ids, annotation_labels):
        """Fetch Score data for paginated sessions, grouped by session + label."""
        if not session_ids or not annotation_labels:
            return {}

        scores = (
            Score.objects.filter(
                trace_session_id__in=session_ids,
                label__in=annotation_labels,
                deleted=False,
            )
            .select_related("label", "annotator")
            .order_by("trace_session_id", "label_id", "-created_at")
        )

        # Build: {session_id: {label_id: aggregated_value}}
        result: defaultdict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        for score in scores:
            sid = str(score.trace_session_id)
            lid = str(score.label_id)
            label_type = score.label.type

            # The answer as the Annotation scores page reads it; a stored value
            # that holds none is not counted there and not shown here.
            display = list_cell(score.value, label_type)
            if display is None:
                continue
            if label_type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
                display = "up" if display else "down"

            # A categorical row-level score is a per-choice count map, the
            # shape the traces and spans lists send; each annotator's own
            # entry keeps its selected list.
            is_categorical = label_type == AnnotationTypeChoices.CATEGORICAL.value
            selected = (
                [c for c in display if isinstance(c, str)]
                if isinstance(display, list)
                else []
            )

            # For multi-annotator, keep the latest (scores are ordered by -created_at)
            if lid not in result[sid]:
                annotator_name = ""
                if score.annotator:
                    annotator_name = score.annotator.name or score.annotator.email
                result[sid][lid] = {
                    "score": dict(Counter(selected)) if is_categorical else display,
                    "annotators": (
                        {
                            str(score.annotator_id): {
                                "user_id": str(score.annotator_id),
                                "user_name": annotator_name,
                                "score": display,
                            }
                        }
                        if score.annotator_id
                        else {}
                    ),
                }
            else:
                if is_categorical:
                    counts = result[sid][lid]["score"]
                    for choice in selected:
                        counts[choice] = counts.get(choice, 0) + 1
                # Add this annotator's score
                if score.annotator_id:
                    aid = str(score.annotator_id)
                    annotator_name = ""
                    if score.annotator:
                        annotator_name = score.annotator.name or score.annotator.email
                    result[sid][lid]["annotators"][aid] = {
                        "user_id": aid,
                        "user_name": annotator_name,
                        "score": display,
                    }

        return result

    @staticmethod
    def _build_score_column_config(annotation_labels, project_id=None):
        """Build column config entries for score labels."""
        # Batch-fetch distinct annotators for all labels from Score.
        #
        # Org-wide labels (``project=None``) can be scored across multiple
        # projects, so when ``project_id`` is supplied we scope the annotator
        # read to ``Score.tracer_project_id = project_id`` (matching
        # ``label_ids_for_project_sessions``) or ``label__project_id =
        # project_id`` (preserving historical project-FK rows whose
        # ``tracer_project_id`` is null). Do not use ``Score.project_id``,
        # which points to ``model_hub.DevelopAI``. When ``project_id`` is None,
        # the read stays label-only.
        label_ids = [label.id for label in annotation_labels]
        score_qs = Score.objects.filter(
            label_id__in=label_ids,
            trace_session_id__isnull=False,
            deleted=False,
        )
        if project_id is not None:
            score_qs = score_qs.filter(
                Q(tracer_project_id=project_id) | Q(label__project_id=project_id)
            )
        annotator_rows = score_qs.values(
            "label_id",
            "annotator_id",
            "annotator__name",
            "annotator__email",
        ).distinct()
        label_annotators_map: dict[str, dict[str, dict[str, Any]]] = {}
        for row in annotator_rows:
            lid = str(row["label_id"])
            uid = str(row["annotator_id"])
            if lid not in label_annotators_map:
                label_annotators_map[lid] = {}
            label_annotators_map[lid][uid] = {
                "user_id": uid,
                "user_name": row["annotator__name"]
                or row["annotator__email"]
                or "Unknown",
            }

        configs = []
        for label in annotation_labels:
            label_type = label.type
            if label_type == AnnotationTypeChoices.CATEGORICAL.value:
                output_type = "list"
            elif label_type == AnnotationTypeChoices.TEXT.value:
                output_type = "text"
            elif label_type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
                output_type = "boolean"
            else:
                output_type = "float"

            choices = []
            if label_type == AnnotationTypeChoices.CATEGORICAL.value:
                choices = [
                    opt["label"] for opt in (label.settings or {}).get("options", [])
                ]

            config = asdict(
                FieldConfig(
                    id=str(label.id),
                    name=label.name,
                    group_by="Annotation Metrics",
                    is_visible=True,
                    output_type=output_type,
                    reverse_output=False,
                    annotation_label_type=label_type,
                    choices=choices if choices else None,
                    settings=label.settings,
                    annotators=label_annotators_map.get(str(label.id)),
                )
            )
            config.update(
                {
                    "property_id": f"annotation:{label.id}",
                    "property_kind": "annotation",
                    "property_source": "sessions",
                }
            )
            configs.append(config)
        return configs

    @validated_request(
        query_serializer=TraceSessionExportTopicQuerySerializer,
        responses={
            200: openapi.Response(
                "Bounded CSV export; a terminal comment row discloses truncation.",
                schema=openapi.Schema(type=openapi.TYPE_STRING),
            ),
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
        produces=["text/csv"],
    )
    @action(detail=False, methods=["get"])
    def get_trace_session_export_data(self, request, *args, **kwargs):
        """
        Export traces filtered by project ID and project version ID with optimized queries.
        """
        try:
            validated_data = request.validated_query_data
            topic = validated_data.get("topic")
            response = self.list_sessions(request, bounded_export=True)

            if response.status_code != 200:
                return response
            if topic_not_applied(topic, response):
                return self._gm.bad_request(TOPIC_NOT_APPLIED_MESSAGE)

            project_id = str(validated_data["project_id"])
            project = _project_queryset_for_request(request).get(id=project_id)

            result = response.data.get("result", {})
            return bounded_page_csv_response(
                rows=result.get("table"),
                metadata=result.get("metadata"),
                filename=f"{project.name or 'project'}_sessions.csv",
            )

        except Exception as exc:
            logger.exception(
                "session_export_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.internal_server_error_response(
                "Sessions could not be exported"
            )

    @action(detail=True, methods=["get"])
    def eval_logs(self, request, *args, **kwargs):
        """Session-scoped eval log feed for TracesDrawer's "Evals" tab.

        Session-level eval results are walled off from span/trace surfaces
        by ``target_type='session'`` — this endpoint is the only place
        they appear.

        Query params:
            page (int, 0-indexed, default 0)
            page_size (int, default 25, max 100)

        Returns:
            Paginated response: {total, page, page_size, items}. Each item
            carries the same fields ``EvalTaskView.get_usage`` exposes, minus
            span/trace-only fields (NULL on session rows per the
            ``eval_logger_target_type_fks`` check constraint).
        """
        try:
            # get_object() applies the org-scoped queryset filter and
            # raises 404 if the caller can't access the session.
            trace_session_id = self.kwargs.get("pk")
            try:
                session = self.get_object()
                session_id = str(session.id)
                session_name = session.name or ""
                owner_project_id = session.project_id
            except Http404:
                session_fields = _resolve_ch_session_fields(request, trace_session_id)
                if not session_fields:
                    return self._gm.bad_request("Session not found.")
                session_id = str(trace_session_id)
                owner_project_id = session_fields["project_id"]
                session_name = (
                    session_fields.get("display_name")
                    or session_fields.get("external_session_id")
                    or ""
                )

            qp = PaginationQuerySerializer(data=request.query_params)
            qp.is_valid(raise_exception=True)
            page = qp.validated_data["page"]
            page_size = qp.validated_data["page_size"]

            service = TrajectDbQueryService()
            read_deadline = ReadDeadline.start(SESSION_LIST_WALL_DEADLINE_MS)
            # An eval of a merged session can name any of its ids.
            session_group_ids = list(
                _expand_session_group(service, session_id, deadline=read_deadline)
            )
            own_config_ids = _project_eval_config_ids(owner_project_id)
            total = _count_session_evals(
                service,
                session_group_ids,
                own_config_ids,
                read_deadline.remaining_ms(SESSION_LIST_QUERY_TIMEOUT_MS),
            )

            items = []
            if total > 0:
                logs = read_rows(
                    service,
                    session_eval_rows(
                        session_group_ids,
                        own_config_ids,
                        limit=page_size,
                        offset=page * page_size,
                    ),
                    deadline=read_deadline,
                    cap_ms=SESSION_LIST_QUERY_TIMEOUT_MS,
                )

                config_ids = {
                    r["custom_eval_config_id"]
                    for r in logs
                    if r.get("custom_eval_config_id")
                }
                config_map = {}
                if config_ids:
                    configs = CustomEvalConfig.objects.filter(
                        id__in=config_ids,
                        deleted=False,
                    ).select_related("eval_template")
                    config_map = {str(c.id): c for c in configs}

                for log in logs:
                    error = bool(log.get("error"))
                    lifecycle = (log.get("status") or "").lower()
                    skipped_reason = log.get("skipped_reason") or None
                    output_bool = log.get("output_bool")
                    output_float = log.get("output_float")
                    output_str = log.get("output_str")
                    if error or lifecycle == EvalEntryStatus.ERRORED:
                        result_label = "Error"
                        score_val = None
                        status = "error"
                    elif lifecycle in (
                        EvalEntryStatus.PENDING,
                        EvalEntryStatus.RUNNING,
                        EvalEntryStatus.SKIPPED,
                    ):
                        result_label = ""
                        score_val = None
                        status = lifecycle
                    elif output_bool == 1:
                        result_label = "Passed"
                        score_val = 1.0
                        status = "success"
                    elif output_bool == 0 and output_bool is not None:
                        result_label = "Failed"
                        score_val = 0.0
                        status = "success"
                    elif output_float is not None:
                        score_val = float(output_float)
                        result_label = "Passed" if score_val >= 0.5 else "Failed"
                        status = "success"
                    elif output_str:
                        result_label = str(output_str)[:50]
                        score_val = None
                        status = "success"
                    else:
                        # A choice that has no score is stored in this list alone.
                        result_label = ", ".join(
                            _output_labels(log.get("output_str_list"))
                        )
                        score_val = None
                        status = "success"

                    config = config_map.get(log.get("custom_eval_config_id"))
                    reason = (
                        log.get("eval_explanation")
                        or log.get("error_message")
                        or skipped_reason
                        or ""
                    )
                    eval_status = (
                        lifecycle
                        if lifecycle
                        in (
                            EvalEntryStatus.PENDING,
                            EvalEntryStatus.RUNNING,
                            EvalEntryStatus.SKIPPED,
                            EvalEntryStatus.ERRORED,
                        )
                        else None
                    )
                    created = log.get("created_at")

                    items.append(
                        {
                            "id": log["id"],
                            "input": session_name[:200],
                            "result": result_label,
                            "score": score_val,
                            "reason": reason,
                            "status": status,
                            "eval_status": eval_status,
                            "skipped_reason": skipped_reason,
                            "source": "eval_task",
                            "created_at": (
                                format_datetime_to_iso(created)
                                if hasattr(created, "strftime")
                                else str(created or "")
                            ),
                            "session_id": session_id,
                            "eval_id": str(config.id) if config else None,
                            "eval_name": config.name if config else None,
                            "model": config.model if config else None,
                            "asked": _asked_question(config),
                            "detail": {
                                "eval_name": config.name if config else None,
                                "model": config.model if config else None,
                                "output_type": (
                                    config.eval_template.output_type_normalized
                                    if config and config.eval_template
                                    else None
                                ),
                                "target_type": log.get("target_type"),
                                "session_id": session_id,
                                "session_name": session_name,
                                "output_bool": output_bool,
                                "output_float": output_float,
                                "output_str": output_str,
                                "results_explanation": log.get("results_explanation"),
                                "error_message": log.get("error_message"),
                            },
                        }
                    )

            return self._gm.success_response(
                {
                    "total": total,
                    "page": page,
                    "page_size": page_size,
                    "items": items,
                }
            )
        except ValidationError:
            return self._gm.bad_request("Session evaluation log request is invalid")
        except Exception as exc:
            if is_read_unavailable_error(exc):
                logger.warning(
                    "session_eval_logs_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Evaluation logs are temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            logger.exception(
                "session_eval_logs_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                drf_status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Evaluation logs could not be loaded",
                code="server_error",
            )


TraceSessionView.get_session_graph_data._read_query_post = True
