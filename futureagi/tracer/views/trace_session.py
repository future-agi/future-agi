import json
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from functools import wraps
from typing import Any, cast

try:
    import orjson

    _json_loads = orjson.loads
except ImportError:
    _json_loads = json.loads

import structlog
from django.conf import settings
from django.db import (
    DatabaseError,
    IntegrityError,
    OperationalError,
    connection,
    models,
    transaction,
)
from django.db.models import (
    Count,
    DurationField,
    Exists,
    ExpressionWrapper,
    F,
    FloatField,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    Sum,
)
from django.db.models.functions import (
    Coalesce,
    Round,
)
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
    BoundedFilterPage,
    bounded_filter_floor_order,
    bounded_numbered_page_depth_exceeded,
    numbered_page_depth_exceeded,
    read_bounded_filter_page,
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
from tracer.services.clickhouse.bounded_graph_reads import BoundedGraphReadError
from tracer.services.clickhouse.filter_value_reads import (
    gate_end_user_filter_values,
    gate_session_filter_options,
    read_session_message_filter_values,
)
from tracer.services.clickhouse.graph_action_deadline import (
    GraphActionUnavailable,
    finish_graph_action_response,
    graph_action_postgres_budget,
    graph_action_remaining_ms,
    start_graph_action_deadline,
)
from tracer.services.clickhouse.graph_dispatch import (
    AnnotationLabelNotAvailableError,
    degraded_graph_response,
    enforce_exact_graph_data_contract,
    graph_payload_is_publishable,
)
from tracer.services.clickhouse.graph_metric_statistic import (
    with_metric_statistic,
)
from tracer.services.clickhouse.list_cursor import (
    ListCursor,
    ListCursorError,
    cursor_page_metadata,
    cursor_scope_for_request,
    decode_list_cursor,
    encode_list_cursor,
    exact_total_explicitly_required,
    frozen_window_filter,
    list_cursor_boundary_fingerprint,
    pin_filter_seed_witness_slack,
    read_filter_seed_witness_slack,
)
from tracer.services.clickhouse.list_page_contract import list_page_exactness
from tracer.services.clickhouse.query_builders.base import NIL_UUID, BaseQueryBuilder
from tracer.services.clickhouse.query_builders.eval_status import (
    non_terminal_eval_marker,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
)
from tracer.services.clickhouse.query_builders.trace_list import (
    choice_labels,
    per_choice_from_str_lists,
)
from tracer.services.clickhouse.query_builders.trace_usage import (
    capture_coverage_from_counts,
)
from tracer.services.clickhouse.query_service import QueryResult
from tracer.services.clickhouse.read_budget import (
    ReadDeadline,
    ReadDeadlineExceeded,
    is_clickhouse_api_read_unavailable_error,
    is_clickhouse_query_error,
    is_read_budget_error,
)
from tracer.services.clickhouse.session_graph import (
    SESSION_SYSTEM_METRICS,
    fetch_session_graph_ch,
    session_graph_metric_id,
)
from tracer.services.clickhouse.skill_replay_errors import (
    SKILL_LIST_TOO_LARGE_MESSAGE,
    is_skill_replay_overflow,
)
from tracer.services.clickhouse.v2.query_builders.session_detail import (
    build_session_detail_aggregate_query,
    build_session_detail_traces_query,
    hydrate_session_detail_rows,
)
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SESSION_ATTRIBUTE_PAGE_LIMIT,
    SessionListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.session_trace_evidence import (
    MAX_PAGE_SESSIONS,
    hydration_window,
    session_evidence_key,
    session_trace_evidence_query,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.clickhouse.v2.span_selectors import bound_observe_list_value
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryContentUnavailable,
    TrajectoryHydrationUnavailable,
)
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
from tracer.utils.filters import FilterEngine, apply_created_at_filters
from tracer.utils.helper import (
    FieldConfig,
    ensure_project_session_property_identities,
    format_datetime_fields_to_iso,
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
# A cursor page stops acquiring rows here and publishes the rows found so far
# plus a resumable checkpoint. Numbered pages cannot resume, so they keep the
# query timeout above; hydration and the value picker stay under the request wall.
SESSION_LIST_PAGE_WALL_MS = settings.SESSION_LIST_PAGE_WALL_MS
SESSION_LIST_FILTER_MAX_CANDIDATES = settings.SESSION_LIST_FILTER_MAX_CANDIDATES
SESSION_LIST_FILTER_MAX_SEED_ATTEMPTS = settings.SESSION_LIST_FILTER_MAX_SEED_ATTEMPTS
SESSION_LIST_FILTER_MAX_QUERIES = settings.SESSION_LIST_FILTER_MAX_QUERIES
SESSION_LIST_READ_SETTINGS = {
    "max_threads": settings.SESSION_LIST_READ_MAX_THREADS,
    "max_block_size": settings.OBSERVABILITY_LIST_MAX_BLOCK_SIZE,
    "read_overflow_mode": "throw",
    "max_bytes_to_read": settings.OBSERVABILITY_LIST_MAX_BYTES,
    "max_memory_usage": settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES,
    "timeout_overflow_mode": "throw",
}
SESSION_LIST_RESULT_BYTES = settings.SESSION_LIST_MAX_RESULT_BYTES
SESSION_GRAPH_RETRYABLE_ERROR_CODES = {
    "deadline_exceeded",
    "read_budget_exceeded",
    "sample_limit",
}


def _session_read_settings(*, max_result_rows: int) -> dict[str, int | str]:
    """Return hard server-side bounds for one session-list CH read."""

    if max_result_rows <= 0:
        raise ValueError("max_result_rows must be positive")
    return {
        **SESSION_LIST_READ_SETTINGS,
        "max_result_rows": int(max_result_rows),
        "max_result_bytes": SESSION_LIST_RESULT_BYTES,
        "result_overflow_mode": "throw",
    }


def _session_page_depth_exceeded(validated_data):
    """The existing public-list admission contract, shared without new limits."""
    filters = list(validated_data.get("filters", []) or [])
    page_number = validated_data.get("page_number", 0)
    page_size = validated_data.get("page_size", 30)
    filtered = (
        any(
            isinstance(item, dict)
            and (item.get("column_id") or item.get("columnId"))
            not in {"created_at", "start_time"}
            for item in filters
        )
        or bool(validated_data.get("user_id"))
        or validated_data.get("bookmarked") is not None
    )
    return numbered_page_depth_exceeded(
        page_number=page_number, page_size=page_size
    ) or (
        filtered
        and bounded_numbered_page_depth_exceeded(
            page_number=page_number,
            page_size=page_size,
            max_candidates=SESSION_LIST_FILTER_MAX_CANDIDATES,
            classify_batch_size=SessionListQueryBuilderV2.recommended_filter_classify_batch_size(),
            seed_batch_size=SessionListQueryBuilderV2.recommended_filter_seed_batch_size(),
            max_seed_attempts=SESSION_LIST_FILTER_MAX_SEED_ATTEMPTS,
            max_query_count=SESSION_LIST_FILTER_MAX_QUERIES,
        )
    )


def _read_session_filter_page(
    builder: SessionListQueryBuilderV2,
    analytics: V2AnalyticsQueryService,
    deadline: ReadDeadline,
    *,
    cursor_state: ListCursor | None = None,
    cursor_enabled: bool = False,
    page_wall: bool = True,
) -> BoundedFilterPage:
    return read_bounded_filter_page(
        builder=builder,
        analytics=analytics,
        filters=builder.filters,
        key_field="session_id",
        page_number=builder.page_number,
        page_size=builder.page_size,
        # Only a cursor page can stop early and still resume exactly, so only
        # a cursor page runs its acquisition at the page wall. An export is
        # cursor-capable but it is not a page: it keeps filling its bounded
        # page under the request budget rather than stopping at the wall a
        # reader would resume from.
        deadline_ms=deadline.remaining_ms(
            SESSION_LIST_PAGE_WALL_MS
            if (cursor_enabled and page_wall)
            else SESSION_LIST_QUERY_TIMEOUT_MS
        ),
        max_candidates=SESSION_LIST_FILTER_MAX_CANDIDATES,
        max_seed_attempts=SESSION_LIST_FILTER_MAX_SEED_ATTEMPTS,
        max_query_count=SESSION_LIST_FILTER_MAX_QUERIES,
        classify_batch_size=builder.recommended_filter_classify_batch_size(),
        read_settings=_session_read_settings(
            max_result_rows=SESSION_LIST_FILTER_MAX_CANDIDATES
        ),
        cursor_start_time=cursor_state.order[0] if cursor_state is not None else None,
        cursor_order_token=cursor_state.order[1] if cursor_state is not None else None,
        include_incomplete_rows=cursor_enabled,
        continuation_slice_start=cursor_state.scan_slice_start
        if cursor_state is not None
        else None,
        continuation_slice_end=cursor_state.scan_slice_end
        if cursor_state is not None
        else None,
        continuation_before_start_time=cursor_state.scan_before_start_time
        if cursor_state is not None
        else None,
        continuation_before_id=cursor_state.scan_before_id
        if cursor_state is not None
        else None,
        bounded_continuation=cursor_enabled,
        # A resumed cursor otherwise restarts the widening schedule at the
        # shared five-minute default and re-climbs it on every request, which
        # is what makes the depth of a filtered walk move between runs.
        carry_continuation_slice_width=cursor_enabled,
        retry_wide_read_budget=builder.should_retry_filter_wide_read_budget(),
    )


@dataclass(frozen=True)
class SessionPageSelection:
    """One existing list acquisition; hydration remains in its public caller."""

    builder: SessionListQueryBuilderV2
    filters: list[dict]
    attested_filters: list[dict]
    page_candidates: list[dict]
    candidate_total_count: int | None
    bounded_page: BoundedFilterPage | None
    candidate_cursor: bool
    candidate_cursor_has_more: bool
    # A candidate page read from a narrowed scan cannot see sessions whose
    # every root lies below its floor, so its count is a proven prefix - the
    # same contract the bounded filter route publishes - not a window total.
    candidate_total_is_lower_bound: bool
    cursor_enabled: bool
    cursor_state: ListCursor | None
    cursor_scope: dict
    cursor_query: dict
    end_user_display: dict | None

    def cursor(self, total_count: int | None) -> tuple[int, str | None, bool]:
        seen = (self.cursor_state.seen_rows if self.cursor_state else 0) + len(
            self.page_candidates
        )
        if self.candidate_cursor and self.candidate_cursor_has_more:
            last = self.page_candidates[-1]
            boundary = {
                "order": (last["session_start"], str(last["session_id"])),
                "total_rows": total_count,
            }
        elif (
            self.cursor_enabled
            and self.bounded_page is not None
            and (
                self.bounded_page.has_more
                or (
                    not self.bounded_page.complete
                    and self.bounded_page.continuation_slice_end is not None
                )
            )
        ):
            page = self.bounded_page
            boundary = {
                "order": _session_list_cursor_order_for_partial_page(
                    rows=self.page_candidates,
                    bounded_page=page,
                    cursor_state=self.cursor_state,
                ),
                "scan_slice_start": page.continuation_slice_start
                if not page.has_more
                else None,
                "scan_slice_end": page.continuation_slice_end
                if not page.has_more
                else None,
                "scan_before_start_time": page.continuation_before_start_time
                if not page.has_more
                else None,
                "scan_before_id": page.continuation_before_id
                if not page.has_more
                else None,
            }
        else:
            return seen, None, False
        start, end = self.builder.parse_time_range(self.filters)
        token = encode_list_cursor(
            resource="observe_sessions",
            scope=self.cursor_scope,
            query=self.cursor_query,
            page_size=self.builder.page_size,
            window_start=start,
            window_end=end,
            seen_rows=seen,
            witness_slack_hours=read_filter_seed_witness_slack(self.builder),
            **boundary,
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
    """Own one wall across session scope, overlay, ClickHouse, and formatting."""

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


def _refuse_inexact_session_message_filter(*, project_id, filters):
    """Refuse a first/last-message text filter the session graph cannot
    answer exactly, before any chart is read or scheduled.

    The exact session statement refuses the same filter when it is built
    (``exact_graph_reads._session_having_clause``, with the same two checks
    as here): the first and last messages are aggregated from each root's
    stored input, which holds only a preview on a compacted side. System
    charts are computed by a background worker, which cannot pass that
    refusal back to this request. Checking here gives every chart type the
    same typed refusal, which the global handler answers with a 503 and no
    Retry-After (under the kill switch, the retryable kill-switch refusal),
    instead of a chart that waits on a refresh that cannot succeed.
    """
    from tracer.services.clickhouse.exact_graph_reads import (
        _session_message_content_filtered,
    )

    if not _session_message_content_filtered(filters):
        return
    from tracer.services.clickhouse.v2 import trajectory_sql

    if trajectory_sql.require_logical_reads_for(project_id):
        raise TrajectoryHydrationUnavailable("logical_session_message_unsupported")


def _session_list_cursor_order_for_partial_page(*, rows, bounded_page, cursor_state):
    """Return a stable public order tuple, including checkpoint-only pages.

    The next hop reads this tuple as an exclusive upper bound: everything at or
    above it is already published. A page that FILLED its prefix and left
    matches over says so with its last row and drops its scan checkpoint, so
    the walk re-descends from that rank. A page that stopped at its wall says
    so with the floor the selector proves - not with its last row, whose rank
    can sit far below the scan position on a route that ranks a session by its
    oldest root, and not with the scan checkpoint, which is in seed order.
    """

    # Guarded for a missing page as the other two are, though this route's only
    # call site passes one: the trap is the order of the tests, not the caller.
    if bounded_page is not None and bounded_page.has_more and rows:
        last = rows[-1]
        return (
            last.get("start_time"),
            str(last.get("session_id") or ""),
        )
    floor = (
        bounded_page.continuation_published_order_floor
        if bounded_page is not None
        else None
    )
    if floor is not None:
        return bounded_filter_floor_order(floor, lowest_components=1)
    if rows:
        last = rows[-1]
        return (
            last.get("start_time"),
            str(last.get("session_id") or ""),
        )
    if cursor_state is not None:
        return tuple(cursor_state.order)
    if bounded_page is None:
        raise RuntimeError("session continuation has no stable order boundary")
    # A checkpoint the reader could not name in result order, on a first page:
    # fall back to the scan position, which is what this route published before
    # the floor existed. It is in seed order, so it is an approximation, and it
    # is reached only when a page has no rows, no incoming cursor and a keyset
    # whose token is not the one the list publishes.
    if bounded_page.continuation_before_start_time is not None:
        return (
            bounded_page.continuation_before_start_time,
            str(bounded_page.continuation_before_id or ""),
        )
    if bounded_page.continuation_slice_end is not None:
        return bounded_page.continuation_slice_end, "\U0010ffff" * 8
    raise RuntimeError("session continuation has no stable order boundary")


def _merge_session_attribute_sources(attr_row: dict) -> dict:
    """Union direct-write typed Maps with structured overflow attributes.

    Scalar attributes are written to the three typed Maps while JSON objects
    and arrays remain in ``attributes_extra``.  Every physical source can be
    populated on the same span, so merge them unconditionally.  Structured
    JSON wins on duplicate keys, matching the other direct-write read paths.
    Skill file-read evidence is taken out of the merged attributes, as every
    other attribute reader takes it out.
    """

    raw = attr_row.get("span_attributes_raw", "{}")
    try:
        attrs = _json_loads(raw) if isinstance(raw, str) and raw else (raw or {})
    except (json.JSONDecodeError, ValueError, TypeError):
        attrs = {}
    if not isinstance(attrs, dict):
        attrs = {}
    for map_name in ("attrs_string", "attrs_number", "attrs_bool"):
        typed_map = attr_row.get(map_name) or {}
        if not isinstance(typed_map, dict):
            continue
        for key, value in typed_map.items():
            if map_name == "attrs_bool":
                value = bool(value)
            attrs.setdefault(key, value)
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

    As ``evidence_execute`` runs it: its own settings are sent as given,
    merged with none of the list's read settings, and the server stops it at
    ``timeout_ms`` (what is left of the list's wall), never later than one
    enrichment read of the page.
    """
    # Looked up when the statement runs, so a stand-in for it is seen here.
    from tracer.services import simulation_recordings

    return simulation_recordings.evidence_execute(
        sql,
        params,
        statement_settings,
        min(int(timeout_ms), int(SESSION_LIST_ENRICHMENT_TIMEOUT_MS)),
    )


# What the words of a session give the count of its evals: ClickHouse stops it there.
_EVAL_COUNT_CAP_MS = 1_000


def _count_session_evals(
    analytics: Any,
    session_id: str,
    timeout_ms: int,
    **limits: int,
) -> int:
    """How many eval results of the whole session its Evals tab lists. One
    ClickHouse statement and no Postgres read: it may run in a worker."""
    from tracer.services.clickhouse.eval_logger_table import (
        eval_logger_live_state_columns,
        eval_logger_source,
        eval_logger_version_column,
    )

    table, live = eval_logger_source("latest_eval", include_cdc_tombstone_guard=True)
    live_projection = ", ".join(
        f"eval_scan.{column}" for column in eval_logger_live_state_columns(table)
    )
    query = f"""
        SELECT count() AS cnt
        FROM (
            SELECT
                eval_scan.id,
                {live_projection}
            FROM {table} AS eval_scan
            WHERE eval_scan.trace_session_id = %(sid)s
              AND eval_scan.target_type = 'session'
            ORDER BY eval_scan.{eval_logger_version_column(table)} DESC
            LIMIT 1 BY eval_scan.id
        ) AS latest_eval
        WHERE {live}
    """
    rows = analytics.execute_ch_query(
        query,
        {"sid": session_id},
        timeout_ms=timeout_ms,
        settings=_session_read_settings(max_result_rows=1),
        **limits,
    ).data
    return rows[0]["cnt"] if rows else 0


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


def _resolve_session_ids_to_canonical(
    analytics,
    session_ids,
    *,
    deadline: ReadDeadline | None = None,
    settings: dict | None = None,
):
    """Map ``{input trace_session_id -> survivor (canonical old) id}``.

    Resolve each caller id to its consolidation group's survivor via the SAME
    survivor map the span side uses (``survivor_map_subquery``), so the input side
    can't disagree: a new id, a non-survivor old, and the survivor all map to the
    survivor; an unmapped id (1:1 / net-new) maps to itself. Pre-flip a no-op
    (gate B). See id_remap_sql.
    """
    from tracer.services.clickhouse.v2.id_remap_sql import (
        bounded_survivor_map_subquery,
    )

    ids = {str(s) for s in (session_ids or []) if s}
    if not ids:
        return {}
    # The caller always owns a finite page/detail id set. Do not materialize the
    # global window-function survivor map and filter it afterward: on large
    # production remap tables that intermediate alone can exceed the 256 MiB
    # read ceiling. Discover and expand only groups touched by these ids.
    bounded_map = bounded_survivor_map_subquery(
        "trace_session_id_remap", candidate_param="ids"
    )
    q = (
        "SELECT toString(any_id) AS any_id, toString(survivor_id) AS survivor_id "
        f"FROM ({bounded_map}) "
        "WHERE any_id IN %(ids)s"
    )
    timeout_ms = (
        deadline.remaining_ms(SESSION_LIST_ENRICHMENT_TIMEOUT_MS)
        if deadline is not None
        else 5000
    )
    res = analytics.execute_ch_query(
        q,
        {"ids": tuple(ids)},
        timeout_ms=timeout_ms,
        **({"settings": settings} if settings is not None else {}),
    )
    id_to_survivor = {}
    for row in res.data or []:
        if isinstance(row, dict):
            id_to_survivor[str(row.get("any_id"))] = str(row.get("survivor_id"))
        else:
            id_to_survivor[str(row[0])] = str(row[1])
    return {i: id_to_survivor.get(i, i) for i in ids}


def _expand_session_group(
    analytics,
    requested_session_id: str,
    *,
    deadline: ReadDeadline | None = None,
) -> tuple[str, ...]:
    """Expand either an old or a new ID to its group; an unmapped ID stands alone."""
    from tracer.services.clickhouse.v2.id_remap_sql import (
        bounded_survivor_map_subquery,
    )

    group = bounded_survivor_map_subquery(
        "trace_session_id_remap", candidate_param="ids"
    )
    res = analytics.execute_ch_query(
        f"SELECT toString(any_id) AS id FROM ({group})",
        {"ids": (requested_session_id,)},
        timeout_ms=(deadline.remaining_ms(3_000) if deadline else 3_000),
    )
    rows = res.data or []
    ids = {str(row["id"] if isinstance(row, dict) else row[0]) for row in rows}
    ids.discard(NIL_UUID)
    return tuple(ids) or (requested_session_id,)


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
    """Resolve a CH-only session (fi-collector ingests to CH, not PG).

    Returns the curated CH ``trace_sessions_dict`` fields (``project_id``,
    ``display_name``, ``external_session_id``, …) when the session exists
    AND the caller's workspace can access its project. Returns ``None`` when
    the session is unknown or out of scope — callers map that to "not found"
    so the CH fallback enforces the same tenant gate as the PG queryset.
    """
    from tracer.models.trace_session import TraceSessionOverlay
    from tracer.services.clickhouse.v2.trace_session_dict_reader import (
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
    # gate below admits are. Scope the read to them on the ``trace_sessions``
    # sort-key prefix: a session outside them was denied by that gate anyway.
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
    """Resolve a string ``user_id`` to the set of CH ``end_user`` UUIDs.

    The CH ``spans`` table keys users by the UUID ``end_user_id``, not the
    string ``user_id``, so a string filter must be reverse-resolved. Prefers
    the curated CH ``end_users`` dimension (state-robust across the P3b id
    cutover). ClickHouse is authoritative; an empty CH result stays empty and a
    CH failure propagates instead of consulting the stale PostgreSQL mirror.

    Returns ``(ids, display_row)`` where ``display_row`` is the first matched
    PG row's display fields (``user_id``/``user_id_type``/``user_id_hash``) or
    ``None`` — used to label the single-user (cross-project) detail page.
    """
    from tracer.services.clickhouse.v2.end_user_dict_reader import (
        resolve_end_user_ids_by_user_id,
    )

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
        settings=(
            _session_read_settings(max_result_rows=10_000)
            if deadline is not None
            else None
        ),
    )

    display_row = None
    if ids:
        # This finite metadata read labels the single-user detail view only; it
        # never decides ClickHouse membership. Missing/stale PG metadata simply
        # leaves the CH-derived row labels to page enrichment below.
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
    # A ClickHouse read, so before the projects are locked.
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
            # CH25: queue ClickHouse tombstones for the sessions' spans on commit.
            from tracer.services.clickhouse.v2 import span_writer

            span_writer.retire_trace_spans_on_commit(project_id, trace_ids)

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
            # Span references may exist only in ClickHouse. A PostgreSQL span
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

            # The durable PG session marker denies grants even if CH cleanup fails.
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
        the CH-only write path (no PG ``TraceSession`` row). One invariant,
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
        """Shared response builder for PATCH — same shape from PG and CH paths.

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
        """Overlay-only write path for a CH-only (collector) session."""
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
        """Queue the span tombstones of an already deleted CH-only session.

        The list, count and export show a session while it has live spans. If
        the task queued by its delete was lost, the session stays there, and
        deleting it again is what a person does next. Only a deletion marker
        in the caller's projects counts; ``False`` means there is none. With
        no live span left, the task only has the eval results swept again.
        """
        from tracer.models.trace_session import TraceSessionOverlay
        from tracer.services.clickhouse.v2 import span_writer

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
        span_writer.retire_session_spans_on_commit(project_id, [trace_session_id])
        return True

    def _destroy_ch_only_session(self, request):
        """Soft-delete a CH-only (collector) session under the same tenant gate."""
        from datetime import UTC, datetime

        from tracer.models.trace_session import TraceSessionOverlay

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

        # A ClickHouse read, so before the project is locked.
        merged_session_ids, unchecked = merged_ids(
            [canonical_session_id], read_session_aliases([canonical_session_id])
        )

        # Commit the local marker and analysis cleanup together before publishing
        # the ClickHouse marker. Keep any existing overlay in its original project.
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
            # session only leaves them once its spans are tombstoned, as the
            # public thread delete does. Queued on commit; the task widens the
            # survivor id to its remap group, and has the eval results and the
            # scores of the session and of its traces and spans removed after
            # them (trace_delete.retire_results_of_sessions). PG Trace rows
            # stamped with this session id (if any) are not soft-deleted.
            from tracer.services.clickhouse.v2 import span_writer

            span_writer.retire_session_spans_on_commit(
                project_id, [canonical_session_id]
            )

        # Mark as deleted in the CH trace_sessions RMT: INSERT a row with
        # is_deleted=1 and a newer version so FINAL picks it up.
        from tracer.services.clickhouse.v2.curated_writer import (
            _TRACE_SESSION_COLUMNS,
            _get_client,
            _reset_client,
        )

        try:
            client = _get_client()
            now = datetime.now(UTC)
            row = [
                str(project_id),
                str(canonical_session_id),
                session_fields.get("external_session_id", ""),
                session_fields.get("first_seen", now),
                now,  # version — newer than the live row
                1,  # is_deleted
            ]
            client.insert(
                "trace_sessions", [row], column_names=list(_TRACE_SESSION_COLUMNS)
            )
        except Exception as e:
            _reset_client()
            logger.warning(
                "ch_only_session_delete_marker_failed",
                trace_session_id=str(canonical_session_id),
                error=str(e)[:200],
            )
        from tracer.services.attachments.retention import run_deletion_hook
        from tracer.services.attachments.session_deletion import sweep_deleted_sessions

        # The committed PG marker denies existing grants, regardless of CH availability.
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

            analytics = V2AnalyticsQueryService()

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

            return self._retrieve_clickhouse(
                request,
                trace_session_id,
                project_id,
                analytics,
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
        except TrajectoryHydrationUnavailable as e:
            logger.warning(
                "trace_session_trajectory_hydration_unavailable",
                session_id=str(self.kwargs.get("pk")),
                error_code=e.code,
            )
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Session details are temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as e:
            logger.exception(
                "trace_session_retrieve_failed",
                session_id=str(self.kwargs.get("pk")),
                error=str(e),
            )
            return self._gm.bad_request("Error retrieving trace session.")

    def _retrieve_clickhouse(
        self,
        request,
        trace_session_id,
        project_id,
        analytics,
        query_data,
        session_name=None,
    ):
        """Retrieve session detail from ClickHouse. ``session_name`` is the
        session's own ID, as the customer's app sent it and the list of
        sessions shows it."""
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

        # The first words say how many evals the session's tab lists, so that
        # nobody asks for them to show their number. Counted beside the other
        # reads; the words never fail for it, nor wait long, and ClickHouse does
        # not go on with a count that nobody waits for any more.
        counting = None
        if page_number == 0 and navigation == "none":
            cap_ms = read_deadline.remaining_ms(_EVAL_COUNT_CAP_MS)
            pool = ThreadPoolExecutor(max_workers=1)
            counting = pool.submit(
                _count_session_evals,
                analytics,
                str(trace_session_id),
                cap_ms,
                server_execution_cap_ms=cap_ms,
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

        session_group_ids = _expand_session_group(
            analytics, str(trace_session_id), deadline=read_deadline
        )

        # Whole-session metrics use latest physical members, not raw versions.
        agg_query, agg_params = build_session_detail_aggregate_query(
            project_id, session_group_ids
        )
        agg_result = analytics.execute_ch_query(
            agg_query,
            agg_params,
            timeout_ms=read_deadline.remaining_ms(5_000),
        )

        agg = agg_result.data[0] if agg_result.data else {}
        capture = capture_coverage_from_counts(
            source_summary_present=bool(agg.get("source_summary_present")),
            request_count=int(agg.get("observed_request_count", 0)),
        )
        capture_fields = {"capture_coverage": capture} if capture is not None else {}
        session_start = agg.get("session_start")
        session_end = agg.get("session_end")
        duration = 0
        if session_start and session_end:
            try:
                duration = (session_end - session_start).total_seconds()
            except (TypeError, AttributeError):
                duration = 0

        end_user_id = agg.get("end_user_id") or ""
        null_uuid = "00000000-0000-0000-0000-000000000000"
        user_id_label = None
        if end_user_id and end_user_id != null_uuid:
            try:
                from tracer.services.clickhouse.v2.end_user_dict_reader import (
                    resolve_end_user_fields,
                )

                user_map = resolve_end_user_fields(
                    [end_user_id],
                    project_ids=[project_id],
                    timeout_ms=read_deadline.remaining_ms(1_500),
                    settings=_session_read_settings(max_result_rows=1),
                )
                user_id_label = (user_map.get(end_user_id) or {}).get("user_id")
            except Exception:
                logger.debug(
                    "session_retrieve_user_id_resolve_failed",
                    end_user_id=end_user_id,
                )

        session_metadata = {
            "session_id": str(trace_session_id),
            "session_name": session_name or None,
            "duration": duration,
            "total_cost": agg.get("total_cost", 0),
            "total_traces": agg.get("total_traces", 0),
            "start_time": format_datetime_to_iso(session_start),
            "end_time": format_datetime_to_iso(session_end),
            "total_tokens": agg.get("total_tokens", 0),
            "user_id": user_id_label,
        }

        from tracer.services.clickhouse.v2.trajectory_hydration import (
            read_state_snapshot,
        )

        # Get paginated trace data from CH. One read state for the traces SQL
        # and its hydration below: a second read could differ (a READY from
        # the fallback probe or a true flag is not latched), and a NOT_READY
        # at hydration time would serve the previews of rows read with
        # pointers. A probe failure raises TrajectoryHydrationUnavailable
        # (503 in retrieve()).
        with read_state_snapshot() as read_state:
            trace_query, trace_params = build_session_detail_traces_query(
                project_id,
                session_group_ids,
                limit=page_size + 1,
                offset=page_start,
                total_traces=agg.get("total_traces"),
            )
        trace_result = analytics.execute_ch_query(
            trace_query,
            trace_params,
            timeout_ms=read_deadline.remaining_ms(SESSION_LIST_QUERY_TIMEOUT_MS),
        )

        has_next = len(trace_result.data) > page_size
        traces_data = trace_result.data[:page_size]

        if traces_data:
            # The state the traces query above was built under. An items
            # failure raises TrajectoryHydrationUnavailable (503 in retrieve()).
            if read_state.projects_pointers:
                hydrate_session_detail_rows(
                    traces_data,
                    lambda traj_sql, traj_params: list(
                        analytics.execute_ch_query(
                            traj_sql,
                            traj_params,
                            timeout_ms=read_deadline.remaining_ms(
                                SESSION_LIST_QUERY_TIMEOUT_MS
                            ),
                        ).data
                        or []
                    ),
                    project_id_fallback=project_id,
                    state=read_state,
                    surface="session_detail",
                )
                for row in traces_data:
                    # Projected only so hydration can tell replica lag from a
                    # lost item; not part of the response.
                    row.pop("created_at", None)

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
        # globally unique. Resolve the project's config IDs in Postgres first,
        # then require both that candidate set and the page's trace IDs during
        # CH discovery. A bare trace-id read could otherwise discover another
        # project's eval when both projects use the same trace ID.
        trace_ids = [r["trace_id"] for r in traces_data]
        eval_configs: list = []
        if trace_ids:
            candidate_config_ids = [
                str(config_id)
                for config_id in CustomEvalConfig.objects.filter(
                    NOT_A_RESCORE_COPY,
                    project_id=project_id,
                    deleted=False,
                ).values_list("id", flat=True)
            ]
            # A CH read failure must surface (via retrieve()'s outer error
            # handler), not fail open to "this session has no eval scores".
            pre_config_ids = analytics.get_eval_config_ids_for_traces_ch(
                trace_ids,
                candidate_config_ids,
                timeout_ms=read_deadline.remaining_ms(3_000),
            )
            if pre_config_ids:
                eval_configs = list(
                    CustomEvalConfig.objects.filter(
                        NOT_A_RESCORE_COPY,
                        project_id=project_id,
                        id__in=pre_config_ids,
                        deleted=False,
                    ).select_related("eval_template")
                )

        eval_map = {}
        if eval_configs and trace_ids:
            config_ids = [str(c.id) for c in eval_configs]
            # Pass/Fail, reason and numeric evaluators also write
            # output_str_list: only choice templates read it as choices.
            output_types = {
                str(c.id): (
                    derive_output_type(c.eval_template) if c.eval_template else None
                )
                for c in eval_configs
            }
            eval_rows = analytics.get_trace_eval_scores_ch(
                trace_ids,
                config_ids,
                timeout_ms=read_deadline.remaining_ms(5_000),
            )
            for row in eval_rows:
                key = (row["trace_id"], row["config_id"])
                # Choices first, as the trace list does: a CHOICES row can
                # carry a coerced 0 bool/float that is not its result.
                per_choice = per_choice_from_str_lists(
                    row.get("str_lists") or [], output_types.get(row["config_id"])
                )
                if per_choice:
                    eval_map[key] = {
                        "score": choice_labels(per_choice),
                        "type": "choices",
                    }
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
                    marker = non_terminal_eval_marker(row)
                    if marker is not None:
                        eval_map[key] = {"type": "status", **marker}

        # The session's traces are served as a list is: with no attachment
        # reference in their content.
        from simulate.utils.recording_visibility import without_attachment_references
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            CONTENT_UNAVAILABLE_KEY,
            content_unavailable_sides,
        )

        response = []
        for trace_row in traces_data:
            trace_id_str = trace_row["trace_id"]
            result = {
                "trace_id": trace_id_str,
                "input": without_attachment_references(trace_row.get("input")),
                "output": without_attachment_references(trace_row.get("output")),
                **(
                    {CONTENT_UNAVAILABLE_KEY: unavailable}
                    if (unavailable := content_unavailable_sides(trace_row))
                    else {}
                ),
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

            # Map frontend column names to ClickHouse expressions
            COLUMN_MAP = {
                "session_id": "trace_session_id",
                "user_id": "user_id",
                "first_message": "first_message",
                "last_message": "last_message",
            }

            ch_column = COLUMN_MAP.get(column)
            if not ch_column:
                return self._gm.bad_request("Unsupported session filter column.")

            # Every picker branch reads the direct-write CH25 cluster.  Do not
            # route session dimensions through the legacy analytics client.
            analytics = V2AnalyticsQueryService()

            if ch_column == "trace_session_id":
                from tracer.services.clickhouse.v2.id_remap_sql import (
                    remap_left_join,
                    resolved_id_expr,
                )

                # Resolve new→old through trace_session_id_remap and group by
                # the survivor id so a cross-cutover straddler (which has BOTH
                # an old and a deterministic row in trace_sessions) is listed
                # ONCE — matching the span-backed value paths below. Reading
                # trace_sessions directly would surface both rows as duplicates.
                search_clause = (
                    "AND (external_session_id ILIKE %(search)s "
                    "OR toString(trace_session_id) ILIKE %(search)s)"
                    if search
                    else ""
                )
                ts_join = remap_left_join(
                    "ts.trace_session_id", "trace_session_id_remap", "ts_remap"
                )
                resolved_ts = resolved_id_expr("ts.trace_session_id", "ts_remap")
                query = f"""
                SELECT
                    toString(val_id) AS val,
                    any(label) AS label
                FROM (
                    SELECT
                        {resolved_ts} AS val_id,
                        ts.external_session_id AS label
                    FROM (
                        SELECT trace_session_id, external_session_id
                        FROM trace_sessions FINAL
                        WHERE project_id = %(project_id)s
                          AND is_deleted = 0
                          {search_clause}
                    ) AS ts
                    {ts_join}
                )
                WHERE val_id != toUUID('{NIL_UUID}')
                GROUP BY val_id
                ORDER BY label, val
                LIMIT %(limit)s OFFSET %(offset)s
                """
                result = analytics.execute_ch_query(
                    query,
                    {
                        "project_id": project_id,
                        "limit": page_size + 1,
                        "offset": page * page_size,
                        **({"search": f"%{search}%"} if search else {}),
                    },
                    timeout_ms=read_deadline.remaining_ms(
                        SESSION_LIST_QUERY_TIMEOUT_MS
                    ),
                    settings={
                        **_session_read_settings(max_result_rows=page_size + 1),
                    },
                )
                has_more = len(result.data) > page_size
                page_rows = result.data[:page_size]
                session_ids = [str(row["val"]) for row in page_rows]
                from tracer.services.clickhouse.v2.trace_session_dict_reader import (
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
                values, complete = gate_session_filter_options(
                    values,
                    project_ids=[project_id],
                    organization=request_organization(request),
                    deadline=read_deadline,
                )
                if not complete:
                    session_logger.warning(
                        "session_filter_values_recording_gate_unavailable",
                        column=column,
                    )
                    return self._gm.custom_error_response(
                        drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Session filter values are temporarily unavailable. "
                        "Please retry.",
                        code="service_unavailable",
                    )
                return self._gm.success_response({"values": values, "next": has_more})

            if ch_column in ("first_message", "last_message"):
                session_org = request_organization(request)
                try:
                    value_read = read_session_message_filter_values(
                        analytics,
                        project_id=project_id,
                        message_position=(
                            "first" if ch_column == "first_message" else "last"
                        ),
                        search=search,
                        page=page,
                        page_size=page_size,
                        deadline=read_deadline,
                        **(
                            {"organization": session_org}
                            if session_org is not None
                            else {}
                        ),
                    )
                except Exception as exc:
                    if not is_clickhouse_api_read_unavailable_error(exc):
                        raise
                    session_logger.warning(
                        "session_message_filter_values_unavailable",
                        column=column,
                        error_type=type(exc).__name__,
                    )
                    return self._gm.custom_error_response(
                        drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Session filter values are temporarily unavailable. Please retry.",
                        code="service_unavailable",
                    )
                value_metadata = value_read.metadata()
                if not value_read.query_complete and (
                    value_read.query_error_code != "sample_limit"
                    or not value_read.values
                ):
                    session_logger.warning(
                        "session_message_filter_values_incomplete",
                        column=column,
                        error_code=value_read.query_error_code,
                    )
                    return self._gm.custom_error_response(
                        drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Session filter values are temporarily unavailable. Please retry.",
                        code="service_unavailable",
                    )
                return self._gm.success_response(
                    {
                        "values": list(value_read.values),
                        "next": value_read.has_more,
                        **value_metadata,
                    }
                )

            # User labels come from the curated CH end_users dimension.

            if ch_column == "user_id":
                search_clause = "AND user_id ILIKE %(search)s" if search else ""
                query = f"""
                SELECT DISTINCT user_id AS val
                FROM end_users FINAL
                WHERE project_id = %(project_id)s
                  AND is_deleted = 0
                  AND user_id != ''
                  {search_clause}
                ORDER BY val
                LIMIT %(limit)s OFFSET %(offset)s
                """
            params = {
                "project_id": project_id,
                "limit": page_size + 1,
                "offset": page * page_size,
            }
            if search:
                params["search"] = f"%{search}%"

            result = analytics.execute_ch_query(
                query,
                params,
                timeout_ms=read_deadline.remaining_ms(SESSION_LIST_QUERY_TIMEOUT_MS),
                settings={
                    **_session_read_settings(max_result_rows=page_size + 1),
                },
            )
            has_more = len(result.data) > page_size
            page_rows = result.data[:page_size]
            user_values = [
                str(row.get("val", "") if isinstance(row, dict) else row[0])
                for row in page_rows
                if (row.get("val") if isinstance(row, dict) else row[0])
            ]
            if ch_column == "user_id":
                gated_values, complete = gate_end_user_filter_values(
                    analytics,
                    user_values,
                    project_ids=[project_id],
                    source_column="user_id",
                    organization=request_organization(request),
                    deadline=read_deadline,
                )
                if not complete:
                    session_logger.warning(
                        "session_user_filter_values_recording_gate_unavailable",
                        column=column,
                    )
                    return self._gm.custom_error_response(
                        drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Session filter values are temporarily unavailable. "
                        "Please retry.",
                        code="service_unavailable",
                    )
                user_values = list(gated_values)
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
            if is_clickhouse_api_read_unavailable_error(exc):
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
            if metric_type == "SYSTEM_METRIC":
                metric_id = session_graph_metric_id(metric_id)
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
            # PostgreSQL remains authoritative only for this small config ownership
            # record. Session, trace, span, eval-result, and annotation telemetry
            # below are read exclusively from direct-write CH25.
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
            _refuse_inexact_session_message_filter(
                project_id=project_id, filters=filters
            )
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
            try:
                graph = fetch_session_graph_ch(
                    analytics=V2AnalyticsQueryService(),
                    project_id=project_id,
                    filters=filters,
                    interval=body["interval"],
                    req_data_config=req_data_config,
                    refresh=refresh,
                    wall_deadline_ms=graph_action_remaining_ms(deadline),
                    organization_id=graph_organization_id,
                    workspace_id=graph_workspace_id,
                )
            except Exception as exc:
                if isinstance(exc, BoundedGraphReadError):
                    if exc.error_code == "unsupported_filter_shape":
                        raise UnsupportedFilterShapeError(
                            "session graph filter configuration is invalid"
                        ) from None
                    if exc.error_code == "workspace_required":
                        return finish(
                            self._gm.custom_error_response(
                                drf_status.HTTP_400_BAD_REQUEST,
                                "Select a workspace to view this session graph.",
                                code="workspace_required",
                            )
                        )
                    if not (
                        exc.error_code in SESSION_GRAPH_RETRYABLE_ERROR_CODES
                        or exc.retryable
                    ):
                        raise
                elif not is_clickhouse_api_read_unavailable_error(exc):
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
            # with no ClickHouse diagnostics exposed to the frontend.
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
        except (TrajectoryHydrationUnavailable, TrajectoryContentUnavailable):
            # The global handler answers these with 503 (and Retry-After for a
            # retryable hydration refusal); never fold them into a 500.
            raise
        except Exception as exc:
            bounded_retryable = isinstance(exc, BoundedGraphReadError) and (
                exc.error_code in SESSION_GRAPH_RETRYABLE_ERROR_CODES or exc.retryable
            )
            if bounded_retryable or is_clickhouse_api_read_unavailable_error(exc):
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
                # finite CH/enrichment budget for that path instead of raising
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

            org = (
                getattr(self.request, "organization", None)
                or self.request.user.organization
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
                # exact empty result. Do not construct a CH builder with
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

            # The physical ClickHouse timestamp is non-null. A valid datetime
            # contradiction (including ``is_null``) is therefore an exact
            # empty result and must not spend the session endpoint's read
            # budget on bookmark resolution, candidate selection, or counts.
            if BaseQueryBuilder.analyze_bounded_datetime_filters(
                filters,
                strict=True,
            ).empty:
                return attach_topic_meta(
                    self._empty_session_list_response(project, export=export),
                    topic_meta,
                )

            # Sessions are direct-write CH25 telemetry. Bind the endpoint and
            # its bookmark-remap read to the matching service explicitly; the
            # legacy CDC builder/service is not a fallback or routing option.
            analytics = V2AnalyticsQueryService()
            bookmarked = validated_data.get("bookmarked")

            # CH-derived-dimensions cutover (DESIGN §5.2): the ``bookmarked``
            # filter no longer forces the whole read onto PG. ``bookmarked`` is a
            # THREE-state flag (None = no filter, True = bookmarked only, False =
            # NON-bookmarked only). For True/False we resolve the bookmarked
            # ``trace_session_id``s from the small PG ``TraceSessionOverlay``
            # (the UI-sourced overlay) and pass them to the CH path as a synthetic
            # ``trace_session_id IN (…)`` / ``NOT IN (…)`` filter — the same
            # synthetic-id trick the user_id scoping already uses. The whole list
            # then runs through the existing CH builder for all three states; the
            # PG aggregate branch below is the CH-failure fallback only.
            bookmark_filter = self._build_bookmark_filter(
                bookmarked,
                org_project_ids if org_scope else [project_id],
                analytics=analytics,
                deadline=read_deadline,
            )
            try:
                session_page = self._list_sessions_clickhouse(
                    request,
                    project_id,
                    project,
                    analytics,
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
                    "ClickHouse session-list failed",
                    error_type=type(e).__name__,
                )
                if not (is_read_budget_error(e) or is_clickhouse_query_error(e)):
                    raise
                # ClickHouse is the sole span/session fact source. Falling back
                # to the incomplete PG mirror both changes results and repeats
                # the incident's broad query under load. Fail closed with a
                # sanitized retryable response instead.
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Session data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )

            filters = validated_data.get("filters", [])
            sort_params = validated_data.get("sort_params", [])

            trace_sessions_qs = (
                TraceSession.objects.filter(project_id__in=org_project_ids)
                if org_scope
                else TraceSession.objects.filter(project_id=project_id)
            )
            if bookmarked is not None:
                trace_sessions_qs = trace_sessions_qs.filter(bookmarked=bookmarked)
            trace_sessions_qs, remaining_filters = apply_created_at_filters(
                trace_sessions_qs, filters
            )

            if not trace_sessions_qs.exists():
                return self._empty_session_list_response(project, export=export)

            session_ids = trace_sessions_qs.values("id")

            user_id = validated_data.get("user_id") or None

            end_user_filter = {}
            if user_id:
                # In org-scoped mode the same user_id may have multiple
                # EndUser rows (one per project) — match all of them.
                if org_scope:
                    end_user_qs = EndUser.objects.filter(
                        user_id=user_id,
                        organization=org,
                        deleted=False,
                    )
                    if not end_user_qs.exists():
                        raise Exception("User not found")
                    end_user_filter["end_user__in"] = list(end_user_qs)
                else:
                    try:
                        end_user = EndUser.objects.get(
                            user_id=user_id,
                            organization=org,
                            deleted=False,
                            project=project,
                        )
                        end_user_filter["end_user"] = end_user
                    except EndUser.DoesNotExist:
                        raise Exception("User not found")  # noqa: B904

            # In org-scoped mode with a user filter, narrow session_ids to
            # only those linked to this user's spans BEFORE the heavy
            # aggregation. Without this, the GROUP BY scans every session
            # in every org project and exceeds PG's 30s statement_timeout.
            # In single-project mode session_ids is already bounded by
            # project_id, so the planner handles it without help.
            if org_scope and end_user_filter:
                user_session_ids = list(
                    ObservationSpan.objects.filter(
                        trace__session_id__in=session_ids,
                        **end_user_filter,
                    )
                    .values_list("trace__session_id", flat=True)
                    .distinct()
                )
                if not user_session_ids:
                    return self._gm.success_response(
                        {
                            "metadata": {"total_rows": 0},
                            "table": [],
                            "config": ensure_project_session_property_identities(
                                get_default_project_session_config()
                            ),
                        }
                    )
                session_ids = TraceSession.objects.filter(
                    id__in=user_session_ids
                ).values("id")

            fm_lm_columns = {"first_message", "last_message"}
            needs_first_last = any(
                f.get("column_id") in fm_lm_columns for f in remaining_filters
            ) or any(s.get("column_id") in fm_lm_columns for s in sort_params)

            pre_agg_fields = {"user_id": "end_user__user_id"}
            pre_agg_q = FilterEngine.get_filter_conditions_for_system_metrics(
                [f for f in remaining_filters if f.get("column_id") in pre_agg_fields],
                field_map=pre_agg_fields,
            )
            remaining_filters = [
                f for f in remaining_filters if f.get("column_id") not in pre_agg_fields
            ]

            base_query = (
                ObservationSpan.objects.filter(
                    pre_agg_q, trace__session_id__in=session_ids, **end_user_filter
                )
                .values("trace__session_id")
                .annotate(
                    start_time=Min("start_time"),
                    end_time=Max("end_time"),
                    total_cost=Coalesce(
                        Round(Sum("cost", output_field=FloatField()), 6),
                        0.0,
                    ),
                    total_tokens=Coalesce(
                        Sum(
                            F("total_tokens"),
                            output_field=models.IntegerField(),
                        ),
                        0,
                    ),
                    traces_count=Count("trace_id", distinct=True),
                    session_created_at=Min("trace__session__created_at"),
                )
                .annotate(
                    duration_val=ExpressionWrapper(
                        F("end_time") - F("start_time"),
                        output_field=DurationField(),
                    ),
                )
            )

            if needs_first_last:
                base_query = base_query.annotate(
                    first_message=Subquery(
                        ObservationSpan.objects.filter(
                            trace__session_id=OuterRef("trace__session_id"),
                            **end_user_filter,
                        )
                        .order_by("start_time")
                        .values("input")[:1]
                    ),
                    last_message=Subquery(
                        ObservationSpan.objects.filter(
                            trace__session_id=OuterRef("trace__session_id"),
                            **end_user_filter,
                        )
                        .order_by("-start_time")
                        .values("input")[:1]
                    ),
                )

            session_field_map = {
                "total_cost": "total_cost",
                "total_tokens": "total_tokens",
                "total_traces_count": "traces_count",
                "start_time": "start_time",
                "end_time": "end_time",
                "created_at": "session_created_at",
                "session_id": "trace__session_id",
                "duration": "duration_val",
                "first_message": "first_message",
                "last_message": "last_message",
            }

            # Separate score filters from system metric filters
            score_label_ids = (
                {
                    str(label.id)
                    for label in get_session_annotation_labels_for_project(
                        project_id, label_model=AnnotationsLabels
                    )
                }
                if remaining_filters
                else set()
            )
            system_filters = []
            score_filters = []
            for f in remaining_filters:
                col_id = f.get("column_id", "")
                if col_id in score_label_ids:
                    score_filters.append(f)
                else:
                    system_filters.append(f)

            if system_filters:
                q_filters = FilterEngine.get_filter_conditions_for_system_metrics(
                    system_filters, field_map=session_field_map
                )
                base_query = base_query.filter(q_filters)

            # Apply score-based filters using Score model
            if score_filters:
                for sf in score_filters:
                    col_id = sf.get("column_id")
                    fc = sf.get("filter_config", {})
                    filter_op = fc.get("filter_op", "equals")
                    filter_val = fc.get("filter_value")

                    base_score_q = Score.objects.filter(
                        trace_session_id=OuterRef("trace__session_id"),
                        label_id=col_id,
                        deleted=False,
                    )

                    if filter_op == "is_not_null":
                        base_query = base_query.filter(Exists(base_score_q))
                    elif filter_op == "is_null":
                        base_query = base_query.exclude(Exists(base_score_q))
                    else:
                        # Value-based filter — support multi-select via __in
                        # Frontend sends comma-joined string for arrays; split it
                        if isinstance(filter_val, str) and "," in filter_val:
                            filter_val = [
                                v.strip() for v in filter_val.split(",") if v.strip()
                            ]

                        if filter_op == "equals":
                            if isinstance(filter_val, list):
                                score_q = base_score_q.filter(value__in=filter_val)
                            else:
                                score_q = base_score_q.filter(value=filter_val)
                            base_query = base_query.filter(Exists(score_q))
                        elif filter_op == "not_equals":
                            if isinstance(filter_val, list):
                                score_q = base_score_q.filter(value__in=filter_val)
                            else:
                                score_q = base_score_q.filter(value=filter_val)
                            base_query = base_query.exclude(Exists(score_q))
                        elif filter_op == "contains":
                            score_q = base_score_q.filter(value__icontains=filter_val)
                            base_query = base_query.filter(Exists(score_q))
                        else:
                            # Unknown op — fall back to existence check
                            base_query = base_query.filter(Exists(base_score_q))

            page_number = validated_data["page_number"]
            page_size = validated_data["page_size"]
            start = page_number * page_size
            end_idx = start + page_size

            order_fields = (
                FilterEngine.get_sort_conditions_system_metrics(
                    sort_params, field_map=session_field_map
                )
                if sort_params
                else []
            )
            base_query = (
                base_query.order_by(*order_fields)
                if order_fields
                else base_query.order_by("-start_time")
            )

            if not remaining_filters:
                count_query = (
                    ObservationSpan.objects.filter(
                        pre_agg_q,
                        trace__session_id__in=session_ids,
                        **end_user_filter,
                    )
                    .values("trace__session_id")
                    .distinct()
                )
                total_rows = count_query.count()
            else:
                total_rows = base_query.count()
            paginated_spans = list(base_query if export else base_query[start:end_idx])

            paginated_session_ids = [
                str(span["trace__session_id"]) for span in paginated_spans
            ]
            # PG-FALLBACK branch (reached only when the primary CH path raised):
            # its curated reads stay FULLY ON PG so it degrades gracefully on a
            # CH outage. The CH dict/overlay cutover (DESIGN §4.3 / §5.2) lives
            # ONLY on the primary ``_list_sessions_clickhouse`` path; the CH dict
            # readers re-raise on error, so routing this fallback through them
            # would make a CH outage fail the whole request instead of degrading.
            # PG sources (tracer_enduser FK, TraceSession.name) still exist until
            # the contract step (P4), so this read remains valid in the interim.
            end_user_map = self._fetch_end_user_info_pg(
                paginated_session_ids, end_user_filter
            )

            # session name = PG TraceSession.name (the legacy back-fill, PG-only).
            session_name_map = {
                str(sid): name
                for sid, name in TraceSession.objects.filter(
                    id__in=paginated_session_ids
                ).values_list("id", "name")
            }

            result = [
                self._build_row(span, needs_first_last, end_user_map, session_name_map)
                for span in paginated_spans
            ]

            if not needs_first_last:
                if paginated_session_ids:
                    first_last_map = self._fetch_first_last_messages(
                        paginated_session_ids, end_user_filter
                    )
                    for item in result:
                        messages = first_last_map.get(item["session_id"], {})
                        item["first_message"] = messages.get("first_message")
                        item["last_message"] = messages.get("last_message")

            # Fetch scores for paginated sessions
            annotation_labels = list(
                get_session_annotation_labels_for_project(
                    project_id, label_model=AnnotationsLabels
                )
            )
            if annotation_labels and paginated_session_ids:
                try:
                    scores_map = self._fetch_session_scores(
                        paginated_session_ids, annotation_labels
                    )
                    for item in result:
                        sid = item["session_id"]
                        session_scores = scores_map.get(sid, {})
                        for label in annotation_labels:
                            lid = str(label.id)
                            item[lid] = session_scores.get(lid)
                except Exception:
                    session_logger.exception("Failed to fetch session scores")

            format_datetime_fields_to_iso(
                result, ["start_time", "end_time", "created_at"]
            )

            default_session_config = get_default_project_session_config()
            config = ensure_project_session_property_identities(
                (project.session_config if project else None) or default_session_config
            )

            # Append score columns to config
            if annotation_labels:
                score_configs = self._build_score_column_config(
                    annotation_labels, project_id=project_id
                )
                for sc in score_configs:
                    if not any(c["id"] == sc["id"] for c in config):
                        config.append(sc)

            response = {
                "metadata": {"total_rows": total_rows},
                "table": result,
                "config": config,
            }

            return self._gm.success_response(response)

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
        except (TrajectoryHydrationUnavailable, TrajectoryContentUnavailable):
            # The global handler answers these with 503 (and Retry-After for a
            # retryable hydration refusal); never fold them into a 500.
            raise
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
            if is_clickhouse_api_read_unavailable_error(exc):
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
    def _build_row(span, needs_first_last, end_user_map, session_name_map=None):
        session_id = str(span["trace__session_id"])
        start_time = span["start_time"]
        end_time = span["end_time"]
        duration = span.get("duration_val")
        end_user = end_user_map.get(session_id, {})
        return {
            "total_cost": span["total_cost"] or 0,
            "total_tokens": span["total_tokens"],
            "duration": (duration.total_seconds() if duration else 0),
            "total_traces_count": span["traces_count"],
            "start_time": start_time,
            "end_time": end_time,
            "first_message": (span.get("first_message") if needs_first_last else None),
            "last_message": (span.get("last_message") if needs_first_last else None),
            "session_id": session_id,
            "session_name": (session_name_map or {}).get(session_id),
            "created_at": span["session_created_at"],
            "user_id": end_user.get("user_id"),
            "user_id_type": end_user.get("user_id_type"),
            "user_id_hash": end_user.get("user_id_hash"),
        }

    @staticmethod
    def _fetch_first_last_messages(session_ids, end_user_filter):
        """Fetch first and last messages for a small set of session IDs.

        Uses DISTINCT ON instead of correlated subqueries for performance.
        """
        if not session_ids:
            return {}

        base_qs = ObservationSpan.objects.filter(
            trace__session_id__in=session_ids, **end_user_filter
        )

        first_spans = (
            base_qs.order_by("trace__session_id", "start_time")
            .distinct("trace__session_id")
            .values("trace__session_id", "input")
        )

        last_spans = (
            base_qs.order_by("trace__session_id", "-start_time")
            .distinct("trace__session_id")
            .values("trace__session_id", "input")
        )

        result = {}
        for row in first_spans:
            sid = str(row["trace__session_id"])
            result[sid] = {"first_message": row["input"], "last_message": None}

        for row in last_spans:
            sid = str(row["trace__session_id"])
            if sid in result:
                result[sid]["last_message"] = row["input"]
            else:
                result[sid] = {"first_message": None, "last_message": row["input"]}

        return result

    @staticmethod
    def _fetch_end_user_info_pg(session_ids, end_user_filter):
        """PG-only end-user read for the CH-failure FALLBACK branch.

        This is the ORIGINAL pre-cutover read, kept intact so the PG-fallback
        path stays fully on PG and degrades gracefully when ClickHouse is down
        (the CH dict reader in ``_fetch_end_user_info`` re-raises on error, which
        would defeat the fallback). It traverses the PG ``ObservationSpan.end_user``
        FK into ``tracer_enduser`` via ``DISTINCT ON (trace__session_id)`` ordered
        by ``-start_time`` — i.e. the LATEST span that has an end user, per
        session. (The primary path's ``_fetch_end_user_info`` reproduces this same
        latest-span semantic with ``argMaxIf(end_user_id, start_time, …)``.) These
        PG sources remain valid until the contract step (P4) drops the FK/table.
        """
        if not session_ids:
            return {}

        rows = (
            ObservationSpan.objects.filter(
                trace__session_id__in=session_ids,
                end_user__isnull=False,
                **end_user_filter,
            )
            .order_by("trace__session_id", "-start_time")
            .distinct("trace__session_id")
            .values(
                "trace__session_id",
                "end_user__user_id",
                "end_user__user_id_type",
                "end_user__user_id_hash",
            )
        )

        return {
            str(row["trace__session_id"]): {
                "user_id": row["end_user__user_id"],
                "user_id_type": row["end_user__user_id_type"],
                "user_id_hash": row["end_user__user_id_hash"],
            }
            for row in rows
        }

    @staticmethod
    def _fetch_end_user_info(
        session_ids,
        analytics,
        project_ids=None,
        deadline: ReadDeadline | None = None,
    ):
        """Fetch curated end-user fields for a session page from CH — PRIMARY
        ``_list_sessions_clickhouse`` path ONLY (the PG-fallback branch uses
        ``_fetch_end_user_info_pg`` so it degrades gracefully on a CH outage).

        CH-derived-dimensions cutover (DESIGN §4.3 / §5.2). The old read
        traversed the PG ``ObservationSpan.end_user`` FK into ``tracer_enduser``
        (``end_user__user_id``/``__user_id_type``/``__user_id_hash``). That FK
        and table retire at P4, so the read now restructures:

          1. Resolve the per-session ``end_user_id`` from the CH ``spans`` table
             — ``argMaxIf(end_user_id, start_time, <has-user>)`` over the
             session's spans that carry an end user (``end_user_id``
             non-null/non-NIL). The ordering key is ``start_time``, which MATCHES
             the old PG read exactly: ``_fetch_end_user_info_pg`` does
             ``end_user__isnull=False`` then ``DISTINCT ON(trace__session_id)
             ORDER BY trace__session_id, -start_time`` — i.e. the LATEST span
             with a user, the same max-``start_time`` pick.
             NOTE — the only residual delta is the tie-break among spans sharing
             the EXACT same max ``start_time`` but DIFFERENT end users: PG
             ``DISTINCT ON`` (single ``-start_time`` order) and CH ``argMaxIf``
             both pick an arbitrary one, not guaranteed to be the same row. This
             bites only multi-user sessions with start_time ties; sessions are
             single-user in practice. If it ever matters, make the order total
             on both sides (e.g. argMax over a ``(start_time, id)`` tuple).
          2. Batch-resolve ``{end_user_id -> {user_id, user_id_type,
             user_id_hash}}`` from ``end_users`` (the curated labels), with
             the FK-faithful NULL/'' normalization the reader documents.

        Returns ``{session_id -> {user_id, user_id_type, user_id_hash}}``; a
        session with no end-user span is simply absent (caller defaults to a
        ``{}`` record → all-None fields), matching the old left-join miss.
        """
        from tracer.services.clickhouse.v2.end_user_dict_reader import (
            resolve_end_user_fields,
        )

        ids = [str(s) for s in (session_ids or []) if s]
        if not ids:
            return {}

        # P3b step1.5 — SESSION-id re-key (DESIGN §3 / id_remap_sql). This label
        # (latest end_user per session) is fed the session-list page's session ids,
        # which post-cutover can carry BOTH a straddler's old id AND its (phantom)
        # new id (the no-filter browse list stays bare — gate B). Resolve each
        # span's `trace_session_id` new→old through `trace_session_id_remap` and
        # GROUP on the RESOLVED id, so `argMaxIf` picks the latest user across the
        # UNIFIED old+new span set; then — mirroring `end_user_dict_reader` (commit
        # 9e4ba4f7e: "result key stays the caller's input id") — re-key the output
        # so EVERY caller input id (old or new) maps to its canonical session's
        # label. The query filters the resolved id against the CANONICAL ids of the
        # inputs. Pre-flip NO span matches a `new_id` (resolved == own) AND no input
        # is a new_id, so this is a byte-identical no-op (gate B). NB the
        # `end_user_id` label is itself remap-resolved downstream in
        # `resolve_end_user_fields` (prior slice), so a straddler whose user label
        # also straddles still resolves to one user.
        from tracer.services.clickhouse.v2.id_remap_sql import (
            bounded_survivor_map_subquery,
            resolved_id_expr,
        )

        ts_resolved = resolved_id_expr("latest_trace_session_id", "ts_remap")

        # input id -> canonical (old) id; an OLD id maps to itself, a NEW id to its
        # old_id. Used to (a) scope the resolved GROUP BY and (b) re-key the result.
        read_settings = (
            _session_read_settings(max_result_rows=max(1, len(ids)))
            if deadline is not None
            else None
        )
        input_to_canon = _resolve_session_ids_to_canonical(
            analytics,
            ids,
            deadline=deadline,
            settings=read_settings,
        )
        canonical_ids = {input_to_canon.get(i, i) for i in ids}

        proj_list = [str(p) for p in (project_ids or []) if p]
        proj_clause = ""
        params = {
            "session_ids": tuple(canonical_ids),
            "nil": NIL_UUID,
        }
        if proj_list:
            proj_clause = "AND project_id IN %(project_ids)s"
            params["project_ids"] = tuple(proj_list)

        # ``argMaxIf`` carries the "span has an end_user" predicate INSIDE the
        # aggregate (the latest span whose end_user_id is non-null/non-NIL),
        # rather than in WHERE. Filtering on ``end_user_id`` in WHERE while it is
        # also the argMax target trips the CH 25.3 analyzer ("aggregate function
        # found in WHERE", Code 184). Sessions with no qualifying span yield the
        # 0-UUID (NIL) default and are dropped in the Python pass below. The
        # resolved `trace_session_id` is the GROUP key (so old+new straddler spans
        # land in ONE group keyed by the OLD/canonical id).
        ts_map = bounded_survivor_map_subquery(
            "trace_session_id_remap", candidate_param="session_ids"
        )
        eu_by_session_q = f"""
            WITH
            ts_survivor_map AS ({ts_map}),
            candidate_span_identities AS (
                SELECT DISTINCT project_id, trace_id, id, start_time
                FROM spans
                PREWHERE 1 = 1
                  {proj_clause}
                  AND (
                      trace_session_id IN %(session_ids)s
                      OR trace_session_id IN (
                          SELECT any_id
                          FROM ts_survivor_map
                          WHERE survivor_id IN %(session_ids)s
                      )
                  )
            ),
            latest_candidate_spans AS (
                SELECT
                    project_id,
                    trace_id,
                    id,
                    start_time,
                    argMax(tuple(trace_session_id), _version).1
                        AS latest_trace_session_id,
                    argMax(tuple(end_user_id), _version).1 AS latest_end_user_id,
                    argMax(is_deleted, _version) AS latest_is_deleted
                FROM spans
                PREWHERE 1 = 1
                  {proj_clause}
                  AND (project_id, trace_id, id, start_time) IN (
                      SELECT project_id, trace_id, id, start_time
                      FROM candidate_span_identities
                  )
                GROUP BY project_id, trace_id, id, start_time
            ),
            resolved_candidate_spans AS (
                SELECT
                    {ts_resolved} AS session_id,
                    latest_end_user_id AS end_user_id,
                    start_time,
                    trace_id,
                    id
                FROM latest_candidate_spans
                LEFT JOIN ts_survivor_map AS ts_remap
                    ON latest_trace_session_id = ts_remap.any_id
                WHERE latest_is_deleted = 0
                  AND {ts_resolved} IN %(session_ids)s
            )
            SELECT
                toString(session_id) AS session_id,
                toString(
                    argMaxIf(
                        end_user_id,
                        tuple(start_time, trace_id, id),
                        end_user_id IS NOT NULL AND end_user_id != toUUID(%(nil)s)
                    )
                ) AS end_user_id
            FROM resolved_candidate_spans
            GROUP BY session_id
        """
        timeout_ms = (
            deadline.remaining_ms(SESSION_LIST_ENRICHMENT_TIMEOUT_MS)
            if deadline is not None
            else 10000
        )
        result = analytics.execute_ch_query(
            eu_by_session_q,
            params,
            timeout_ms=timeout_ms,
            **({"settings": read_settings} if read_settings is not None else {}),
        )

        eu_by_canonical: dict[str, str] = {}
        for row in result.data:
            raw_sid = row.get("session_id") if isinstance(row, dict) else row[0]
            raw_euid = row.get("end_user_id") if isinstance(row, dict) else row[1]
            sid = str(raw_sid) if raw_sid else ""
            euid = str(raw_euid) if raw_euid else ""
            if sid and euid and euid != NIL_UUID:
                eu_by_canonical[sid] = euid

        # Re-key by every caller input id → its canonical session's end_user (so a
        # bare-browse straddler row keyed by either the old OR the new id resolves).
        session_to_eu: dict[str, str] = {}
        for i in ids:
            euid = eu_by_canonical.get(input_to_canon.get(i, i))
            if euid:
                session_to_eu[i] = euid

        if not session_to_eu:
            return {}

        # Step 2 — end_user_id → curated fields from CH (batch).
        fields_by_eu = resolve_end_user_fields(
            set(session_to_eu.values()),
            project_ids=proj_list or None,
            timeout_ms=(
                deadline.remaining_ms(SESSION_LIST_ENRICHMENT_TIMEOUT_MS)
                if deadline is not None
                else None
            ),
            settings=read_settings,
        )

        out: dict[str, dict] = {}
        for sid, euid in session_to_eu.items():
            rec = fields_by_eu.get(euid)
            if rec is None:
                # Present end_user_id with no curated row (orphan) → all-None,
                # faithful to the old FK miss.
                out[sid] = {
                    "user_id": None,
                    "user_id_type": None,
                    "user_id_hash": None,
                }
            else:
                out[sid] = rec
        return out

    @staticmethod
    def _fetch_session_names(
        session_ids,
        project_ids=None,
        deadline: ReadDeadline | None = None,
        *,
        project_id_by_session=None,
    ):
        """Resolve ``{session_id -> display name}`` for a page of session ids.

        CH-derived-dimensions cutover (DESIGN §5.2). The display name is
        ``COALESCE(overlay.display_name, trace_sessions.external_session_id)``:
        the immutable external session id comes from the CH ``trace_sessions``
        table (replacing the old back-fill from PG ``TraceSession.name``), and the
        optional user rename override comes from the PG ``TraceSessionOverlay``
        (the UI-sourced overlay, soft-id linked by ``trace_session_id``).

        ``project_ids`` scopes the overlay read defensively (the overlay is
        unique on ``trace_session_id`` so a page's ids can't collide across
        tenants, but scoping keeps the query tenant-bounded). A session absent
        from both CH and the overlay → ``None`` (faithful to the old miss).
        """
        from tracer.models.trace_session import TraceSessionOverlay
        from tracer.services.clickhouse.v2.trace_session_dict_reader import (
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

        # External session id from CH (immutable identity).
        external_map = resolve_external_session_ids(
            ids,
            project_ids=proj_list or None,
            timeout_ms=(
                deadline.remaining_ms(SESSION_LIST_ENRICHMENT_TIMEOUT_MS)
                if deadline is not None
                else None
            ),
            settings=(
                _session_read_settings(max_result_rows=max(1, len(ids)))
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
        analytics=None,
        *,
        deadline: ReadDeadline | None = None,
    ):
        """Build the synthetic ``trace_session_id`` IN/NOT-IN filter for the
        three-state ``bookmarked`` flag (DESIGN §5.2), or ``None`` for no filter.

        The bookmark state is now a PG ``TraceSessionOverlay`` row
        (``bookmarked=True``), not a column on the (CH-bound) session. So:

          • ``None``  → ``None`` (no filter; the CH builder lists everything).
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
        if ids and analytics is not None:
            canonical_ids = _resolve_session_ids_to_canonical(
                analytics,
                ids,
                deadline=deadline,
                settings=(
                    _session_read_settings(max_result_rows=max(1, len(ids)))
                    if deadline is not None
                    else None
                ),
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
        analytics,
        validated_data,
        org_project_ids=None,
        bookmark_filter=None,
        read_deadline: ReadDeadline | None = None,
        export: bool = False,
    ):
        """List sessions using ClickHouse backend.

        When ``org_project_ids`` is provided the builder is constructed
        with `project_ids=...` and the session list spans all projects in
        the org.

        ``bookmark_filter`` is the optional synthetic ``trace_session_id``
        IN/NOT-IN filter (built by ``_build_bookmark_filter`` from the PG
        ``TraceSessionOverlay``) that implements the three-state ``bookmarked``
        flag against the CH path (DESIGN §5.2). ``None`` ⇒ no bookmark filtering.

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

        # Three-state bookmark filter (DESIGN §5.2): a synthetic
        # ``trace_session_id`` IN/NOT-IN over the PG overlay's bookmarked ids,
        # resolved by ``_build_bookmark_filter``. None ⇒ no bookmark filtering.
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
            # Old tokens contain insert-only rollup time/raw-ID boundaries.
            # Bind the new contract before both decode and encode so they fail
            # closed instead of being interpreted as canonical latest state.
            "session_order_contract": "latest-root-physical-key-v2-string-page-first",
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
        annotation_label_ids = []
        annotation_label_ids_by_project = None
        if needs_annotation_completeness:
            if org_scope:
                labels_by_project = get_annotation_labels_by_project(
                    [str(value) for value in org_project_ids],
                    organization=org,
                )
                annotation_label_ids_by_project = {
                    project_key: [str(label.id) for label in labels]
                    for project_key, labels in labels_by_project.items()
                }
            else:
                annotation_labels = get_annotation_labels_for_project(project_id)
                annotation_label_ids = [str(label.id) for label in annotation_labels]

        builder = SessionListQueryBuilderV2(
            project_id=None if org_scope else str(project_id),
            project_ids=[str(p) for p in org_project_ids] if org_scope else None,
            filters=filters,
            page_number=page_number,
            page_size=page_size,
            sort_params=sort_params,
            user_id=None,
            annotation_label_ids=annotation_label_ids,
            annotation_label_ids_by_project=annotation_label_ids_by_project,
            bounded_internal_scan=cursor_enabled,
        )
        # Pin before any route or seed decision reads the slack, so every
        # statement of this hop uses the value the pagination started with.
        pin_filter_seed_witness_slack(builder, cursor_state)
        prefer_bounded = builder.prefers_bounded_filter_page() is True
        candidate_cursor = bool(
            cursor_enabled
            and not prefer_bounded
            and builder.supports_candidate_cursor_page()
        )
        if (
            cursor_enabled
            and not candidate_cursor
            and not builder.supports_bounded_filter_scan()
        ):
            if cursor_state is not None:
                raise ListCursorError(
                    "cursor_unsupported",
                    "Cursor pagination is unavailable for this query shape.",
                )
            cursor_enabled = False
            builder._bounded_internal_scan = False

        def _page_read_settings(max_result_rows):
            # The cursor freezes window/keyset progress only. Each finite read
            # resolves current latest state without a merge-unstable ceiling.
            return _session_read_settings(max_result_rows=max_result_rows)

        # Phase 1: select the exact page identities before hydrating cost/token,
        # content, and attributes. Default/session-level shapes use the narrow
        # one-query candidate selector. Scalar span attributes (for example
        # ``final_status``) use adjacent root-session seed pages plus finite
        # latest-state classification. The latter avoids the historical
        # full-window GROUP BY that timed out on high-volume tenants while
        # preserving the same newest-session page membership.
        candidate_first = (
            not prefer_bounded
            and builder.supports_candidate_first_page()
            and (not cursor_enabled or candidate_cursor)
        )
        bounded_page = None
        candidate_cursor_has_more = False
        if not candidate_first and not builder.supports_bounded_filter_scan():
            degraded_error_code = builder.bounded_filter_degraded_error_code()
            logger.warning(
                "bounded_session_list_shape_unsupported",
                filter_count=len(filters),
                sort_count=len(sort_params),
                error_code=degraded_error_code,
            )
            if degraded_error_code == "unsupported_filter_shape":
                raise UnsupportedFilterShapeError(
                    "session filter configuration is invalid"
                )
            if degraded_error_code == "unsupported_filter_modifiers":
                return self._gm.custom_error_response(
                    drf_status.HTTP_400_BAD_REQUEST,
                    "This sort can't be combined with the current filters. Clear the sort or the filter.",
                    code="unsupported_sort_filter_combination",
                )
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "This session filter or sort is temporarily unavailable. Please retry shortly.",
                code="service_unavailable",
            )

        candidate_total_count: int | None = None
        candidate_total_is_lower_bound = False
        if candidate_first:
            if candidate_cursor:
                # The candidate statement replays latest state across whatever
                # window it is given, and on a high-volume tenant a month-long
                # window does not return inside the request wall. The reader
                # below issues the SAME statement over the newest slice whose
                # rows fit a budget, then proves the page exact against full
                # state before publishing it, widening to the whole window when
                # it cannot. See ``selectors.session_candidate_slice``.
                slice_page = read_candidate_slice_page(
                    builder=builder,
                    analytics=analytics,
                    deadline=read_deadline,
                    read_settings=_page_read_settings,
                    query_timeout_ms=SESSION_LIST_QUERY_TIMEOUT_MS,
                    before_start_time=(
                        cursor_state.order[0] if cursor_state is not None else None
                    ),
                    before_session_id=(
                        str(cursor_state.order[1]) if cursor_state is not None else None
                    ),
                )
                page_candidates = slice_page.rows
                candidate_cursor_has_more = slice_page.has_more
                prior_seen_rows = (
                    cursor_state.seen_rows if cursor_state is not None else 0
                )
                # A narrowed scan cannot see sessions whose every root is below
                # its floor, so this total is the proven prefix, exactly as on
                # the bounded filter route: rows already published plus the
                # candidates the reader verified against the whole window, not
                # the slice's own count. Re-running the legacy full-window
                # count would reintroduce the timeout this path removes.
                candidate_total_count = prior_seen_rows + slice_page.remaining_count
                candidate_total_is_lower_bound = slice_page.slice_start is not None
            else:
                page_query, page_params = builder.build_candidate_page_query()
                page_result = analytics.execute_ch_query(
                    page_query,
                    page_params,
                    timeout_ms=read_deadline.remaining_ms(
                        SESSION_LIST_QUERY_TIMEOUT_MS
                    ),
                    settings=_page_read_settings(page_size + 1),
                )
                page_candidates = list(page_result.data or [])[:page_size]
            if not candidate_cursor and page_candidates:
                candidate_total_count = int(
                    page_candidates[0].get("total_count", 0) or 0
                )
        else:
            bounded_page = _read_session_filter_page(
                builder,
                analytics,
                read_deadline,
                cursor_state=cursor_state,
                cursor_enabled=cursor_enabled,
                page_wall=bool(validated_data.get("page_wall", True)),
            )
            if not bounded_page.complete:
                if bounded_page.error_code == PAGE_DEPTH_EXCEEDED_CODE:
                    logger.info(
                        "session_list_page_depth_exceeded",
                        project_id=str(project_id) if project_id else None,
                        page_number=page_number,
                        page_size=page_size,
                    )
                    return self._gm.custom_error_response(
                        drf_status.HTTP_422_UNPROCESSABLE_ENTITY,
                        PAGE_DEPTH_EXCEEDED_MESSAGE,
                        code=PAGE_DEPTH_EXCEEDED_CODE,
                    )
                logger.warning(
                    "session_list_bounded_read_incomplete",
                    project_id=str(project_id) if project_id else None,
                    page_number=page_number,
                    error_code=bounded_page.error_code,
                    query_count=bounded_page.query_count,
                )
                if not cursor_enabled or bounded_page.continuation_slice_end is None:
                    return self._gm.custom_error_response(
                        drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Filtered session data is temporarily unavailable. Please retry.",
                        code="service_unavailable",
                    )
            page_candidates = bounded_page.rows
            # As on bounded trace/span lists, this is the proven count prefix.
            # Re-running the legacy full-window count would reintroduce the
            # exact timeout this path removes.
            candidate_total_count = (
                (cursor_state.seen_rows if cursor_state is not None else 0)
                + bounded_page.total_rows_lower_bound
                if cursor_enabled
                else bounded_page.total_rows_lower_bound
            )

        if org_scope and any(
            max(
                int(row.get("project_count", 1) or 1),
                int(row.get("max_project_count", 1) or 1),
            )
            > 1
            for row in page_candidates
        ):
            # Session IDs are the public/enrichment key.  Never merge data from
            # two projects if a malformed import reused that UUID; relational
            # classification reports the collision before any ID-only hydration.
            session_logger.warning(
                "organization_session_identity_collision",
                collision_count=sum(
                    max(
                        int(row.get("project_count", 1) or 1),
                        int(row.get("max_project_count", 1) or 1),
                    )
                    > 1
                    for row in page_candidates
                ),
            )
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Session data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

        return SessionPageSelection(
            builder=builder,
            filters=filters,
            attested_filters=attested_filters,
            page_candidates=page_candidates,
            candidate_total_count=candidate_total_count,
            bounded_page=bounded_page,
            candidate_cursor=candidate_cursor,
            candidate_cursor_has_more=candidate_cursor_has_more,
            candidate_total_is_lower_bound=candidate_total_is_lower_bound,
            cursor_enabled=cursor_enabled,
            cursor_state=cursor_state,
            cursor_scope=cursor_scope,
            cursor_query=cursor_query,
            end_user_display=end_user_display,
        )

    def _list_sessions_clickhouse(
        self,
        request,
        project_id,
        project,
        analytics,
        validated_data,
        org_project_ids=None,
        bookmark_filter=None,
        read_deadline: ReadDeadline | None = None,
        export: bool = False,
    ):
        """Hydrate the identities proved by the shared Session page reader."""
        read_deadline = read_deadline or ReadDeadline.start(
            SESSION_LIST_WALL_DEADLINE_MS
        )
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
            lazy_read_state_snapshot,
            trajectory_read_state,
        )

        # One read state for the whole page: the page selection, the page
        # hydration SQL and the content hydration of its rows below. The
        # builder decides once, under the state it first sees, whether the
        # current-fact relation (stored previews, no refs) may answer; a
        # selection under NOT_READY followed by a hydration build under READY
        # would read those previews as content with no refs to resolve. A
        # second read could differ (a READY from the fallback probe or a true
        # flag is not latched; a NOT_READY with an items table lasts 1 s).
        # The state is read when first needed, so a page that needs none
        # (no candidates, no state-dependent source choice) probes nothing.
        with lazy_read_state_snapshot() as page_read_state:
            selection = self._select_session_page(
                request,
                project_id,
                project,
                analytics,
                validated_data,
                org_project_ids,
                bookmark_filter,
                read_deadline,
                export,
            )
        if not isinstance(selection, SessionPageSelection):
            return selection
        builder = selection.builder
        attested_filters = selection.attested_filters
        page_candidates = selection.page_candidates
        candidate_total_count = selection.candidate_total_count
        bounded_page = selection.bounded_page
        candidate_cursor = selection.candidate_cursor
        cursor_enabled = selection.cursor_enabled
        end_user_display = selection.end_user_display
        org_scope = bool(org_project_ids)
        page_number = builder.page_number

        candidate_ids = [
            str(row.get("session_id", ""))
            for row in page_candidates
            if row.get("session_id")
        ]

        # Once the finite page identities are known, every remaining CH read is
        # independent and candidate-scoped. Run those reads concurrently under
        # the one request wall deadline: endpoint time is selector + slowest
        # enrichment, never selector plus independent per-query allowances.
        hydration_query = ""
        hydration_params: dict = {}
        hydration_read_state = TrajectoryReadState.NOT_READY
        if candidate_ids:
            # The state the page was selected under, never a second read; read
            # here when nothing earlier needed it. Its rows are hydrated under
            # the same state below.
            with lazy_read_state_snapshot(page_read_state):
                hydration_query, hydration_params = builder.build_page_hydration_query(
                    candidate_ids
                )
                hydration_read_state = trajectory_read_state()

        # Get total count — skip the expensive count query when we can infer
        # the total from the Phase 1 result size.
        count_query = ""
        count_params: dict = {}
        if candidate_total_count is None:
            # An out-of-range page has no row to carry count() OVER(). Run the
            # identity-only exact counter, never the historical raw aggregate.
            with lazy_read_state_snapshot(page_read_state):
                count_query, count_params = builder.build_candidate_count_query()

        curated_project_ids = org_project_ids or ([project_id] if project_id else None)
        fallback_row_project_id = str(
            project_id
            or (
                org_project_ids[0]
                if org_project_ids is not None and len(org_project_ids) == 1
                else ""
            )
        )
        project_id_by_session = {
            str(row.get("session_id") or ""): str(
                row.get("project_id") or fallback_row_project_id
            )
            for row in page_candidates
            if row.get("session_id")
        }

        def _execute_page_query(query, params, max_result_rows):
            return analytics.execute_ch_query(
                query,
                params,
                timeout_ms=read_deadline.remaining_ms(
                    SESSION_LIST_ENRICHMENT_TIMEOUT_MS
                ),
                settings=_session_read_settings(max_result_rows=max_result_rows),
            )

        # Requested custom columns a root may not carry: read each from the
        # session's member spans. Attachment keys are never served, and a
        # promoted or sentinel key keeps its root value (rebuilt from content).
        from simulate.utils.recording_visibility import names_attachment
        from tracer.services.clickhouse.v2.trajectory_sql import (
            is_promoted_or_sentinel_key,
        )
        from tracer.views.trace import TRACE_LIST_ENRICHMENT_CHUNK_SIZE

        member_attribute_keys = [
            key
            for key in validated_data.get("attribute_keys") or ()
            if not names_attachment(key) and not is_promoted_or_sentinel_key(key)
        ]
        # task name -> (query, params, row bound: identities x keys)
        member_attribute_tasks: dict[str, tuple[str, dict, int]] = {}
        if candidate_ids and member_attribute_keys:
            identities = [
                (project_id_by_session[sid], sid)
                for sid in candidate_ids
                if project_id_by_session.get(sid)
            ]
            chunk_size = min(
                TRACE_LIST_ENRICHMENT_CHUNK_SIZE, SESSION_ATTRIBUTE_PAGE_LIMIT
            )
            try:
                with lazy_read_state_snapshot(page_read_state):
                    for index, start in enumerate(
                        range(0, len(identities), chunk_size)
                    ):
                        chunk = identities[start : start + chunk_size]
                        query, params = builder.build_session_span_attributes_query(
                            chunk, member_attribute_keys
                        )
                        if query:
                            member_attribute_tasks[f"session_attributes:{index}"] = (
                                query,
                                params,
                                len(chunk) * len(member_attribute_keys),
                            )
            except ValueError:
                session_logger.warning(
                    "session_list_attribute_scope_invalid",
                    project_id=str(project_id) if project_id else None,
                    page_number=page_number,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Session data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )

        tasks: dict[str, tuple] = {}
        if hydration_query:
            tasks["hydration"] = (
                _execute_page_query,
                (hydration_query, hydration_params, max(1, len(candidate_ids))),
            )
        for task_name, (query, params, expected_rows) in member_attribute_tasks.items():
            tasks[task_name] = (_execute_page_query, (query, params, expected_rows))
        if count_query:
            tasks["count"] = (
                _execute_page_query,
                (count_query, count_params, 1),
            )
        completed: dict[str, object] = {}
        if tasks:
            pool = ThreadPoolExecutor(max_workers=min(4, len(tasks)))
            futures = {
                pool.submit(callable_, *call_args): phase
                for phase, (callable_, call_args) in tasks.items()
            }
            try:
                # These two helpers use clickhouse-connect singleton readers
                # and a PG overlay read, so keep them on the request thread.
                # They overlap the native-driver futures above while sharing
                # the same remaining wall deadline.
                if candidate_ids:
                    try:
                        completed["names"] = self._fetch_session_names(
                            candidate_ids,
                            curated_project_ids,
                            read_deadline,
                            project_id_by_session=project_id_by_session,
                        )
                    except Exception as exc:
                        if not (
                            is_read_budget_error(exc) or is_clickhouse_query_error(exc)
                        ):
                            raise
                        # A display-name lookup is optional enrichment: the
                        # selector and page hydration are already exact. Keep
                        # the rows/cursor and fall back to a null display label.
                        session_logger.warning(
                            "session_list_name_enrichment_unavailable",
                            project_id=str(project_id) if project_id else None,
                            page_number=page_number,
                            error_type=type(exc).__name__,
                        )
                        completed["names"] = {}
                    try:
                        completed["end_users"] = self._fetch_end_user_info(
                            candidate_ids,
                            analytics,
                            curated_project_ids,
                            read_deadline,
                        )
                    except Exception as exc:
                        if not (
                            is_read_budget_error(exc) or is_clickhouse_query_error(exc)
                        ):
                            raise
                        # User labels are likewise presentation-only here;
                        # membership was decided by the bounded selector. A CH
                        # memory/timeout failure must not discard that exact page
                        # or advance a different cursor checkpoint on retry.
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

        hydration_result = completed.get("hydration")
        hydration_rows = list(
            hydration_result.data if hydration_result is not None else []
        )
        messages_unavailable: dict[str, list[str]] = {}
        if hydration_rows:
            from tracer.services.clickhouse.v2.query_builders.session_list import (
                SESSION_MESSAGES_UNAVAILABLE_KEY,
                hydrate_session_page_rows,
            )
            from tracer.services.clickhouse.v2.trajectory_refs import (
                analytics_items_query,
            )

            # A page read with content refs (only while the store is
            # readable) has its first/last messages and compacted roots'
            # attributes hydrated here; a dev page has no refs and is left
            # as it is. The state is the one the hydration SQL was built
            # under, never a new read. An items failure raises
            # TrajectoryHydrationUnavailable (503).
            read_state = hydration_read_state
            if read_state.projects_pointers:
                hydrate_session_page_rows(
                    hydration_rows,
                    analytics_items_query(
                        analytics,
                        timeout_ms=lambda: read_deadline.remaining_ms(
                            SESSION_LIST_ENRICHMENT_TIMEOUT_MS
                        ),
                    ),
                    state=read_state,
                    surface="session_csv" if export else "session_list",
                    csv=bool(export),
                    project_id=(
                        None
                        if org_scope
                        else (str(project_id) if project_id is not None else "")
                    ),
                    project_ids=(
                        [str(p) for p in org_project_ids] if org_scope else None
                    ),
                )
                for row in hydration_rows:
                    sides = row.pop(SESSION_MESSAGES_UNAVAILABLE_KEY, None)
                    if sides:
                        messages_unavailable[str(row.get("session_id", ""))] = sides
        metrics_by_id = {str(row.get("session_id", "")): row for row in hydration_rows}
        # Preserve the candidate selector's deterministic order rather than
        # depending on GROUP BY output order from the hydration query.
        actual_data = [
            metrics_by_id[sid] for sid in candidate_ids if sid in metrics_by_id
        ]
        if len(actual_data) != len(candidate_ids):
            session_logger.warning(
                "session_list_metrics_hydration_incomplete",
                expected_rows=len(candidate_ids),
                actual_rows=len(actual_data),
            )
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Session data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        session_ids_page = [str(row.get("session_id", "")) for row in actual_data]

        if candidate_total_count is not None:
            total_count = candidate_total_count
        else:
            count_result = completed.get("count")
            if (
                org_scope
                and count_result is not None
                and count_result.data
                and int(count_result.data[0].get("max_project_count", 1) or 1) > 1
            ):
                session_logger.warning(
                    "organization_session_identity_collision",
                    collision_count=1,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Session data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            total_count = (
                count_result.data[0].get("total", 0)
                if count_result is not None and count_result.data
                else 0
            )

        formatted = builder.format_sessions(
            [(list(row.values())) for row in actual_data],
            list(actual_data[0].keys()) if actual_data else [],
        )
        name_map = completed.get("names") or {}
        end_user_map = completed.get("end_users") or {}
        attr_result_data = builder.expand_page_attribute_rows(hydration_rows)
        for entry in formatted:
            session_id = str(entry.get("session_id", ""))
            entry_project_id = project_id_by_session.get(session_id, "")
            if not entry_project_id:
                session_logger.warning(
                    "session_list_project_evidence_missing",
                    session_id=session_id,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Session data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            entry["project_id"] = entry_project_id
            if session_id in messages_unavailable:
                # The stored preview is shown and marked as not the full content.
                entry["content_unavailable"] = messages_unavailable[session_id]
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
        if member_attribute_tasks:
            from tracer.views.trace import projected_attribute_value

            requested_member_keys = set(member_attribute_keys)
            # By session id: each row's project must be its page session's.
            member_values: dict[str, dict[str, Any]] = {}
            member_marks: set[str] = set()
            try:
                for task_name, task in member_attribute_tasks.items():
                    expected_rows = task[2]
                    task_result = cast(QueryResult | None, completed.get(task_name))
                    task_rows = list(task_result.data if task_result else [])
                    if len(task_rows) > expected_rows:
                        raise ValueError("session attribute replay exceeded its bound")
                    for row in task_rows:
                        sid = str(row.get("session_id") or "")
                        if not sid or project_id_by_session.get(sid) != str(
                            row.get("project_id") or ""
                        ):
                            raise ValueError("session attribute row escaped the page")
                        if row.get("member_resource_mark"):
                            member_marks.add(sid)
                        values = member_values.setdefault(sid, {})
                        projected = projected_attribute_value(
                            row, requested_member_keys, values
                        )
                        if projected is not None:
                            key, value = projected
                            values[key] = value
            except ValueError as exc:
                session_logger.warning(
                    "session_list_attribute_replay_invalid",
                    error_type=type(exc).__name__,
                    project_id=str(project_id) if project_id else None,
                    page_number=page_number,
                )
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Session data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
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
                    window=hydration_window(hydration_params),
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

        cursor_seen_rows, next_cursor, cursor_has_more = selection.cursor(total_count)

        # Candidate order can come from the insert-only session rollup; every
        # returned row is still replayed through finite latest state, but that
        # ordering source cannot retract historical versions, so a page built
        # on it is inexact however complete the read was.  This qualifies the
        # page, not the pagination mode, so it applies to both branches below.
        candidate_seed_is_sampled = getattr(
            builder, "filter_candidate_seed_is_sampled", None
        )
        ordering_source_exact = not (
            callable(candidate_seed_is_sampled) and candidate_seed_is_sampled()
        )

        metadata = {"total_rows": total_count}
        if candidate_cursor:
            narrowed = selection.candidate_total_is_lower_bound
            metadata.update(
                {
                    **({} if narrowed else {"total_rows_exact": total_count}),
                    "total_rows_is_lower_bound": narrowed,
                    "has_more": cursor_has_more,
                    "next_cursor": next_cursor,
                    "next_cursor_fingerprint": (
                        list_cursor_boundary_fingerprint(next_cursor)
                    ),
                    "query_complete": True,
                    "query_status": "complete",
                    "query_error_code": None,
                    **list_page_exactness(
                        complete=True,
                        ordering_source_exact=ordering_source_exact,
                    ),
                }
            )
        elif bounded_page is not None:
            # The selector proves page membership and whether another page
            # exists, but it may stop once that ordered prefix is proved.  Its
            # count is therefore a lower bound, not an exact full-window count.
            # A page the reader did not finish is not made complete by the
            # fact that it can be resumed. Carrying a cursor is what lets the
            # caller continue; it is not evidence that this chunk is whole.
            # Rule B makes a wall-stopped page the normal case on this route,
            # so publishing it as complete would tell every caller that a
            # short page is the whole answer.
            public_chunk_complete = bounded_page.complete
            metadata.update(
                {
                    "total_rows_is_lower_bound": True,
                    "has_more": cursor_has_more
                    if cursor_enabled
                    else bounded_page.has_more,
                    "query_complete": public_chunk_complete,
                    "query_status": (
                        "complete" if public_chunk_complete else bounded_page.status
                    ),
                    "query_error_code": (
                        None if public_chunk_complete else bounded_page.error_code
                    ),
                    **list_page_exactness(
                        complete=public_chunk_complete,
                        ordering_source_exact=ordering_source_exact,
                    ),
                }
            )
        # Provenance names the source of an inexact page, so it belongs only
        # where a page contract was published at all.
        if not ordering_source_exact and (candidate_cursor or bounded_page is not None):
            metadata["query_provenance"] = "spans_per_session_candidate"
        if not candidate_cursor:
            metadata.update(
                cursor_page_metadata(
                    enabled=cursor_enabled,
                    has_more=cursor_has_more,
                    seen_rows=cursor_seen_rows,
                    next_cursor=next_cursor,
                    unseen_row_proven=bool(
                        bounded_page is not None and bounded_page.has_more
                    ),
                )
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
            rows = result.get("table")
            # A message cell whose full content could not be read holds only
            # its stored preview: in the CSV it carries the fixed marker. This
            # is done here rather than with ``export=True``, which would also
            # turn a truncated bounded page (disclosed in-band below) into a
            # 503 and drop the cursor read.
            from tracer.services.clickhouse.v2.query_builders.session_list import (
                SESSION_MESSAGE_COLUMNS,
            )
            from tracer.services.clickhouse.v2.trajectory_hydration import (
                CONTENT_UNAVAILABLE_KEY,
                CSV_UNAVAILABLE_PREFIX,
            )

            for row in rows or ():
                for column in row.get(CONTENT_UNAVAILABLE_KEY) or ():
                    if column not in SESSION_MESSAGE_COLUMNS:
                        continue
                    value = row.get(column)
                    text = value if isinstance(value, str) else str(value or "")
                    if not text.startswith(CSV_UNAVAILABLE_PREFIX):
                        row[column] = CSV_UNAVAILABLE_PREFIX + text
            return bounded_page_csv_response(
                rows=rows,
                metadata=result.get("metadata"),
                filename=f"{project.name or 'project'}_sessions.csv",
            )

        except (TrajectoryHydrationUnavailable, TrajectoryContentUnavailable):
            # The session list leaves these to the global handler (503, with
            # Retry-After only when retrying can help); so does its export.
            raise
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
            except Http404:
                session_fields = _resolve_ch_session_fields(request, trace_session_id)
                if not session_fields:
                    return self._gm.bad_request("Session not found.")
                session_id = str(trace_session_id)
                session_name = (
                    session_fields.get("display_name")
                    or session_fields.get("external_session_id")
                    or ""
                )

            qp = PaginationQuerySerializer(data=request.query_params)
            qp.is_valid(raise_exception=True)
            page = qp.validated_data["page"]
            page_size = qp.validated_data["page_size"]

            # Query the authoritative eval table through the CH25 connection.
            from tracer.services.clickhouse.eval_logger_table import (
                eval_logger_lifecycle_projection,
                eval_logger_live_state_columns,
                eval_logger_source,
                eval_logger_version_column,
            )
            from tracer.services.clickhouse.v2.query_builders.trace_detail import (
                _parse_output_str_list,
            )

            analytics = V2AnalyticsQueryService()
            read_deadline = ReadDeadline.start(SESSION_LIST_WALL_DEADLINE_MS)
            el_table, _ = eval_logger_source()
            _, el_pred = eval_logger_source(
                "latest_eval", include_cdc_tombstone_guard=True
            )
            el_version = eval_logger_version_column(el_table)
            lifecycle_projection = eval_logger_lifecycle_projection(el_table)
            live_projection = ", ".join(
                f"eval_scan.{column}"
                for column in eval_logger_live_state_columns(el_table)
            )
            read_settings = {
                **SESSION_LIST_READ_SETTINGS,
                "max_result_bytes": SESSION_LIST_RESULT_BYTES,
                "result_overflow_mode": "throw",
            }

            total = _count_session_evals(
                analytics,
                session_id,
                read_deadline.remaining_ms(SESSION_LIST_QUERY_TIMEOUT_MS),
            )

            items = []
            if total > 0:
                start = page * page_size
                logs_q = f"""
                    SELECT
                        toString(id) AS id,
                        toString(custom_eval_config_id) AS custom_eval_config_id,
                        output_bool,
                        output_float,
                        output_str,
                        output_str_list,
                        error,
                        error_message,
                        eval_explanation,
                        results_explanation,
                        status,
                        skipped_reason,
                        target_type,
                        created_at
                    FROM (
                        SELECT
                            eval_scan.id,
                            eval_scan.custom_eval_config_id,
                            eval_scan.output_bool,
                            eval_scan.output_float,
                            eval_scan.output_str,
                            eval_scan.output_str_list,
                            eval_scan.error,
                            eval_scan.error_message,
                            eval_scan.eval_explanation,
                            eval_scan.results_explanation,
                            {lifecycle_projection},
                            eval_scan.target_type,
                            eval_scan.created_at,
                            {live_projection}
                        FROM {el_table} AS eval_scan
                        WHERE eval_scan.trace_session_id = %(sid)s
                          AND eval_scan.target_type = 'session'
                        ORDER BY eval_scan.{el_version} DESC
                        LIMIT 1 BY eval_scan.id
                    ) AS latest_eval
                    WHERE {el_pred}
                    ORDER BY created_at DESC, id DESC
                    LIMIT %(limit)s OFFSET %(offset)s
                """
                logs_r = analytics.execute_ch_query(
                    logs_q,
                    {"sid": session_id, "limit": page_size, "offset": start},
                    timeout_ms=read_deadline.remaining_ms(
                        SESSION_LIST_QUERY_TIMEOUT_MS
                    ),
                    settings={
                        **read_settings,
                        "max_result_rows": page_size,
                    },
                )

                config_ids = {
                    r["custom_eval_config_id"]
                    for r in logs_r.data
                    if r.get("custom_eval_config_id")
                }
                config_map = {}
                if config_ids:
                    configs = CustomEvalConfig.objects.filter(
                        id__in=config_ids,
                        deleted=False,
                    ).select_related("eval_template")
                    config_map = {str(c.id): c for c in configs}

                for log in logs_r.data:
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
                            _parse_output_str_list(log.get("output_str_list"))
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
            if is_clickhouse_api_read_unavailable_error(exc):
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
