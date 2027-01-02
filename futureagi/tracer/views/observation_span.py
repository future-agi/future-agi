import concurrent.futures
import copy
import functools
import hashlib
import json
import math
import uuid
from collections import defaultdict
from contextvars import Context
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Literal, NamedTuple

import structlog
from django.conf import settings
from django.core.cache import cache as django_cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import (
    DatabaseError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    close_old_connections,
    transaction,
)
from django.db.models import (
    Avg,
    Case,
    Count,
    Exists,
    F,
    FloatField,
    IntegerField,
    JSONField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    When,
)
from django.db.models.functions import JSONObject, Round
from django.http import Http404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager
from analytics.utils import (
    MixpanelEvents,
    MixpanelTypes,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from model_hub.models.choices import (
    AnnotationTypeChoices,
    DataTypeChoices,
    FeedbackSourceChoices,
)
from model_hub.models.develop_annotations import Annotations, AnnotationsLabels
from model_hub.models.evals_metric import Feedback
from model_hub.models.prompt_label import LabelTypeChoices, PromptLabel
from model_hub.models.run_prompt import PromptVersion
from model_hub.models.score import Score
from model_hub.services.annotation_label_archive import (
    LabelInUseError,
    archive_label,
)
from model_hub.services.score_projects import score_project_write
from model_hub.utils.eval_list import derive_output_type
from model_hub.utils.eval_playground_span_context import (
    TraceSpansUnavailable,
    build_span_context,
    span_for_run,
    trace_spans_for_run,
)
from model_hub.views.scores import (
    _auto_complete_queue_items,
    _auto_create_queue_items_for_default_queues,
    _resolve_and_hold_queue_item,
)
from tfc.routers import primary_required
from tfc.utils.api_contracts import read_only_post, validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.base_viewset import (
    BaseModelViewSetMixin,
    no_rows_q,
    withholds_workspace_rows,
)
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import HeavyListPagination
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import (
    EndUser,
    EvalEntryStatus,
    EvalLogger,
    ObservationSpan,
)
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.span_notes import SpanNotes
from tracer.models.trace import Trace
from tracer.models.why import NOT_A_RESCORE_COPY
from tracer.selectors.trace_filter_reads import (
    CURSOR_REQUIRED_CODE,
    CURSOR_REQUIRED_MESSAGE,
    PAGE_DEPTH_EXCEEDED_CODE,
    PAGE_DEPTH_EXCEEDED_MESSAGE,
    bounded_filter_floor_order,
    bounded_numbered_page_depth_exceeded,
    numbered_page_depth_exceeded,
)
from tracer.serializers.filters import (
    ObserveGraphDataQuerySerializer,
    ObserveGraphDataRequestSerializer,
    ObserveGraphDataResponseSerializer,
    PageDepthExceededErrorSerializer,
)
from tracer.serializers.observation_span import (
    ObservationAttributeListQuerySerializer,
    ObservationAttributeListResponseSerializer,
    ObservationSpanDetailResponseSerializer,
    ObservationSpanSerializer,
    RootSpansQuerySerializer,
    RootSpansResponseSerializer,
    SpanExportQuerySerializer,
    SpanIndexQuerySerializer,
    SpanListQuerySerializer,
    SpanObserveIndexQuerySerializer,
    SpanObserveListQuerySerializer,
    SpanObserveListResponseSerializer,
    SpanPrototypeListResponseSerializer,
    SpanReferenceQuerySerializer,
    SubmitFeedbackActionTypeSerializer,
    SubmitFeedbackSerializer,
)
from tracer.serializers.trace import (
    RUN_SCOPE_KEYS,
    TraceNavigationResponseSerializer,
    TraceSerializer,
)
from tracer.services.attachments.references import attributes_as_sent
from tracer.services.clickhouse.application_read_policy import (
    application_read_settings,
)
from tracer.services.clickhouse.attribute_reads import (
    ATTRIBUTE_READ_EXPLICIT_SEGMENT,
    AttributeReadMetadata,
    AttributeReadSelector,
    IncompleteLatestStateReplay,
    InvalidAttributeKey,
    InvalidAttributeSearch,
    merge_read_metadata,
)
from tracer.services.clickhouse.bounded_graph_reads import BoundedGraphReadError
from tracer.services.clickhouse.graph_action_deadline import (
    GraphActionUnavailable,
    bounded_graph_action_request,
    finish_graph_action_response,
    graph_action_postgres_budget,
    graph_action_remaining_ms,
    start_graph_action_deadline,
)
from tracer.services.clickhouse.graph_dispatch import (
    AnnotationLabelNotAvailableError,
    enforce_exact_graph_data_contract,
    fetch_annotation_graph_ch,
    fetch_eval_graph_ch,
    fetch_system_metric_graph_ch,
    graph_payload_is_publishable,
)
from tracer.services.clickhouse.list_cursor import (
    ListCursorError,
    bounded_chunk_complete,
    cursor_page_metadata,
    cursor_scope_for_request,
    decode_list_cursor,
    encode_list_cursor,
    exact_total_explicitly_required,
    frozen_window_filter,
    snapshot_cursor_supported,
)
from tracer.services.clickhouse.list_page_contract import list_page_exactness
from tracer.services.clickhouse.list_request_deadline import bounded_list_request
from tracer.services.clickhouse.page_dedup import paginate_deduped
from tracer.services.clickhouse.query_builders.eval_status import (
    NON_TERMINAL_STATUS_RANK,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
)
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.read_budget import (
    ReadDeadline,
    ReadDeadlineExceeded,
    clickhouse_error_code,
    clickhouse_read_error_cause,
    clickhouse_read_failure_reason,
    is_clickhouse_api_read_unavailable_error,
    is_clickhouse_query_error,
    is_read_budget_error,
)
from tracer.services.clickhouse.skill_replay_errors import (
    SKILL_LIST_TOO_LARGE_MESSAGE,
    is_skill_replay_overflow,
)
from tracer.services.clickhouse.v2 import span_writer
from tracer.services.clickhouse.v2.physical_span_detail_reads import (
    PhysicalSpanDetailError,
    read_physical_span_detail,
)
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_enabled
from tracer.services.clickhouse.v2.saved_tags_overlay import parse_ingested_tags
from tracer.services.clickhouse.v2.saved_tags_writer import (
    ENTITY_SPAN,
    InvalidTagsError,
    SavedTagsError,
    TagProjectError,
    clamp_redacted_tag_items,
    normalize_tag_items,
    parse_tag_project_id,
    span_project_in_scope,
    write_saved_tags,
)
from tracer.services.clickhouse.v2.span_selectors import (
    bound_observe_list_value,
    flatten_span_attributes_into_entry,
    merge_content_rows,
    merged_row_span_attributes,
)
from tracer.services.clickhouse.v2.trace_detail_reads import read_saved_tags
from tracer.services.clickhouse.v2.trace_session_dict_reader import (
    resolve_session_filter_values,
)
from tracer.services.current_tags import current_tag_names
from tracer.services.eval_tasks.recalculate import (
    HANDED_TO_TASK,
    KEPT,
    LEFT_RETIRED,
    RESTORED,
    SEVERAL_TASK_RESULTS,
    RecalculationRefused,
    abandon_recalculation,
    begin_recalculation,
    begin_untasked_recalculation,
    close_untasked_recalculation,
    keep_replacement,
    refuse_unfinished,
    refuse_while_untasked_runs,
)
from tracer.services.eval_tiles import count_column_metadata, latest_row_per_eval
from tracer.services.filter_attestation import (
    applied_filter_attestation,
    graph_execution_filters,
    graph_query_evidence,
)
from tracer.services.filter_principal_context import (
    FilterPrincipalContextError,
    bind_request_my_annotations_principal,
)
from tracer.services.postgres_read_policy import ApplicationPostgresReadError
from tracer.services.simulation_recordings import (
    RecordingLookupUnavailable,
    TraceEvidenceUnavailable,
    recording_resource_marks,
    trace_row_metadata,
)
from tracer.services.trace_bookmarks import is_span_bookmark_filter
from tracer.utils.annotations import build_annotation_subqueries
from tracer.utils.bounded_csv import (
    BOUNDED_SPAN_EXPORT_PAGE_SIZE,
    bounded_page_csv_response,
    id_column_names,
)
from tracer.utils.create_otel_span import (
    ID_REFUSAL,
    SpanFieldValueError,
    SpanIdCollisionError,
    admitted_otel_spans,
    hold_projects_to_seed,
    insert_changed_span,
    mirrored_otel_spans,
    prepare_otel_span,
    scrub_pii_in_otel_spans,
    scrub_pii_in_span_rows,
    store_otel_span,
)
from tracer.utils.eval import (
    evaluate_observation_span,
    evaluate_observation_span_observe,
)
from tracer.utils.eval_tags import span_type_eval_tags
from tracer.utils.filters import FilterEngine
from tracer.utils.helper import (
    eval_output_type_for_config,
    get_annotation_labels_by_project,
    get_annotation_labels_for_project,
    get_default_span_config,
    update_column_config_based_on_eval_config,
    update_span_column_config_based_on_annotations,
)
from tracer.utils.nonfinite_floats import parse_span_content
from tracer.utils.otel import (
    NumberFieldError,
    ResourceLimitError,
    calculate_cost,
    fill_total_tokens,
)
from tracer.utils.pii_scrubber import PIIScrubError
from tracer.utils.property_registry import validate_property_graph_namespace
from tracer.utils.skill_attributes import (
    drop_skill_read_markers,
    drop_skill_read_markers_from_text,
)
from tracer.utils.skill_files_read import (
    events_as_sent,
    file_attributes_as_sent,
    nonspan_attributes,
    nonspan_attributes_as_sent,
    stored_events,
    stored_file_attributes,
)
from tracer.utils.sql_queries import SQL_query_handler
from tracer.views.agent_answers import (
    SPAN,
    AgentFilterError,
    canonical_trace_id,
    compact_span,
    for_agent,
    list_page,
    list_query,
)

logger = structlog.get_logger(__name__)

# The answer to a span payload conversion refuses. Fixed: the error's own text
# can quote a value from the request.
OTEL_SPAN_PAYLOAD_UNREADABLE = "The span payload could not be read."

SPAN_DETAIL_TRACE_LIMIT_MESSAGE = (
    "This span is in a trace with more than 1,000 spans, which is more than "
    "span details can open. Filter the span list by its trace ID to see its spans."
)

SPAN_LIST_WALL_DEADLINE_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
SPAN_LIST_CANDIDATE_DEADLINE_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
SPAN_LIST_ENRICHMENT_TIMEOUT_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
# A cursor page stops acquiring rows here and publishes the rows found so far
# plus a resumable checkpoint. Numbered pages cannot resume, so they keep the
# candidate deadline above; hydration stays under the request wall.
SPAN_LIST_PAGE_WALL_MS = settings.SPAN_LIST_PAGE_WALL_MS
# A request that refuses a lower-bound total (allow_sampled=false without a
# cursor) when only a bounded page is available.
EXACT_TOTAL_UNAVAILABLE_CODE = "exact_total_unavailable"
EXACT_TOTAL_UNAVAILABLE_MESSAGE = (
    "An exact total for these spans is not available for this request. "
    "Send cursor_mode=true to page through them, or leave out allow_sampled "
    "to accept a lower-bound total."
)
# The same refusal on the task/prompt-version span list, which has no cursor.
# Its code stays the generic one that list has always returned.
EXACT_TOTAL_REFUSED_NO_CURSOR_MESSAGE = (
    "An exact total for these spans is not available for this request. "
    "Leave out allow_sampled to accept a lower-bound total."
)
# A numbered filtered page whose bounded scan used its whole statement budget
# before it filled the page. The budget is a count, not a clock, so the same
# request stops at the same place every time. Code stays service_unavailable.
SCAN_BUDGET_EXCEEDED_MESSAGE = (
    "The filters match too few spans to fill this page within the scan limit. "
    "Send cursor_mode=true to page through the matches, or narrow the time "
    "range."
)
# Bound header and data cells, including blanks for sparse custom attributes.
SPAN_EXPORT_MAX_CELLS = 100_000
# Bound the text one export holds: rows are kept in memory and the CSV is
# buffered before it is sent, so cell counts alone do not bound memory.
SPAN_EXPORT_MAX_TEXT_CHARS = 16_000_000
# A later page starts only with this much of the shared wall left, so the
# walk does not admit a page it cannot finish.
SPAN_EXPORT_MIN_PAGE_MS = 2_000
# A cursor carries the widened scan slice to its next response. Lanes without
# a seed width policy cap that carried width at the unmeasured ceiling the
# row-budgeted lanes use (FilterSeedWidthPolicy.unsignalled_cap).
SPAN_LIST_CARRIED_SLICE_WIDTH_CAP = timedelta(hours=4)
# The bounded selector sizes workers per statement kind: one for a narrow seed,
# a classifier and every probe; FILTER_SELECTOR_WIDE_SEED_MAX_THREADS for a
# seed over a slice wider than one day; FILTER_SELECTOR_POPULATION_MAX_THREADS
# for a broad population proof. This dict therefore carries no worker pin: the
# selector merges it OVER its own defaults, so a "max_threads" here would cap
# every kind to that one number - which is what kept the span list's 48 h seeds
# on a single worker.
SPAN_LIST_READ_SETTINGS = {
    "max_block_size": settings.OBSERVABILITY_LIST_MAX_BLOCK_SIZE,
    "max_memory_usage": settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES,
    "max_bytes_to_read": settings.OBSERVABILITY_LIST_MAX_BYTES,
    "max_result_rows": settings.OBSERVABILITY_LIST_MAX_RESULT_ROWS,
    "read_overflow_mode": "throw",
    "result_overflow_mode": "throw",
    "timeout_overflow_mode": "throw",
}
# The statements this view issues itself - count, evals, annotations, end
# users, page content and the unbounded fallback list - keep the single worker
# they always had; only the bounded selector's wide seeds gain workers. The
# recording gate's evidence read sends its own settings, never these.
SPAN_LIST_SINGLE_WORKER_READ_SETTINGS = {**SPAN_LIST_READ_SETTINGS, "max_threads": 1}


_SpanListPhase = Literal["page", "enrichment", "response"]
_SpanListReason = Literal[
    "deadline_before_page",
    "enrichment_deadline",
    "response_deadline",
    "clickhouse_unavailable",
    "clickhouse_shape",
    "strict_total_refused",
    "content_replay_incomplete",
    "postgres_read_unavailable",
    "bounded_statement_failed",
    "bounded_read_incomplete",
    "filter_unsupported",
    "skill_replay_too_large",
    "recording_verdict_unavailable",
    "unclassified",
]
_DEADLINE_REASON: dict[_SpanListPhase, _SpanListReason] = {
    "page": "deadline_before_page",
    "enrichment": "enrichment_deadline",
    "response": "response_deadline",
}


_ATTEMPT_FAILURE_REASON: dict[str, _SpanListReason] = {
    "read_deadline": _DEADLINE_REASON["page"],
    "clickhouse_shape": "clickhouse_shape",
    "clickhouse_unavailable": "clickhouse_unavailable",
}


def _stored_payload_bytes(
    payload_bytes: int, sent_sizes: dict[int, int], stored: set[int]
) -> int:
    """The share of the request payload that the stored spans take.

    ``sent_sizes`` holds the size of each span as sent, by its place in the
    request. The shares of all spans add up to the payload, so a request that
    is stored in parts, over several sends, is counted once in all.
    """
    total = sum(sent_sizes.values())
    if not total or len(stored) == len(sent_sizes):
        return payload_bytes
    return payload_bytes * sum(sent_sizes[index] for index in stored) // total


class _SpanListFailure(NamedTuple):
    reason: _SpanListReason
    ch_code: int | None = None
    exc_class: str | None = None

    @classmethod
    def from_read_error(cls, exc: Exception, phase: _SpanListPhase):
        # The query service normalizes driver timeouts with an explicit cause.
        # A bare request deadline, in contrast, failed a local admission check.
        reason = clickhouse_read_failure_reason(exc)
        if reason == "read_deadline":
            return cls(_DEADLINE_REASON[phase], exc_class=type(exc).__name__)
        cause = clickhouse_read_error_cause(exc)
        return cls(
            _ATTEMPT_FAILURE_REASON[reason],
            clickhouse_error_code(cause),
            type(cause).__name__,
        )

    @classmethod
    def from_failed_attempt(cls, attempt):
        if attempt is None:
            return cls("bounded_read_incomplete")
        # The selector classified the exception while its cause was still
        # attached, with the same rules as ``from_read_error``.
        reason = _ATTEMPT_FAILURE_REASON.get(attempt.failure_reason)
        if reason is not None:
            return cls(reason, attempt.ch_code, attempt.exc_class)
        return cls(
            "clickhouse_unavailable"
            if attempt.ch_code is not None
            else "bounded_statement_failed",
            attempt.ch_code,
            attempt.exc_class,
        )


def _log_span_list_unavailable(view, resource, scope_error):
    if scope_error is not None:
        phase = "scope"
        failure = _SpanListFailure(
            "deadline_before_page"
            if isinstance(scope_error, ReadDeadlineExceeded)
            else "postgres_read_unavailable",
            exc_class=type(scope_error).__name__,
        )
    else:
        phase = view._span_list_phase
        failure = view._span_list_failure
    # The logging processors otherwise merge tenant, principal and trace IDs
    # from middleware. Isolate this one event, not the request's read context.
    Context().run(
        logger.warning,
        "span_list_unavailable",
        route={"observe_spans": "observe", "prototype_spans": "prototype"}[resource],
        phase=phase,
        reason=failure.reason,
        ch_code=failure.ch_code,
        exc_class=failure.exc_class,
    )


def _span_filtered_page_depth_exceeded(
    filters: list[dict], page_number: int, page_size: int
) -> bool:
    """Preflight finite numbered-page work without reading ClickHouse."""

    if numbered_page_depth_exceeded(
        page_number=page_number,
        page_size=page_size,
    ):
        return True

    has_non_time_filter = any(
        isinstance(item, dict)
        and (item.get("column_id") or item.get("columnId"))
        not in {"created_at", "start_time"}
        for item in filters
    )
    return has_non_time_filter and bounded_numbered_page_depth_exceeded(
        page_number=page_number,
        page_size=page_size,
        classify_batch_size=settings.OBSERVABILITY_NAVIGATION_SCAN_PAGE_SIZE,
        seed_batch_size=settings.OBSERVABILITY_NAVIGATION_SCAN_PAGE_SIZE,
    )


SPAN_NAVIGATION_CANDIDATE_LIMIT = settings.OBSERVABILITY_NAVIGATION_CANDIDATE_LIMIT
SPAN_NAVIGATION_SCAN_PAGE_SIZE = settings.OBSERVABILITY_NAVIGATION_SCAN_PAGE_SIZE
SPAN_NAVIGATION_MAX_QUERIES = settings.OBSERVABILITY_NAVIGATION_MAX_QUERIES
SPAN_NAVIGATION_WALL_DEADLINE_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS


# A later export page answering with one of these statuses fails the export
# closed. Page 1 already validated the request shape and filters, so a later
# 400 can only mean the project left the caller's scope ("Project not found or
# access denied"), the continuation cursor no longer verifies for this scope
# (``cursor_mismatch`` and the other cursor errors), or the filter principal is
# gone. 401/403/404 are kept for any future authorization check on this path.
_SCOPE_FAILURES = frozenset(
    {
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
        status.HTTP_404_NOT_FOUND,
    }
)


class SpanNavigationReadUnavailable(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _span_page_identity_sets(
    rows: list[dict],
    *,
    default_project_id: str | None = None,
    builder: Any = None,
) -> tuple[
    list[tuple[Any, ...]],
    list[tuple[str, str]],
    dict[tuple[str, str], tuple[tuple[str, str, str], ...]],
]:
    """Build physical and external span keys without an identity downgrade.

    The third value maps each ``(trace_id, span_id)`` to every page copy that
    holds it. A replay or re-import writes the same ids into several projects,
    and an organization-scoped page lists each project's copy as its own row.
    """

    physical: list[tuple[Any, ...]] = []
    external: list[tuple[str, str]] = []
    app_identities_by_external: dict[
        tuple[str, str], tuple[tuple[str, str, str], ...]
    ] = {}
    for row in rows:
        project_id = str(row.get("project_id") or default_project_id or "")
        trace_id = str(row.get("trace_id") or "")
        span_id = str(row.get("id") or "")
        start_time = row.get("start_time")
        if not project_id or not trace_id or not span_id:
            continue
        if not row.get("project_id"):
            row["project_id"] = project_id
        external_key = (trace_id, span_id)
        app_key = (project_id, trace_id, span_id)
        copies = app_identities_by_external.get(external_key, ())
        if app_key not in copies:
            app_identities_by_external[external_key] = (*copies, app_key)
        external.append(external_key)
        if start_time is not None:
            if getattr(builder, "CONTENT_IDENTITY_FIELDS", None):
                identity = builder.bounded_filter_row_identity(row)
                row["_span_start_hour"] = identity[3]
                physical.append(identity)
            else:
                physical.append((project_id, trace_id, span_id, start_time))
    return (
        list(dict.fromkeys(physical)),
        list(dict.fromkeys(external)),
        app_identities_by_external,
    )


def _span_page_annotation_map(rows, label_types, app_identities_by_external):
    """Key page annotations by each copy's ``(project_id, trace_id, span_id)``.

    A score carrying ``tracer_project_id`` belongs to that project's copy only.
    Only legacy unstamped rows (empty ``tracer_project_id``) spread to every
    copy of their trace/span id, under the copy's own values.
    """
    from tracer.services.clickhouse.query_builders import SpanListQueryBuilder

    rows_by_project: dict[str, list[dict]] = {}
    for row in rows:
        project_id = str(row.get("tracer_project_id") or "")
        rows_by_project.setdefault(project_id, []).append(row)
    external_by_project = {
        project_id: SpanListQueryBuilder.pivot_annotation_results(
            project_rows, label_types, key_by_trace=True
        )
        for project_id, project_rows in rows_by_project.items()
    }
    # TODO: drop the unattributed spread once no unstamped span score shares
    # its trace/span id with another project's copy.
    unattributed = external_by_project.get("", {})
    annotation_map = {}
    for external_key, copies in app_identities_by_external.items():
        for app_identity in copies:
            values = {
                **unattributed.get(external_key, {}),
                **external_by_project.get(app_identity[0], {}).get(external_key, {}),
            }
            if values:
                annotation_map[app_identity] = values
    return annotation_map


def _merge_span_page_content(rows, content_rows, *, builder, keys) -> bool:
    """Validate the classified physical winner before attaching its content."""
    fields = getattr(builder, "CONTENT_IDENTITY_FIELDS", None)
    if fields:
        expected = {builder.bounded_filter_row_identity(row): row for row in rows}
        actual = {builder.bounded_filter_row_identity(row): row for row in content_rows}
        if (
            len(expected) != len(rows)
            or len(actual) != len(content_rows)
            or expected.keys() != actual.keys()
        ):
            return False
        for identity, row in expected.items():
            content = actual[identity]
            # Replacements can change the page order without changing the key.
            # Never decorate an old page row with a different latest winner.
            if row.get("start_time") != content.get("start_time") or (
                "_version" in row and row["_version"] != content.get("_version")
            ):
                return False
            row["_span_start_hour"] = content["_span_start_hour"] = identity[3]
    merge_content_rows(
        rows,
        content_rows,
        id_key=fields or ("project_id", "trace_id", "id", "start_time"),
        keys=keys,
    )
    return True


def _span_page_dedup_fields(rows, builder):
    fields = getattr(builder, "CONTENT_IDENTITY_FIELDS", None)
    if fields:
        for row in rows:
            row["_span_start_hour"] = builder.bounded_filter_row_identity(row)[3]
    return fields or ("project_id", "trace_id", "id")


def _span_identity_payload(row):
    """Preserve the physical discriminator and UInt64 winner across HTTP JSON."""
    return {
        "observation_type": row.get("observation_type"),
        "service_name": row.get("service_name"),
        # A JavaScript Number cannot represent every UInt64 exactly.
        "_version": str(row["_version"]) if row.get("_version") is not None else None,
    }


def _span_cursor_order_for_partial_page(
    *, rows: list[dict], bounded_page: Any, cursor_state: Any
) -> tuple[Any, ...]:
    """Return the exact row boundary or a progressed empty scan boundary."""

    def _row_order(row):
        if row.get("service_name") is not None:
            return (
                row.get("start_time"),
                *SpanListQueryBuilderV2.bounded_filter_row_order_token(row),
            )
        return (
            row.get("start_time"),
            str(row.get("id", "")),
            str(row.get("trace_id", "")),
            str(row.get("project_id", "")),
        )

    # There may be NO bounded page here. This route's cursor also serves an
    # unbounded lane, whose call site passes ``bounded_page=None`` with rows in
    # hand, so every read of it below is guarded: before the floor existed this
    # function asked for rows first and reached the page only as a last resort.
    if bounded_page is not None and bounded_page.has_more and rows:
        return _row_order(rows[-1])
    floor = (
        bounded_page.continuation_published_order_floor
        if bounded_page is not None
        else None
    )
    if floor is not None:
        return bounded_filter_floor_order(floor, lowest_components=5)
    if rows:
        return _row_order(rows[-1])
    if cursor_state is not None:
        return tuple(cursor_state.order)
    if bounded_page is None:
        raise ValueError("span cursor page has no row and no checkpoint")
    # A checkpoint the reader could not name in result order: the pre-floor
    # expression of the scan position, reached only on a first page with no
    # rows and a keyset whose token is not the one this list publishes.
    checkpoint_time = (
        bounded_page.continuation_before_start_time
        or bounded_page.continuation_slice_end
    )
    if checkpoint_time is None:
        raise ValueError("partial span page has no continuation checkpoint")
    token = bounded_page.continuation_before_id
    if isinstance(token, tuple) and len(token) in {3, 5}:
        return checkpoint_time, *(str(value) for value in token)
    return (checkpoint_time, *("\U0010ffff" for _ in range(5)))


class AddObservationSpanAnnotationsSerializer(serializers.Serializer):
    observation_span_id = serializers.CharField(required=False, allow_blank=True)
    trace_id = serializers.UUIDField(required=False)
    # Pins the span or trace id to the project it was opened from.
    project_id = serializers.UUIDField(required=False, allow_null=True)
    annotation_values = serializers.DictField(child=serializers.JSONField())
    notes = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        if not attrs.get("observation_span_id") and not attrs.get("trace_id"):
            raise serializers.ValidationError(
                "observation_span_id or trace_id is required."
            )
        return attrs


def _resolve_span_to_annotate(
    request,
    organization,
    *,
    observation_span_id: str | None,
    trace_id: Any,
    project_id: Any,
) -> Any:
    """The span ``add_annotations`` writes to: the Postgres row when there is
    one, else the collector span from ClickHouse (for a trace id, its root
    span), tenant-scoped and pinned to ``project_id`` when given."""
    from model_hub.utils.annotation_queue_helpers import resolve_source_object

    lookup: dict[str, Any] = {"id": observation_span_id}
    if not observation_span_id:
        lookup = {"trace_id": trace_id, "parent_span_id__isnull": True}
    if project_id:
        lookup["project_id"] = project_id
    try:
        return ObservationSpan.objects.using("default").get(
            _project_workspace_scope_q(request),
            project__organization=organization,
            **lookup,
        )
    except ObservationSpan.DoesNotExist:
        pass

    scope = {
        "organization": organization,
        "workspace": getattr(request, "workspace", None),
        "project_id": str(project_id) if project_id else None,
    }
    if observation_span_id:
        return resolve_source_object("observation_span", observation_span_id, **scope)
    trace_source = resolve_source_object("trace", str(trace_id), **scope)
    return getattr(trace_source, "root_span", None)


def _collector_span_project_version(request, organization, span) -> Any:
    """The run of a collector span, only within the caller's scope and the
    span's own project; ``None`` otherwise."""
    project_version_id = getattr(span, "project_version_id", None)
    if not project_version_id:
        return None
    return ProjectVersion.no_workspace_objects.filter(
        _project_workspace_scope_q(request),
        id=project_version_id,
        project_id=span.project_id,
        project__organization=organization,
    ).first()


def _validate_add_annotation_value(
    validate_fn, annotation_type, label_settings, given_value
):
    """Map the raw add_annotations value to typed fields and validate.

    Returns an error message string, or None if valid.
    """
    from model_hub.models.choices import AnnotationTypeChoices

    value = value_float = value_bool = value_str_list = None
    if annotation_type == AnnotationTypeChoices.TEXT.value:
        value = str(given_value) if given_value is not None else None
    elif annotation_type in [
        AnnotationTypeChoices.NUMERIC.value,
        AnnotationTypeChoices.STAR.value,
    ]:
        try:
            value_float = float(given_value)
        except (TypeError, ValueError):
            return f"Expected a numeric value, got: {given_value}"
    elif annotation_type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
        if isinstance(given_value, bool):
            value_bool = given_value
        elif isinstance(given_value, str):
            value_bool = given_value.lower() in ("up", "true", "1")
        else:
            return f"Expected a boolean value, got: {given_value}"
    elif annotation_type == AnnotationTypeChoices.CATEGORICAL.value:
        if isinstance(given_value, list):
            value_str_list = given_value
        elif isinstance(given_value, str):
            value_str_list = [v.strip() for v in given_value.split(",")]
        else:
            return f"Expected a list or string, got: {type(given_value).__name__}"
    else:
        value = str(given_value) if given_value is not None else None

    return validate_fn(
        label_type=annotation_type,
        label_settings=label_settings,
        value=value,
        value_float=value_float,
        value_bool=value_bool,
        value_str_list=value_str_list,
    )


def _to_score_value(annotation_type, given_value):
    """Convert AnnotateDrawer value format → Score.value JSON format."""
    if annotation_type in [
        AnnotationTypeChoices.STAR.value,
    ]:
        return {"rating": float(given_value)}
    elif annotation_type == AnnotationTypeChoices.NUMERIC.value:
        return {"value": float(given_value)}
    elif annotation_type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
        return {"value": str(given_value)}
    elif annotation_type == AnnotationTypeChoices.CATEGORICAL.value:
        return {
            "selected": given_value if isinstance(given_value, list) else [given_value]
        }
    else:
        # text and fallback
        return {"text": str(given_value)}


def _get_configured_output_type(custom_eval_config):
    """Get the configured output type from an eval's template config.

    Returns the output type string ("Pass/Fail", "score", "choices") or None
    if unavailable.
    """
    if (
        custom_eval_config
        and getattr(custom_eval_config, "eval_template", None)
        and custom_eval_config.eval_template
    ):
        eval_template_config = custom_eval_config.eval_template.config or {}
        return eval_template_config.get("output")
    return None


def _build_eval_metric_entry(
    output_float, output_bool, output_str_list, configured_output_type
):
    """Determine score and outputType based on eval template config.

    For Pass/Fail evals, prioritises output_bool over output_float so that
    stale float values (left behind by re-runs) don't mask the boolean result.

    Returns (score, output_type_str) or (None, None) when no score data exists.
    """
    # str_list can come from CH as a JSON string '[]' or from PG as a Python list
    parsed_str_list = None
    if output_str_list:
        if isinstance(output_str_list, list):
            parsed_str_list = output_str_list
        elif isinstance(output_str_list, str) and output_str_list.startswith("["):
            try:
                parsed_str_list = json.loads(output_str_list)
            except json.JSONDecodeError:
                pass

    # str_list always wins (choices type) - but only if it has data
    if parsed_str_list and len(parsed_str_list) > 0:
        return parsed_str_list, "str_list"

    # Config says Pass/Fail → prefer output_bool
    if configured_output_type == "Pass/Fail" and output_bool is not None:
        return (100.0 if output_bool else 0.0), "bool"

    # Float score (default path, or fallback for Pass/Fail when output_bool is absent)
    if output_float is not None:
        score = round(output_float * 100, 2)
        # If config says Pass/Fail but only float is stored (e.g. DeterministicEvaluator),
        # preserve the configured output type so the frontend renders Pass/Fail correctly.
        if configured_output_type == "Pass/Fail":
            return score, "Pass/Fail"
        return score, configured_output_type or "float"

    # Bool without Pass/Fail config
    if output_bool is not None:
        return (100.0 if output_bool else 0.0), "bool"

    return None, None


def _span_start_instant(start, end=None) -> datetime | None:
    """A posted span's start (else its end) as a zoned instant, for pricing it
    at that time. A time with no offset is UTC, as it is stored (TIME_ZONE is
    UTC); one that isn't a date and time is skipped, and with neither usable
    the span is priced at the clock. Validation of the fields is left as it
    is."""
    for value in (start, end):
        if isinstance(value, str):
            try:
                value = parse_datetime(value)
            except ValueError:
                continue
        if isinstance(value, datetime):
            if value.utcoffset() is None:
                return value.replace(tzinfo=UTC)
            return value
    return None


def _matches_resolved_project(span, project_id):
    if "project_id" not in span:
        return True
    try:
        return uuid.UUID(str(span["project_id"])) == project_id
    except ValueError:
        return False


def _same_pk(value, pk):
    if value is None:
        return False
    try:
        return uuid.UUID(str(value)) == uuid.UUID(str(pk))
    except ValueError:
        return str(value) == str(pk)


def _scoped_row(queryset: QuerySet[Any], value: Any) -> Any:
    """Return the row with primary key ``value`` in ``queryset``, or None."""
    try:
        return queryset.filter(pk=value).first()
    except (DjangoValidationError, TypeError, ValueError):
        return None


def _relation_id_key_error(
    model: Any,
    row: dict[str, Any],
    resolved: dict[str, Any],
    scoped: dict[str, QuerySet[Any]] | None = None,
) -> str | None:
    """Check ``<relation>_id`` keys in a row passed to ``model(**row)``.

    ``Model.__init__`` applies a leftover ``<relation>_id`` key after the
    related object, so the raw id would replace the object the view looked
    up. ``resolved`` maps relation names to those looked-up objects. A key
    that names the same row, or an empty key, is dropped from ``row``.

    ``scoped`` maps the other relation names to querysets already limited to
    the request organization (and project where the relation has one). A
    key for such a relation is looked up there: a row found replaces the key
    with the related object, and an id outside the queryset gives an error.
    Any other key gives an error message for the caller to return.
    """
    scoped = scoped or {}
    for field in model._meta.concrete_fields:
        if not field.is_relation or field.attname not in row:
            continue
        value = row[field.attname]
        related = resolved.get(field.name)
        if related is not None:
            if _same_pk(value, related.pk):
                row.pop(field.attname)
                continue
            return f"{field.attname} must match {field.name}"
        if value is None:
            row.pop(field.attname)
            continue
        queryset = scoped.get(field.name)
        if queryset is None:
            if field.name in resolved:
                return f"{field.attname} must match {field.name}"
            return f"{field.attname} is not accepted"
        found = _scoped_row(queryset, value)
        if found is None:
            return f"{field.attname} not found"
        row.pop(field.attname)
        row[field.name] = found
    return None


def _get_request_organization(request):
    from model_hub.utils.workspace_scope import request_organization

    return request_organization(request)


def _project_workspace_scope_q(request, project_prefix="project__"):
    organization = _get_request_organization(request)
    if organization is None:
        return no_rows_q()
    organization_field = f"{project_prefix}organization"
    scope = Q(**{organization_field: organization})

    workspace = getattr(request, "workspace", None)
    if not workspace:
        if withholds_workspace_rows(request):
            # A request that reads no workspace rows reads no project.
            return no_rows_q()
        # API-key and other non-workspace requests still belong to exactly one
        # organization, so the scope stays that organization rather than an
        # empty Q that would read every organization.
        return scope

    workspace_field = f"{project_prefix}workspace"
    organization_id = getattr(workspace, "organization_id", None) or getattr(
        organization, "id", None
    )

    if getattr(workspace, "is_default", False):
        scope &= (
            Q(**{workspace_field: workspace})
            | Q(
                **{
                    f"{workspace_field}__is_default": True,
                    f"{workspace_field}__organization_id": organization_id,
                }
            )
            | Q(
                **{
                    f"{workspace_field}__isnull": True,
                    f"{project_prefix}organization_id": organization_id,
                }
            )
        )
        return scope

    return scope & Q(**{workspace_field: workspace})


def _caller_projects(request) -> QuerySet[Project]:
    """The live projects the caller can write, read from the primary."""
    return (
        getattr(Project, "no_workspace_objects", Project.objects)
        .using("default")
        .filter(_project_workspace_scope_q(request, project_prefix=""), deleted=False)
    )


def _collector_span_project(
    request, span_id: str, requested_project_id: uuid.UUID | None = None
) -> Project | None:
    """The caller's project that holds ``span_id`` in ClickHouse, for a span with
    no Postgres row; ``None`` when no project the caller can write holds it.
    ``requested_project_id`` narrows the lookup to that project; without it, an
    id several projects hold raises ``TagProjectError``."""
    projects = _caller_projects(request)
    if requested_project_id is not None:
        projects = projects.filter(id=requested_project_id)
    project_id = span_project_in_scope(span_id, projects.values_list("id", flat=True))
    return projects.filter(id=project_id).first() if project_id else None


def _span_relation_scopes(request: Any, project: Project) -> dict[str, QuerySet[Any]]:
    """Querysets a bulk span row may name through a ``<relation>_id`` key.

    Each one is limited to the request organization and, where the related
    row belongs to a project, to the span's own project.
    """
    organization = _get_request_organization(request)
    workspace_scope = _project_workspace_scope_q(request)
    in_project = Q(project=project, project__organization=organization)
    return {
        "project_version": ProjectVersion.no_workspace_objects.filter(
            workspace_scope, in_project
        ),
        "custom_eval_config": CustomEvalConfig.no_workspace_objects.filter(
            workspace_scope, in_project
        ),
        "end_user": EndUser.no_workspace_objects.filter(
            workspace_scope, in_project, organization=organization
        ),
        "prompt_version": PromptVersion.no_workspace_objects.filter(
            original_template__organization=organization
        ),
        # Global system labels carry no organization and are shared by all.
        "prompt_label": PromptLabel.no_workspace_objects.filter(
            Q(organization=organization)
            | Q(organization__isnull=True, type=LabelTypeChoices.SYSTEM.value)
        ),
    }


# The bulk row fields that hold the span's attributes. Conversion stores the same
# attributes as a span's span_attributes and eval_attributes.
_BULK_ATTRIBUTE_FIELDS = ("span_attributes", "eval_attributes")


def _drop_bulk_skill_read_markers(rows: list[dict[str, Any]]) -> None:
    """Delete, in place, every skill-read marker the bulk rows were sent with.

    No adapter runs on this path, so a marker in a row's attributes was sent with
    it, for every project. Run before ``scrub_pii_in_span_rows``, which scrubs the
    attributes that remain, including native skill availability.
    """
    for row in rows:
        for field in _BULK_ATTRIBUTE_FIELDS:
            attributes = row.get(field)
            if isinstance(attributes, dict):
                drop_skill_read_markers(attributes)
            elif isinstance(attributes, str):
                # JSON text is decoded into the same stored attributes, so it
                # is cleaned too and kept as text.
                cleaned = drop_skill_read_markers_from_text(attributes)
                if cleaned is not None:
                    row[field] = cleaned


def _keep_generic_bulk_attributes(rows: list[dict[str, Any]]) -> None:
    """Keep, in place, only the generic attributes of the bulk rows.

    Attachment references live in the attachment control plane. Conversion takes
    their namespace out of a span's attributes; no conversion runs on this path,
    so the same rule is applied to each row here, for attributes sent as an
    object or as JSON text.
    """
    for row in rows:
        for field in _BULK_ATTRIBUTE_FIELDS:
            if row.get(field) is not None:
                row[field] = attributes_as_sent(row[field])


def allowed_root_spans_for_request(
    trace_ids: list[str],
    *,
    organization,
    project_scope_q,
    project_ids: list[str] | None = None,
) -> dict[str, str]:
    """Resolve ``{trace_id: root_span_id}`` for *trace_ids*, returning only traces
    whose owning project is org/workspace-accessible. Collector traces have no PG
    ``Trace`` row, so the project_id is learned from CH and re-checked against the
    PG ``Project`` authority. FAIL CLOSED: an untenanted / cross-org trace is dropped
    (no key) — same response shape as before.

    ``project_ids`` (optional) only prunes the CH scan; the PG re-check stays the
    tenant boundary, so it can narrow results but never widen them. Pass a
    superset of the traces' owning projects, else a valid root is silently dropped.
    """
    if not trace_ids:
        return {}

    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        roots = reader.root_ids_by_trace_ids(
            [str(tid) for tid in trace_ids], project_ids=project_ids
        )

    # Candidate project_ids from the lean root projection, to verify against PG.
    candidate_project_ids = {pid for _, pid in roots.values() if pid}
    if not candidate_project_ids:
        return {}

    allowed_project_ids = {
        str(pid)
        for pid in Project.objects.filter(
            project_scope_q,
            id__in=candidate_project_ids,
            organization=organization,
        ).values_list("id", flat=True)
    }
    if not allowed_project_ids:
        return {}

    return {
        tid: span_id
        for tid, (span_id, pid) in roots.items()
        if pid is not None and pid in allowed_project_ids
    }


def _feedback_span(request, span_id, config):
    """Legacy results live in Postgres. A collector result belongs to the
    task's project, which can differ from the config's authoring project."""
    from tracer.models.eval_task import EvalTask
    from tracer.services.clickhouse.v2.eval_loader import (
        eval_read_source,
        get_observation_span,
    )

    scope = _project_workspace_scope_q(request)
    try:
        return ObservationSpan.objects.get(
            scope, id=span_id, project_id=config.project_id
        )
    except ObservationSpan.DoesNotExist:
        pass

    task_ids = set(
        EvalLogger.objects.using("default")
        .filter(
            observation_span_id=span_id,
            custom_eval_config=config,
            eval_task_id__isnull=False,
        )
        .values_list("eval_task_id", flat=True)
    )
    tasks = dict(
        EvalTask.objects.using("default")
        .filter(
            scope,
            id__in=task_ids,
            project__deleted=False,
        )
        .values_list("id", "project_id")
    )
    if len(tasks) != len(task_ids) or len(set(tasks.values())) != 1:
        raise ObservationSpan.DoesNotExist
    project_id = next(iter(tasks.values()))
    with eval_read_source("clickhouse"):
        span = get_observation_span(span_id, project_id=str(project_id))
    if str(span.project_id) != str(project_id):
        raise ObservationSpan.DoesNotExist
    return span


class _RecalculateLeftNoResult(Exception):
    """A recalculate's recompute saved no live result.

    ``outcome`` says what happened to the previous result
    (``tracer.services.eval_tasks.recalculate``): ``RESTORED`` (live again),
    ``LEFT_RETIRED`` (the task was deleted or rerun meanwhile, the span,
    trace or eval was deleted, or a newer entry holds its slot) or
    ``HANDED_TO_TASK`` (the task's engine took the recompute over).
    """

    def __init__(self, outcome: str = RESTORED, *, detail: str | None = None):
        super().__init__()
        self.outcome = outcome
        self.detail = detail

    @property
    def message(self) -> str:
        base = _LEFT_NO_RESULT_MESSAGES[self.outcome]
        if not self.detail:
            return base
        if self.outcome == LEFT_RETIRED:
            return f"{base} {self.detail}"
        return self.detail


_LEFT_NO_RESULT_MESSAGES = {
    RESTORED: (
        "The evaluation could not be recalculated. The previous result is kept."
    ),
    LEFT_RETIRED: (
        "The evaluation could not be recalculated. Its task, span or eval "
        "changed while it ran, so the previous result was not kept."
    ),
    HANDED_TO_TASK: (
        "The evaluation task is evaluating this result again. It will be "
        "updated when the task's run finishes."
    ),
}


def _recompute_task_result(previous, entry, feedback_id, *, accepted=None):
    """Run a Recalculate on an eval-task result that ``begin_recalculation``
    started (Recalculate on an Observe result).

    The result is an entry of the task's engine: at most one live entry per
    (task, row, config), written by ``run_entry``. Only a finished result is
    recomputed; an unfinished one, or another Recalculate's replacement, was
    refused before this. In one transaction the previous result was retired,
    ``entry`` took its place for the same row and config, and the pair was
    recorded (``EvalRecalculation``), so the row never has two live results
    nor none, and a request that dies mid-eval is finished by the eval-task
    sweep. ``entry`` is now run synchronously through ``run_entry``, the same
    eval core the engine's workers use. Only a completed run keeps it.
    Otherwise (the eval errored or was skipped, or the run raised) the new
    entry is retired, the previous result is put back and
    ``_RecalculateLeftNoResult`` is raised, also when the run, or
    ``accepted`` (what the request records once the recalculation is under
    way, called first), raised (the exception is logged and chained). If
    something else retired the new
    entry meanwhile (the task was deleted, Delete & rerun), that retirement
    stands and the previous result stays retired too. If the task's engine
    took the new entry over (its reaper or a pause requeued it), it is left
    to the engine and the sweep.

    See ``tracer.services.eval_tasks.recalculate``.
    """
    from tracer.services.eval_tasks.run_entry import (
        run_entry,
        usage_limit_refusal_message,
    )

    try:
        if accepted is not None:
            accepted()
        status = run_entry(entry, feedback_id=feedback_id)
    except Exception as exc:
        logger.exception(
            "recalculate_task_result_run_raised",
            eval_logger_id=str(previous.pk),
            eval_task_id=str(previous.eval_task_id),
        )
        outcome = abandon_recalculation(
            entry, previous, left_as=EvalEntryStatus.RUNNING
        )
        # Say what became of the result, as for a run that did not complete.
        raise _RecalculateLeftNoResult(outcome) from exc
    if status != EvalEntryStatus.COMPLETED:
        logger.info(
            "recalculate_task_result_not_completed",
            eval_logger_id=str(previous.pk),
            eval_task_id=str(previous.eval_task_id),
            status=str(status),
        )
        usage_message: str | None = None
        if status == EvalEntryStatus.SKIPPED:
            skipped_reason = (
                EvalLogger.objects.using("default")
                .filter(pk=entry.pk)
                .values_list("skipped_reason", flat=True)
                .first()
            )
            usage_message = usage_limit_refusal_message(skipped_reason)
        outcome = abandon_recalculation(
            entry,
            previous,
            # The status this run's terminal write left; none when the entry
            # was taken from it ("reclaimed"). A retired ("deleted") one is
            # found retired whatever is passed.
            left_as=status
            if status in (EvalEntryStatus.ERRORED, EvalEntryStatus.SKIPPED)
            else (EvalEntryStatus.RUNNING if status == "deleted" else None),
        )
        raise _RecalculateLeftNoResult(
            outcome,
            detail=usage_message if outcome in (RESTORED, LEFT_RETIRED) else None,
        )
    keep_replacement(entry, previous)
    return True


def _record_action_type(feedback, action_type, extra_fields=()) -> None:
    feedback.action_type = action_type
    feedback.save(update_fields=["action_type", *extra_fields])


def _accepted(feedback, action_type, properties, extra_fields=()) -> None:
    """A Recalculate was accepted and its previous result retired: record
    the feedback's action and report the run as started."""
    _record_action_type(feedback, action_type, extra_fields)
    track_mixpanel_event(MixpanelEvents.EVAL_RUN_STARTED.value, properties)


class _SpanRecordingsUnavailable(Exception):
    """Raised when a span recording gate cannot reach a verdict."""


def _batch_trace_row_metadata(
    trace_keys: list[tuple[str, str]],
) -> dict[tuple[str, str], Any]:
    """Read Postgres trace-row metadata for the distinct (project_id, trace_id)
    keys of a page in one bounded query, matching ``trace_row_metadata``."""
    from django.db.utils import ProgrammingError

    from tracer.services.simulation_recordings import recording_lookups

    uuid_pairs: set[tuple[uuid.UUID, uuid.UUID]] = set()
    for project_id, trace_id in trace_keys:
        try:
            uuid_pairs.add((uuid.UUID(str(project_id)), uuid.UUID(str(trace_id))))
        except (TypeError, ValueError):
            continue
    if not uuid_pairs:
        return {}
    project_ids = {pair[0] for pair in uuid_pairs}
    trace_ids = {pair[1] for pair in uuid_pairs}
    rows = Trace.no_workspace_objects.filter(
        project_id__in=project_ids,
        id__in=trace_ids,
    ).values_list("project_id", "id", "metadata")
    with recording_lookups():
        try:
            result: dict[tuple[str, str], Any] = {}
            for project_uuid, trace_uuid, metadata in rows:
                if (project_uuid, trace_uuid) in uuid_pairs and metadata is not None:
                    result[(str(project_uuid), str(trace_uuid))] = metadata
            return result
        except ProgrammingError:
            return {}


_PG_TRACE_SPAN_MARKS_ROW_CAP = 5000


def _batch_pg_trace_span_marks(
    trace_keys: list[tuple[str, str]],
    *,
    row_cap: int | None = None,
) -> tuple[dict[tuple[str, str], list[dict[str, Any]]], frozenset[tuple[str, str]]]:
    """Read Postgres span attributes, metadata, and resource marks for the
    distinct (project_id, trace_id) keys in one bounded narrow-projection
    query so Postgres-only marked siblings withhold their whole trace.

    Returns the rows by trace, and the traces over the bound. Where the rows
    of the keys exceed ``row_cap`` together, the largest traces are left out,
    unread, until the rest fits: a caller serves those in strict mode, as
    ``read_trace_evidence`` serves a trace over its own bounds."""
    from django.db.utils import ProgrammingError

    from tracer.services.simulation_recordings import (
        recording_lookups,
        recording_resource_marks,
    )

    uuid_pairs: set[tuple[uuid.UUID, uuid.UUID]] = set()
    for project_id, trace_id in trace_keys:
        try:
            uuid_pairs.add((uuid.UUID(str(project_id)), uuid.UUID(str(trace_id))))
        except (TypeError, ValueError):
            continue
    if not uuid_pairs:
        return {}, frozenset()
    effective_cap = _PG_TRACE_SPAN_MARKS_ROW_CAP if row_cap is None else row_cap

    def spans_of(pairs):
        return ObservationSpan.no_workspace_objects.filter(
            project_id__in={pair[0] for pair in pairs},
            trace_id__in={pair[1] for pair in pairs},
        )

    def read(pairs):
        return list(
            spans_of(pairs).values_list(
                "project_id",
                "trace_id",
                "span_attributes",
                "metadata",
                "resource_attributes",
            )[: effective_cap + 1]
        )

    kept = uuid_pairs
    with recording_lookups():
        try:
            fetched = read(kept)
            if len(fetched) > effective_cap and len(uuid_pairs) > 1:
                sizes = {
                    (project_uuid, trace_uuid): rows
                    for project_uuid, trace_uuid, rows in spans_of(uuid_pairs)
                    .order_by()
                    .values_list("project_id", "trace_id")
                    .annotate(rows=Count("id"))
                }
                kept, total = set(), 0
                for pair in sorted(
                    uuid_pairs, key=lambda pair: (sizes.get(pair, 0), str(pair))
                ):
                    total += sizes.get(pair, 0)
                    if total > effective_cap:
                        break
                    kept.add(pair)
                fetched = read(kept) if kept else []
        except ProgrammingError:
            return {}, frozenset()
    if len(fetched) > effective_cap:
        kept, fetched = set(), []
    over_bound = frozenset(
        (str(project_uuid), str(trace_uuid))
        for project_uuid, trace_uuid in uuid_pairs - kept
    )
    if over_bound:
        logger.info("pg_trace_span_marks_set_aside", keys=len(over_bound))
    result: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for project_uuid, trace_uuid, span_attrs, meta, res_attrs in fetched:
        if (project_uuid, trace_uuid) not in kept:
            continue
        trace_key = (str(project_uuid), str(trace_uuid))
        result.setdefault(trace_key, []).append(
            {
                "span_attributes": span_attrs,
                "metadata": meta,
                "resource_marks": recording_resource_marks(res_attrs),
            }
        )
    return result, over_bound


def _overlay_saved_span_list_tags(
    rows: list[dict[str, Any]], *, analytics, project_id: str | None = None
) -> None:
    """Overlay saved span tags onto a page, preserving an explicit empty list."""

    if not rows or not saved_tags_enabled():
        return
    ids_by_project: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        span_id = row.get("id")
        row_project_id = row.get("project_id") or project_id
        if span_id and row_project_id:
            ids_by_project[str(row_project_id)].append(str(span_id))
    for row_project_id, span_ids in ids_by_project.items():
        saved = read_saved_tags(
            analytics=analytics,
            project_id=row_project_id,
            entity_type=ENTITY_SPAN,
            entity_ids=span_ids,
        )
        if not saved:
            continue
        for row in rows:
            if str(row.get("project_id") or project_id or "") != row_project_id:
                continue
            tags = saved.get(str(row.get("id")))
            if tags is not None:
                row["tags"] = tags


class ObservationSpanView(BaseModelViewSetMixin, ModelViewSet):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    serializer_class = ObservationSpanSerializer
    pagination_class = HeavyListPagination

    def get_queryset(self):
        observation_span_id = self.kwargs.get("pk")
        organization = _get_request_organization(self.request)
        if organization is None:
            return super().get_queryset().none()
        # Get base queryset with automatic filtering from mixin
        query_Set = super().get_queryset().filter(project__organization=organization)

        # Mutations must load the latest row, not overwrite it from a stale replica.
        if getattr(self, "action", None) in {"update", "partial_update", "destroy"}:
            query_Set = query_Set.using("default")

        if observation_span_id:
            return query_Set.filter(id=observation_span_id)

        project_id = self.request.query_params.get("project_id")
        project_version_id = self.request.query_params.get("project_version_id")
        trace_id = self.request.query_params.get("trace_id")
        page_number = self.request.query_params.get("page_number", 0)
        page_size = self.request.query_params.get("page_size", 30)

        if project_id:
            query_Set = query_Set.filter(project_id=project_id)

        if project_version_id:
            query_Set = query_Set.filter(project_version_id=project_version_id)

        if trace_id:
            query_Set = query_Set.filter(trace_id=trace_id)

        start = int(page_number) * int(page_size)
        end = start + int(page_size)

        return query_Set[start:end]

    @staticmethod
    def _to_iso(value):
        if not value:
            return None
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return str(value)

    def _span_queryset_postgres(self, request, project_id, project_version_id=None):
        qs = ObservationSpan.no_workspace_objects.filter(
            _project_workspace_scope_q(request),
            project_id=project_id,
            project__organization=_get_request_organization(request),
        )
        if project_version_id:
            qs = qs.filter(project_version_id=project_version_id)
        return qs.select_related("trace", "end_user").order_by(
            "-start_time", "-created_at"
        )

    def _span_row_from_postgres(self, span):
        end_user = getattr(span, "end_user", None)
        return {
            "span_id": span.id,
            "input": span.input,
            "output": span.output,
            "trace_id": str(span.trace_id),
            "created_at": self._to_iso(span.created_at),
            "node_type": span.observation_type,
            "span_name": span.name,
            "user_id": getattr(end_user, "user_id", None) if end_user else None,
            "user_id_type": (
                getattr(end_user, "user_id_type", None) if end_user else None
            ),
            "user_id_hash": (
                getattr(end_user, "user_id_hash", None) if end_user else None
            ),
            "start_time": self._to_iso(span.start_time),
            "status": span.status,
            "latency_ms": span.latency_ms,
            "total_tokens": span.total_tokens,
            "prompt_tokens": span.prompt_tokens,
            "completion_tokens": span.completion_tokens,
            "model": span.model,
            "provider": span.provider,
            "tags": parse_ingested_tags(span.tags),
            "cost": round(span.cost, 6) if span.cost is not None else None,
        }

    def _list_spans_postgres(
        self, request, project_id, validated_data, project_version_id=None
    ):
        qs = self._span_queryset_postgres(
            request, project_id, project_version_id=project_version_id
        )
        total_count = qs.count()
        page_number = validated_data.get("page_number", 0)
        page_size = validated_data.get("page_size", 30)
        start = page_number * page_size
        rows = [
            self._span_row_from_postgres(span) for span in qs[start : start + page_size]
        ]
        column_config = get_default_span_config(include_user_fields=True)
        return self._gm.success_response(
            {
                "metadata": {"total_rows": total_count},
                "table": rows,
                "config": column_config,
                "column_config": column_config,
            }
        )

    @staticmethod
    def _metric_field(metric_id):
        return {
            "latency": "latency_ms",
            "avg_latency": "latency_ms",
            "latency_ms": "latency_ms",
            "tokens": "total_tokens",
            "total_tokens": "total_tokens",
            "prompt_tokens": "prompt_tokens",
            "completion_tokens": "completion_tokens",
            "cost": "cost",
        }.get(metric_id, metric_id)

    def _system_metric_graph_postgres(
        self, request, project_id, filters, interval, metric_id
    ):
        field_name = self._metric_field(metric_id)
        rows = []
        for span in self._span_queryset_postgres(request, project_id):
            value = getattr(span, field_name, None)
            if value is None:
                continue
            rows.append(
                {
                    "timestamp": self._to_iso(span.start_time or span.created_at),
                    "value": float(value),
                }
            )
        return {"metric_name": metric_id, "data": rows}

    @validated_request(
        query_serializer=SpanReferenceQuerySerializer,
        serializer_context=lambda request: {"for_agent": for_agent(request)},
        responses={
            200: ObservationSpanDetailResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            409: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    def retrieve(self, request, *args, **kwargs):
        from tracer.services.clickhouse.v2.trace_detail_reads import (
            TraceDetailNotFound,
            TraceDetailReadUnavailable,
        )

        query = getattr(request, "validated_query_data", {}) or {}
        # The run parameters are not part of the selector: they only replace the
        # project set with a run's hidden project, never describe a span.
        selector = {k: v for k, v in query.items() if k not in RUN_SCOPE_KEYS}
        # ``project_id`` alone pins a bare span id to the project the span was
        # opened from; any other selector is a full physical reference. An agent
        # may add the trace alone, which the serializer refuses to anyone else.
        physical_reference = (
            selector if selector.keys() - {"project_id", "trace_id"} else None
        )
        pinned_project_id = None if physical_reference else selector.get("project_id")
        try:
            observation_span_id = kwargs.get("pk")
            organization = _get_request_organization(request)
            project_manager = getattr(Project, "no_workspace_objects", Project.objects)
            run_scope = None
            run_denied = False
            if any(query.get(key) is not None for key in RUN_SCOPE_KEYS):
                from tracer.services.simulation_project import (
                    run_read_denied,
                    run_scope_project_ids,
                    simulation_scope_for_run,
                )

                run_scope = simulation_scope_for_run(
                    request,
                    test_execution_id=query.get("test_execution_id"),
                    call_execution_id=query.get("call_execution_id"),
                )
                # A run the caller may not read opens no project at all.
                run_denied = run_scope is None and run_read_denied(
                    request,
                    test_execution_id=query.get("test_execution_id"),
                    call_execution_id=query.get("call_execution_id"),
                )
            if physical_reference:
                # Explicit identity is authority-scoped before a CH service is
                # constructed. Never widen a denied selector to bare-ID lookup.
                # With a run, the only project that opens is the run's hidden one.
                if run_denied:
                    allowed = False
                elif run_scope is not None:
                    allowed = str(physical_reference["project_id"]) == str(run_scope.id)
                else:
                    allowed = project_manager.filter(
                        _project_workspace_scope_q(request, project_prefix=""),
                        organization=organization,
                        deleted=False,
                        id=physical_reference["project_id"],
                    ).exists()
                if not allowed:
                    raise PhysicalSpanDetailError("span_reference_not_found")
                return self._retrieve_clickhouse(
                    request,
                    observation_span_id,
                    V2AnalyticsQueryService(),
                    authorized_project_ids=[str(physical_reference["project_id"])],
                    physical_reference=physical_reference,
                )
            if run_denied:
                authorized_project_ids = []
            elif run_scope is not None:
                authorized_project_ids = run_scope_project_ids(
                    run_scope, pinned_project_id
                )
            else:
                project_scope = project_manager.filter(
                    _project_workspace_scope_q(request, project_prefix=""),
                    organization=organization,
                    deleted=False,
                )
                if pinned_project_id:
                    # Outside the caller's scope this resolves like a missing span.
                    project_scope = project_scope.filter(id=pinned_project_id)
                authorized_project_ids = [
                    str(project_id)
                    for project_id in project_scope.values_list("id", flat=True)[:4097]
                ]
                if len(authorized_project_ids) > 4096:
                    raise TraceDetailReadUnavailable("project_scope_too_large")

            # Direct-write CH25 is the sole span source.  The project dimension
            # above is the tenant authority; no PG ObservationSpan existence
            # check or span-attribute fallback is valid after cutover.
            analytics = V2AnalyticsQueryService()
            return self._retrieve_clickhouse(
                request,
                observation_span_id,
                analytics,
                authorized_project_ids=authorized_project_ids,
                trace_id=selector.get("trace_id"),
            )
        except PhysicalSpanDetailError as exc:
            error_status, message = {
                "span_reference_not_found": (
                    404,
                    "The selected span is unavailable or no longer exists.",
                ),
                "span_reference_changed": (
                    409,
                    "The selected span changed. Refresh the list and retry.",
                ),
                "span_reference_unavailable": (
                    503,
                    "The selected span could not be verified. Please retry.",
                ),
            }[exc.code]
            return self._gm.custom_error_response(error_status, message, code=exc.code)
        except TraceDetailNotFound:
            return self._gm.not_found(
                "No span with this ID"
                + (" in this trace" if selector.get("trace_id") else "")
                + ". get_trace and list_spans give the IDs; with the first characters "
                "only, filter list_spans on span_id, starts_with."
                if for_agent(request)
                else get_error_message("OBSERVATION_SPAN_NOT_FOUND")
            )
        except TraceDetailReadUnavailable as exc:
            logger.warning(
                "span_detail_bounded_read_incomplete",
                span_id=str(kwargs.get("pk") or ""),
                error_code=exc.code,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                (
                    # The span cap is fixed, so a retry can never open this span.
                    SPAN_DETAIL_TRACE_LIMIT_MESSAGE
                    if exc.code == "span_limit_exceeded"
                    else "Span details are temporarily unavailable. Please retry."
                ),
                code="service_unavailable",
            )
        except RecordingLookupUnavailable as exc:
            # The recording verdict of the span was not reached: the span is
            # unavailable, not served without it.
            logger.warning(
                "span_detail_recordings_unavailable",
                span_id=str(kwargs.get("pk") or ""),
                error_type=type(exc.__cause__ or exc).__name__,
            )
            if physical_reference:
                return self._gm.custom_error_response(
                    503,
                    "The selected span could not be verified. Please retry.",
                    code="span_reference_unavailable",
                )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Span details are temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as exc:
            logger.exception(
                "span_detail_request_failed",
                span_id=str(kwargs.get("pk") or ""),
                outcome="server_error",
                error_type=type(exc).__name__,
            )
            if physical_reference:
                return self._gm.custom_error_response(
                    503,
                    "The selected span could not be verified. Please retry.",
                    code="span_reference_unavailable",
                )
            return self._gm.internal_server_error_response(
                "Span details could not be loaded"
            )

    def _span_of_a_long_trace(
        self, request, span_id, analytics, *, project_ids, trace_id
    ):
        """One span of a trace with more spans than the detail read opens.

        An agent only has the span ID, so the full reference that the web app
        sends is looked up here, inside the caller's projects. The read by
        reference then opens the span alone.
        """
        from tracer.services.clickhouse.v2.trace_detail_reads import (
            TraceDetailNotFound,
        )

        rows = analytics.execute_ch_query(
            f"""
            SELECT toString(project_id) AS reference_project_id, trace_id,
                   observation_type, service_name,
                   argMax(start_time, _version) AS latest_start_time,
                   toString(max(_version)) AS latest_version
            FROM spans
            PREWHERE project_id IN %(project_ids)s AND id = %(span_id)s
              {"AND trace_id = %(trace_id)s" if trace_id else ""}
            GROUP BY project_id, trace_id, observation_type, service_name,
                     toStartOfHour(start_time)
            HAVING argMax(is_deleted, _version) = 0
            ORDER BY max(_version) DESC, reference_project_id DESC, trace_id DESC
            LIMIT 1
            """,  # noqa: S608 - Only a fixed condition is interpolated.
            {
                "project_ids": tuple(project_ids),
                "span_id": span_id,
                "trace_id": trace_id,
            },
            timeout_ms=5_000,
            settings=application_read_settings({"max_threads": 1}),
        ).data
        if not rows:
            raise TraceDetailNotFound
        row = rows[0]
        start = row["latest_start_time"]
        start = start.replace(tzinfo=UTC) if start.tzinfo is None else start
        return self._retrieve_clickhouse(
            request,
            span_id,
            analytics,
            authorized_project_ids=[row["reference_project_id"]],
            physical_reference={
                "project_id": row["reference_project_id"],
                "trace_id": row["trace_id"],
                "observation_type": row["observation_type"],
                "service_name": row["service_name"],
                "start_hour": start.replace(minute=0, second=0, microsecond=0),
                "expected_start_time": start,
                "expected_version": row["latest_version"],
            },
        )

    def _retrieve_clickhouse(
        self,
        request,
        observation_span_id,
        analytics,
        *,
        authorized_project_ids,
        physical_reference=None,
        trace_id=None,
    ):
        """Retrieve span detail from ClickHouse with eval metrics."""
        from tracer.constants.provider_logos import PROVIDER_LOGOS
        from tracer.services.clickhouse.v2.trace_detail_reads import (
            TRACE_DETAIL_DEADLINE_MS,
            TraceDetailNotFound,
            TraceDetailReadUnavailable,
            read_span_detail,
            read_trace_detail,
        )

        # The recording evidence read below, and its candidate probe, run
        # under what is left of the detail's wall, as the trace detail's do.
        read_deadline = ReadDeadline.start(TRACE_DETAIL_DEADLINE_MS)
        agent = for_agent(request)
        config_by_id = {}

        def _resolve_eval_config_ids(project_id):
            configs = list(
                CustomEvalConfig.no_workspace_objects.filter(
                    NOT_A_RESCORE_COPY,
                    project_id=project_id,
                    project__organization=_get_request_organization(request),
                    deleted=False,
                ).select_related("eval_template")[:4097]
            )
            if len(configs) > 4096:
                from tracer.services.clickhouse.v2.trace_detail_reads import (
                    TraceDetailReadUnavailable,
                )

                raise TraceDetailReadUnavailable("eval_config_scope_too_large")
            config_by_id.update({str(config.id): config for config in configs})
            return tuple(config_by_id)

        if physical_reference is not None:
            row = read_physical_span_detail(
                analytics=analytics,
                span_id=str(observation_span_id),
                reference=physical_reference,
                authorized_project_id=authorized_project_ids[0],
            )
        else:
            # This endpoint renders span fields and eval metrics only. Avoid an
            # unrelated score-table read that adds latency and can make an
            # otherwise valid span detail unavailable.
            trace_id = canonical_trace_id(trace_id) if trace_id else None
            try:
                if trace_id:
                    # The caller says which trace: two can hold the same span id.
                    detail_read = read_trace_detail(
                        analytics=analytics,
                        project_ids=list(authorized_project_ids),
                        trace_id=trace_id,
                        eval_config_ids_resolver=_resolve_eval_config_ids,
                        include_annotations=False,
                    )
                else:
                    detail_read = read_span_detail(
                        analytics=analytics,
                        project_ids=list(authorized_project_ids),
                        span_id=str(observation_span_id),
                        eval_config_ids_resolver=_resolve_eval_config_ids,
                        include_annotations=False,
                    )
            except TraceDetailReadUnavailable as exc:
                if not agent or exc.code != "span_limit_exceeded":
                    raise
                # get_trace opens such a trace and names its failed spans.
                return self._span_of_a_long_trace(
                    request,
                    str(observation_span_id),
                    analytics,
                    project_ids=authorized_project_ids,
                    trace_id=trace_id,
                )
            matching_rows = [
                candidate
                for candidate in detail_read.spans
                if str(candidate.get("id") or "") == str(observation_span_id)
            ]
            if trace_id and not matching_rows:
                raise TraceDetailNotFound
            if len(matching_rows) != 1:
                from tracer.services.clickhouse.v2.trace_detail_reads import (
                    TraceDetailReadUnavailable,
                )

                raise TraceDetailReadUnavailable("ambiguous_span_identity")
            row = matching_rows[0]
        provider = row.get("provider")

        # Parse JSON string fields from CH (stored as String columns)
        import json as _json

        def _parse_json(val, default=None):
            """Safely parse a JSON string; return default if not a string or invalid."""
            if default is None:
                default = {}
            if not val or not isinstance(val, str):
                return val if val is not None else default
            try:
                return _json.loads(val)
            except (ValueError, TypeError):
                return default

        # Build span_attributes from the raw JSON string or decomposed maps
        span_attrs_raw = row.get("span_attributes") or "{}"
        try:
            span_attrs = (
                _json.loads(span_attrs_raw)
                if isinstance(span_attrs_raw, str)
                else span_attrs_raw
            )
        except (ValueError, TypeError):
            span_attrs = {}
        if not isinstance(span_attrs, dict):
            span_attrs = {}
        # Direct writes split scalar values into typed Maps and structured
        # overflow into span_attributes. Always union all sources; overflow
        # keeps precedence when a malformed producer duplicates a key.
        for k, v in (row.get("attrs_string") or {}).items():
            span_attrs.setdefault(k, v)
        for k, v in (row.get("attrs_number") or {}).items():
            span_attrs.setdefault(k, v)
        for k, v in (row.get("attrs_bool") or {}).items():
            span_attrs.setdefault(k, bool(v))
        # Build metadata from CH JSON column
        metadata = nonspan_attributes(row.get("metadata_json"))

        # The cost column stores zero for a span with no known price. Serve
        # null for it, by the rule the trace detail applies to its spans.
        cost = row.get("cost")
        if (
            span_attrs.get("fi.cost.kind") == "unknown"
            and span_attrs.get("fi.usage.contribution") != "none"
        ):
            cost = None

        observation_span = {
            "id": str(row["id"]),
            "project": str(row["project_id"]),
            "project_version": (
                str(row["project_version_id"])
                if row.get("project_version_id")
                else None
            ),
            "trace": str(row["trace_id"]),
            "parent_span_id": (
                str(row["parent_span_id"]) if row.get("parent_span_id") else None
            ),
            "name": row.get("name"),
            "observation_type": row.get("observation_type"),
            "start_time": row.get("start_time"),
            "end_time": row.get("end_time"),
            "input": parse_span_content(row.get("input")),
            "output": parse_span_content(row.get("output")),
            "model": row.get("model"),
            "model_parameters": _parse_json(row.get("model_parameters")),
            "latency_ms": row.get("latency_ms"),
            "org_id": None,
            "org_user_id": None,
            "prompt_tokens": row.get("prompt_tokens"),
            "completion_tokens": row.get("completion_tokens"),
            "total_tokens": row.get("total_tokens"),
            "response_time": None,
            "eval_id": None,
            "cost": round(cost, 6) if cost and cost > 0 else cost,
            "status": row.get("status"),
            "status_message": row.get("status_message"),
            "tags": _parse_json(row.get("tags"), default=[]),
            "metadata": metadata,
            "span_events": stored_events(row.get("span_events")),
            "provider": provider,
            "provider_logo": PROVIDER_LOGOS.get(provider.lower()) if provider else None,
            "span_attributes": stored_file_attributes(span_attrs, ch_numbers=True),
            "custom_eval_config": (
                str(row["custom_eval_config_id"])
                if row.get("custom_eval_config_id")
                and str(row["custom_eval_config_id"]) in config_by_id
                else None
            ),
            "eval_status": None,
            "prompt_version": None,
        }

        if physical_reference is not None:
            from tracer.services.clickhouse.v2.span_reader import merge_span_attributes

            observation_span.update(
                project_id=str(row["project_id"]),
                trace_id=str(row["trace_id"]),
                span_id=str(row["id"]),
                start_hour=row["start_hour"]
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z"),
                start_time=row["start_time"]
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z"),
                service_name=row["service_name"],
                _version=row["_version"],
                resource_attributes=nonspan_attributes(row.get("resource_attrs")),
                span_attributes=merge_span_attributes(
                    row.get("attrs_string"),
                    row.get("attrs_number"),
                    row.get("attrs_bool"),
                    row.get("span_attributes"),
                ),
                # This payload is also an eval context, not a rounded display.
                # An agent gets no cost for a span without a known price, as in get_trace.
                cost=None if agent and cost is None else row.get("cost"),
                # Preserve None when input/output is absent on an eval context.
                input=(
                    observation_span["input"] if row.get("input") is not None else None
                ),
                output=(
                    observation_span["output"]
                    if row.get("output") is not None
                    else None
                ),
            )
            # Share the existing eval context/voice transformation using only
            # the verified winner. Never resolve a bare span/trace ID here.
            span_context = build_span_context(SimpleNamespace(**observation_span))
            # Keep the GET's canonical UTC timestamp serialization; the shared
            # template helper historically stringifies datetimes with str().
            span_context.pop("start_time")
            span_context.pop("end_time")
            observation_span.update(span_context)
            # A span is served without recordings where it, any other span
            # of its trace, or the metadata of its trace's Postgres trace
            # row is linked to a simulation call whose run keeps no
            # recordings, as the trace detail serves it. Its trace is decided
            # by every physical row of it (the evidence read), where the span
            # names a call or a simulation mark, the organization has any
            # simulation call, or one bounded probe finds a row of the trace
            # with a resource mark path, under what is left of the detail's
            # wall; a trace the read serves in strict mode is served with no
            # URL at all, and a probe or read that fails or finds no row of
            # the trace leaves the span unavailable.
            organization = _get_request_organization(request)
            memo: dict = {}
            try:
                trace_evidence = trace_spans_for_run(
                    row["trace_id"],
                    row["project_id"],
                    organization,
                    span=observation_span,
                    memo=memo,
                    deadline=read_deadline,
                )
            except TraceSpansUnavailable:
                raise PhysicalSpanDetailError("span_reference_unavailable") from None
            observation_span = span_for_run(
                observation_span,
                organization,
                memo,
                trace_spans=trace_evidence,
                trace_metadata=trace_row_metadata(row["trace_id"], row["project_id"]),
                span_resource=recording_resource_marks(
                    observation_span.get("resource_attributes")
                ),
            )
            result = {
                "observation_span": observation_span,
                "evals_metrics": None,
                "enrichment": {
                    "evals": {
                        "status": "unverified",
                        "complete": False,
                        "reason": "full_physical_identity_not_supported",
                    },
                },
            }
            return self._gm.success_response(compact_span(result) if agent else result)

        # Handle prompt version name (from PG, small config table)
        if observation_span["prompt_version"]:
            try:
                prompt_version = PromptVersion.objects.get(
                    id=observation_span["prompt_version"],
                    original_template__organization=_get_request_organization(request),
                )
                observation_span["prompt_template_id"] = str(
                    prompt_version.original_template.id
                )
                observation_span["prompt_name"] = (
                    str(prompt_version.original_template.name)
                    + " - "
                    + str(prompt_version.template_version)
                )
            except PromptVersion.DoesNotExist:
                observation_span["prompt_version"] = None

        children_span_ids = [str(candidate["id"]) for candidate in detail_read.spans]

        # Fetch eval metrics from CH
        evals_metrics = {}
        if children_span_ids:
            eval_rows = list(detail_read.evals)

            # Get config names from PG (small config table)
            config_ids = list(
                {
                    str(r.get("eval_config_id") or r.get("config_id"))
                    for r in eval_rows
                    if r.get("eval_config_id") or r.get("config_id")
                }
            )
            config_name_map = {}
            config_output_type_map = {}
            if config_ids:
                configs = [
                    config_by_id[config_id]
                    for config_id in config_ids
                    if config_id in config_by_id
                ]
                for c in configs:
                    config_name_map[str(c.id)] = c.name
                    config_output_type_map[str(c.id)] = _get_configured_output_type(c)

            # Keys with a completed score or an error — a terminal result always
            # wins over a non-terminal/skipped marker regardless of CH row order.
            terminal_keys: set[str] = set()

            for eval_row in latest_row_per_eval(eval_rows):
                config_id = str(
                    eval_row.get("eval_config_id") or eval_row.get("config_id") or ""
                )
                span_id = eval_row.get("span_id")
                config_name = config_name_map.get(
                    config_id, eval_row.get("eval_type_id", "score")
                )
                if not config_name:
                    config_name = "score"

                name_suffix = (
                    f" ( child span - {span_id} )"
                    if span_id != str(observation_span_id)
                    else ""
                )

                key = f"{config_id}**{span_id}"

                _row_status = (eval_row.get("status") or "").lower()
                if (
                    eval_row.get("error")
                    or eval_row.get("output_str") == "ERROR"
                    or _row_status == "errored"
                ):
                    evals_metrics[key] = {
                        "score": None,
                        "name": f"{config_name}{name_suffix}",
                        "explanation": eval_row.get("error_message"),
                        "error": True,
                    }
                    terminal_keys.add(key)
                    continue

                # A non-terminal lifecycle status wins over the output columns:
                # the CH mirror stores 0 for a NULL bool, so a queued/running/
                # skipped row can carry stale output that would otherwise be
                # rendered as a real score. Surface the status marker instead
                # (a completed row for the same key still overrides it below).
                status = (eval_row.get("status") or "").lower()
                if status in NON_TERMINAL_STATUS_RANK:
                    if key not in terminal_keys:
                        existing = evals_metrics.get(key)
                        if not (
                            existing
                            and NON_TERMINAL_STATUS_RANK.get(existing.get("status"), 0)
                            >= NON_TERMINAL_STATUS_RANK[status]
                        ):
                            entry = {
                                "score": None,
                                "name": f"{config_name}{name_suffix}",
                                "explanation": eval_row.get("eval_explanation"),
                                "status": status,
                            }
                            if status == "skipped" and eval_row.get("skipped_reason"):
                                entry["skipped_reason"] = eval_row.get("skipped_reason")
                                if not entry["explanation"]:
                                    entry["explanation"] = eval_row.get(
                                        "skipped_reason"
                                    )
                            evals_metrics[key] = entry
                    continue

                configured_output_type = config_output_type_map.get(config_id)
                score, output_type = _build_eval_metric_entry(
                    eval_row.get("output_float"),
                    eval_row.get("output_bool"),
                    eval_row.get("output_str_list"),
                    configured_output_type,
                )
                if score is not None or output_type is not None:
                    evals_metrics[key] = {
                        "score": score,
                        "name": f"{config_name}{name_suffix}",
                        "explanation": eval_row.get("eval_explanation"),
                        "output_type": output_type,
                    }
                    terminal_keys.add(key)

        # A span is served without recordings where it, any other span of
        # its trace, or the metadata of its trace's Postgres trace row is
        # linked to a simulation call whose run keeps no recordings, as the
        # trace detail serves it: the detail read holds the whole trace. Its
        # eval metrics are then served as the trace detail serves its eval
        # scores: with no URL at all, so every recording of the trace and of
        # the withheld calls is cut out of their text where it is quoted, as
        # is every other URL.
        from model_hub.utils.eval_playground_span_context import (
            TraceSpanEvidence,
            _span_gate,
        )
        from simulate.utils.recording_visibility import recording_urls_in, without_urls
        from tracer.services import simulation_recordings
        from tracer.services.clickhouse.v2.query_builders.trace_detail import (
            _without_quoted_recordings,
        )
        from tracer.services.clickhouse.v2.span_reader import merge_span_attributes

        organization = _get_request_organization(request)
        recording_memo: dict = {}
        # Span id -> the mark and run fields of its resource attributes (only
        # spans that hold any); a stand-in read holding none reads empty.
        resource_marks = getattr(detail_read, "resource_json_by_span", None) or {}
        trace_spans = [
            {
                "span_attributes": merge_span_attributes(
                    candidate.get("attrs_string"),
                    candidate.get("attrs_number"),
                    candidate.get("attrs_bool"),
                    candidate.get("span_attributes"),
                ),
                "metadata": candidate.get("metadata_json"),
                # Gate input only: the marks held in the span's resource
                # attributes, never served.
                "resource_marks": resource_marks.get(str(candidate.get("id"))),
            }
            for candidate in detail_read.spans
        ]
        trace_metadata = trace_row_metadata(row["trace_id"], row["project_id"])
        span_resource = resource_marks.get(str(row["id"]))
        # A deleted or superseded stored row of the trace is not served, yet
        # the recording verdict of the trace detail and the lists reads every
        # stored row: read their evidence, not their content, as the trace
        # detail does, where the rows served, the organization or one probe
        # of every stored row start the read (the same gate as the trace
        # detail and the voice call detail, ``read_detail_trace_evidence``;
        # its probe is sent through this detail's ``analytics``). A read or a
        # probe that fails leaves the span unavailable.
        gate_rows = [
            (
                observation_span.get("span_attributes"),
                observation_span.get("metadata"),
                span_resource,
            ),
            *(
                (other["span_attributes"], other["metadata"], other["resource_marks"])
                for other in trace_spans
            ),
        ]
        if trace_metadata is not None:
            # One more row with no attributes, as the gate below reads it.
            gate_rows.append(({}, trace_metadata, None))
        detail_evidence = simulation_recordings.read_detail_trace_evidence(
            organization,
            gate_rows,
            row["project_id"],
            row["trace_id"],
            # A detail read that does not say whether every stored row was
            # served is treated as one that left some unserved.
            unserved_rows=(
                not hasattr(detail_read, "has_unserved_span_rows")
                or bool(detail_read.has_unserved_span_rows)
            ),
            deadline=read_deadline,
            analytics=analytics,
            memo=recording_memo,
        )
        span_evidence = TraceSpanEvidence(
            elements=detail_evidence.elements, strict=detail_evidence.strict
        )
        # Where the evidence read serves the trace in strict mode, or the
        # organization is unknown and a stored row names anything, the span is
        # served with no URL at all, as ``span_for_run`` serves it.
        strict_mode = span_evidence.strict or (
            organization is None and bool(span_evidence.elements)
        )
        recording_gate = _span_gate(
            observation_span,
            organization,
            recording_memo,
            trace_spans,
            trace_metadata,
            span_evidence=span_evidence.elements,
            span_resource=span_resource,
        )
        if strict_mode or recording_gate.withholds_any:
            urls = (
                (set() if strict_mode else set(recording_gate.call_urls()))
                | recording_urls_in(observation_span)
                | recording_urls_in(evals_metrics)
                | recording_urls_in(trace_metadata)
            )
            for other in trace_spans:
                urls |= recording_urls_in(other["span_attributes"])
                urls |= recording_urls_in(other["metadata"])
            evals_metrics = without_urls(evals_metrics)
            evals_metrics = _without_quoted_recordings(evals_metrics, frozenset(urls))
            # The span itself as ``span_for_run`` serves it; the memo answers
            # its gate, so nothing is asked again.
            observation_span = span_for_run(
                observation_span,
                organization,
                recording_memo,
                trace_spans=trace_spans,
                trace_metadata=trace_metadata,
                span_resource=span_resource,
                span_evidence=span_evidence,
            )
        result = {"observation_span": observation_span, "evals_metrics": evals_metrics}
        return self._gm.success_response(compact_span(result) if agent else result)

    @swagger_auto_schema(
        responses={
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"])
    def retrieve_loading(self, request, *args, **kwargs):
        # CH25-TODO: this endpoint serves "still computing" placeholders
        # for evals not yet completed. It walks project_version.eval_tags
        # (PG only) and inner-loops EvalLogger lookups by (span FK, config
        # FK), which are both PG primary keys. Leaving PG-resident until
        # EvalLogger lives in CH as well — at that point the inner loop
        # becomes a single CH eval-lookup keyed by (span_id, config_id).
        try:
            observation_span_id = request.query_params.get("observation_span_id")
            if not observation_span_id:
                return self._gm.bad_request("observation_span_id is required")

            try:
                observation_span_obj = ObservationSpan.objects.get(
                    _project_workspace_scope_q(request),
                    id=observation_span_id,
                    project__organization=_get_request_organization(request),
                )
            except ObservationSpan.DoesNotExist:
                logger.warning(
                    "observation_span_loading_not_found",
                    observation_span_id=str(observation_span_id),
                )
                return self._gm.not_found(
                    get_error_message("OBSERVATION_SPAN_NOT_FOUND")
                )

            serializer = self.get_serializer(observation_span_obj)
            observation_span = serializer.data

            # Get project version and eval_tags
            project_version = observation_span_obj.project_version
            if not project_version:
                return self._gm.bad_request(
                    "Project version not found for this observation span"
                )

            eval_tags = project_version.eval_tags or []

            # Fetch all children span IDs
            children_span_ids = fetch_children_span_ids(observation_span_obj)
            children_span_ids.append(observation_span["id"])

            # Prepare eval metrics dictionary
            evals_metrics = {}

            # Get all relevant observation spans
            observation_spans = ObservationSpan.objects.filter(id__in=children_span_ids)
            observation_spans = observation_spans.filter(
                _project_workspace_scope_q(request),
                project__organization=_get_request_organization(request),
            )
            # Build the mapping and the id set from the same tags, so every
            # config loaded below has a span type to compare against.
            span_type_tags = span_type_eval_tags(eval_tags)

            eval_config_mapping = {
                str(eval_tag["custom_eval_config_id"]): eval_tag["value"]
                for eval_tag in span_type_tags
            }

            custom_eval_config_ids = {
                eval_tag["custom_eval_config_id"] for eval_tag in span_type_tags
            }
            custom_eval_configs = CustomEvalConfig.objects.filter(
                _project_workspace_scope_q(request),
                id__in=custom_eval_config_ids,
                deleted=False,
            ).select_related("eval_template")
            name_suffix = ""

            for custom_eval_config in custom_eval_configs:
                for span in observation_spans:
                    if (
                        span.observation_type
                        != eval_config_mapping.get(str(custom_eval_config.id)).lower()
                    ):
                        continue

                    eval_logger = EvalLogger.objects.filter(
                        observation_span=span, custom_eval_config=custom_eval_config
                    ).first()

                    config_name = custom_eval_config.name

                    name_suffix = (
                        f" ( child span - {span.id} )"
                        if str(span.id) != str(observation_span_id)
                        else ""
                    )

                    if not eval_logger:
                        key = f"{custom_eval_config.id}**{span.id}"
                        evals_metrics[key] = {
                            "score": None,
                            "name": f"{config_name}{name_suffix}",
                            "explanation": None,
                            "loading": True,
                        }
                        continue

                    # Handle error case
                    if eval_logger.error or eval_logger.output_str == "ERROR":
                        key = f"{custom_eval_config.id}**{span.id}"
                        evals_metrics[key] = {
                            "score": None,
                            "name": f"{config_name}{name_suffix}",
                            "explanation": eval_logger.error_message,
                            "error": True,
                        }

                    else:
                        configured_output_type = _get_configured_output_type(
                            custom_eval_config
                        )
                        score, output_type = _build_eval_metric_entry(
                            eval_logger.output_float,
                            eval_logger.output_bool,
                            eval_logger.output_str_list,
                            configured_output_type,
                        )
                        if score is not None or output_type is not None:
                            key = f"{custom_eval_config.id}**{span.id}"
                            evals_metrics[key] = {
                                "score": score,
                                "name": f"{config_name}{name_suffix}",
                                "explanation": eval_logger.eval_explanation,
                                "output_type": output_type,
                            }

            observation_span, gated_evals_metrics, _ = self._gate_postgres_single_span(
                request,
                observation_span_obj,
                dict(observation_span),
                extra_spans=list(observation_spans),
                evals_metrics=evals_metrics,
            )
            return self._gm.success_response(
                {
                    "observation_span": observation_span,
                    "evals_metrics": gated_evals_metrics,
                }
            )

        except _SpanRecordingsUnavailable:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Span data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as e:
            logger.exception(f"Error in fetching observation span: {str(e)}")
            return self._gm.bad_request(
                f"Error retrieving observation span {get_error_message('FAILED_GET_OBSERVATION_SPAN')}"
            )

    @validated_request(
        query_serializer=RootSpansQuerySerializer,
        responses={200: RootSpansResponseSerializer},
    )
    @action(detail=False, methods=["get"], url_path="root-spans")
    def root_spans(self, request, *args, **kwargs):
        """
        Given a list of trace_ids, return the root span ID for each trace.
        Root span = the span where parent_span_id IS NULL for that trace.

        Query params (repeated): trace_ids (required,
        ?trace_ids=<id>&trace_ids=<id>) + optional project_ids (prunes the CH
        scan). Response: { "result": { "<trace_id>": "<span_id>", ... } }
        """
        try:
            trace_ids = request.validated_query_data["trace_ids"]
            project_ids = request.validated_query_data.get("project_ids") or None

            # Collector traces have no PG ``Trace`` row; the gate resolves the root
            # span + tenant from CH/PG-Project instead (fail closed). See selector.
            org = _get_request_organization(request)
            result = allowed_root_spans_for_request(
                trace_ids,
                organization=org,
                project_scope_q=_project_workspace_scope_q(request, project_prefix=""),
                project_ids=project_ids,
            )
            return self._gm.success_response(result)
        except Exception as e:
            # fail closed: any CH/PG error returns no data, never a partial leak
            logger.exception("Error fetching root spans", error=str(e))
            return self._gm.bad_request("Error fetching root spans")

    @action(detail=False, methods=["post"])
    def bulk_create(self, request, *args, **kwargs):
        try:
            observation_span_data = self.request.data.get("observation_spans")
            if observation_span_data is None:
                observation_span_data = self.request.data.get("spans", [])
            if not observation_span_data:
                return self._gm.bad_request("observation_spans is required")

            for observation_span in observation_span_data:
                if not observation_span.get("id"):
                    observation_span["id"] = f"span_{uuid.uuid4().hex[:16]}"
                observation_span["project"] = Project.objects.get(
                    _project_workspace_scope_q(self.request, project_prefix=""),
                    id=observation_span["project"],
                    organization=_get_request_organization(self.request),
                )
                if not _matches_resolved_project(
                    observation_span, observation_span["project"].pk
                ):
                    return self._gm.bad_request("project_id must match project")
                observation_span.pop("project_id", None)
                if observation_span.get("project_version"):
                    observation_span["project_version"] = ProjectVersion.objects.get(
                        _project_workspace_scope_q(self.request),
                        id=observation_span["project_version"],
                        project=observation_span["project"],
                        project__organization=_get_request_organization(self.request),
                    )
                observation_span["trace"] = Trace.objects.using("default").get(
                    _project_workspace_scope_q(self.request),
                    id=observation_span["trace"],
                    project=observation_span["project"],
                    project__organization=_get_request_organization(self.request),
                )
                span_version = observation_span.get("project_version") or None
                # A ``<relation>_id`` key may name the caller's own row; it is
                # looked up in the request organization and the span's project.
                relation_error = _relation_id_key_error(
                    ObservationSpan,
                    observation_span,
                    {
                        "project": observation_span["project"],
                        "project_version": span_version,
                        "trace": observation_span["trace"],
                    },
                    _span_relation_scopes(self.request, observation_span["project"]),
                )
                if relation_error:
                    return self._gm.bad_request(relation_error)

                # A field without file evidence is kept as sent, and text that
                # loses evidence stays text, so redaction below reads each field
                # in the form it was sent.
                for field, sanitize in (
                    ("span_attributes", file_attributes_as_sent),
                    ("eval_attributes", file_attributes_as_sent),
                    ("resource_attributes", nonspan_attributes_as_sent),
                    ("span_events", events_as_sent),
                ):
                    if observation_span.get(field) is not None:
                        observation_span[field] = sanitize(observation_span[field])

                fill_total_tokens(observation_span)

                # A sender's Observe cost, including zero, takes precedence over an estimate.
                if (
                    observation_span["project"].trace_type == "observe"
                    and observation_span.get("cost") is not None
                ):
                    reported_cost_input = observation_span["cost"]
                    if isinstance(reported_cost_input, bool):
                        return self._gm.bad_request("cost must be a finite number")
                    try:
                        reported_cost = float(reported_cost_input)
                    except (TypeError, ValueError, OverflowError):
                        return self._gm.bad_request("cost must be a finite number")
                    if not math.isfinite(reported_cost):
                        return self._gm.bad_request("cost must be a finite number")
                    # A negative amount is dropped, as on the OTLP path, and the
                    # estimate below is used instead.
                    if reported_cost >= 0:
                        observation_span["cost"] = reported_cost
                        continue

                prompt_tokens = observation_span.get("prompt_tokens") or 0
                completion_tokens = observation_span.get("completion_tokens") or 0
                model = observation_span.get("model")
                raw_span_attrs = observation_span.get("span_attributes")
                cost_attrs = (
                    dict(raw_span_attrs) if isinstance(raw_span_attrs, dict) else {}
                )
                cost = calculate_cost(
                    attributes=cost_attrs,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    model=model,
                    project_type=observation_span["project"].trace_type,
                    # The organization of the span's project, which was looked
                    # up in the request organization above.
                    organization_id=observation_span["project"].organization_id,
                    workspace=observation_span["project"].workspace,
                    # Priced at the span's own start, as the collector prices
                    # spans; no usable start leaves it at the clock.
                    at=_span_start_instant(
                        observation_span.get("start_time"),
                        observation_span.get("end_time"),
                    ),
                    observation_type=observation_span.get("observation_type") or "",
                    total_tokens=observation_span.get("total_tokens"),
                )
                if isinstance(raw_span_attrs, dict) and "fi.cost.kind" in cost_attrs:
                    raw_span_attrs["fi.cost.kind"] = cost_attrs["fi.cost.kind"]

                observation_span["cost"] = cost

            # No adapter runs on this path, so a skill-read marker a row carries
            # was sent with it: drop it for every project, before the scrub.
            _drop_bulk_skill_read_markers(observation_span_data)
            _keep_generic_bulk_attributes(observation_span_data)
            # Redact the whole request before any span is stored, so a failure
            # stores none of them.
            requested = len(observation_span_data)
            changed = scrub_pii_in_span_rows(observation_span_data, partial=True)
            ordinary = []
            ids = []
            with transaction.atomic(using="default"):
                for req in observation_span_data:
                    span = ObservationSpan(**req)
                    if span.pk in changed:
                        if not insert_changed_span(span):
                            continue
                    else:
                        ordinary.append(span)
                    ids.append(span.pk)
                if ordinary:
                    ObservationSpan.objects.bulk_create(ordinary)
                span_writer.mirror_stored_spans_on_commit(ids)
            if not ids:
                return self._gm.bad_request(ID_REFUSAL)
            result: dict[str, object] = {"Observation Span IDs": ids}
            if len(ids) < requested:
                result["refused"] = requested - len(ids)
            return self._gm.success_response(result)
        except PIIScrubError as e:
            # Nothing was stored. No traceback: its frames hold the raw request.
            logger.warning("pii_scrub_span_rejected", error_type=type(e).__name__)
            message = get_error_message("FAILED_CREATION_OBSERVATION_SPAN")
            return self._gm.internal_server_error_response(
                f"Error creating observation span: {message}"
            )
        except SpanFieldValueError as e:
            # Nothing was stored. The message names the field, never its value.
            if not isinstance(e, SpanIdCollisionError):
                logger.warning("span_field_value_rejected", error_type=type(e).__name__)
            return self._gm.bad_request(str(e))
        except NumberFieldError as e:
            # Nothing was stored. The message names the field, never its value.
            logger.warning(
                "span_number_field_rejected",
                error_type=type(e).__name__,
                field=e.field,
            )
            return self._gm.bad_request(str(e))
        except IntegrityError as e:
            # Nothing was stored. The database's message and detail quote values,
            # so only the class, the error code and the constraint's name are
            # logged, never the message.
            cause = e.__cause__
            code = getattr(cause, "sqlstate", None)
            sqlstate = code or getattr(cause, "pgcode", None)
            constraint = getattr(getattr(cause, "diag", None), "constraint_name", None)
            logger.warning(
                "bulk_span_conflict_rejected",
                error_type=type(e).__name__,
                sqlstate=sqlstate,
                constraint=constraint,
            )
            primary_key = f"{ObservationSpan._meta.db_table}_pkey"
            if sqlstate == "23505" and constraint == primary_key:
                return self._gm.bad_request(
                    "Error creating bulk observation spans: a span conflicts with "
                    "one already stored."
                )
            return self._gm.bad_request(
                "Error creating bulk observation spans: a span could not be stored."
            )
        except (OperationalError, InterfaceError):
            raise
        except Exception as e:  # noqa: BLE001 - request boundary, logs the class only
            # The class only: the message and the traceback's frames can hold
            # values from the request.
            logger.error("bulk_span_create_failed", error_type=type(e).__name__)
            return self._gm.bad_request(
                f"Error creating bulk observation spans: {get_error_message('FAILED_TO_CREATE_OBS_SPAN_BULK')}"
            )

    def _save_span(self, serializer, **fields):
        row = {**serializer.validated_data, **fields}
        fill_total_tokens(row, serializer.instance)
        if "project" not in row:
            row["project"] = serializer.instance.project
        scrub_pii_in_span_rows([row])
        # An update that moves the span to another project, trace, type or
        # hour retires its old ClickHouse key with this stored pre-image.
        previous: list[dict[str, Any]] | None = []
        if serializer.instance is not None and span_writer.span_dual_write_enabled():
            previous = span_writer.stored_span_rows([serializer.instance.pk])
        span = serializer.save(**row)
        # A pre-image that could not be read cannot retire the old key, so
        # nothing is sent (stored_span_rows logged it).
        if previous is not None:
            span_writer.mirror_stored_spans_on_commit(
                [span.pk], previous_spans=previous
            )
        return span

    def perform_update(self, serializer):
        try:
            self._save_span(serializer)
        except serializers.ValidationError:
            raise
        except SpanIdCollisionError:
            raise serializers.ValidationError({"id": ID_REFUSAL}) from None
        except (OperationalError, InterfaceError):
            raise
        except Exception as exc:  # noqa: BLE001 - request boundary, logs the class only
            logger.error("span_update_failed", error_type=type(exc).__name__)
            raise APIException("The span could not be updated.") from None

    def perform_destroy(self, instance):
        # The delete is a soft delete that saves the row, so the stored row
        # carries the deletion and its newer updated_at to ClickHouse.
        super().perform_destroy(instance)
        span_writer.mirror_stored_spans_on_commit([instance.pk])

    def create(self, request, *args, **kwargs):
        try:
            serializer = self.get_serializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            fields = {"id": request.data["id"]} if "id" in request.data else {}
            span = self._save_span(serializer, **fields)
            return self._gm.success_response({"id": span.id}, status=201)
        except (OperationalError, InterfaceError):
            raise
        except Exception as e:  # noqa: BLE001 - request boundary, logs the class only
            if not isinstance(e, SpanIdCollisionError):
                logger.error("span_create_failed", error_type=type(e).__name__)
            return self._gm.bad_request(
                f"Error creating observation span: {get_error_message('FAILED_CREATION_OBSERVATION_SPAN')}"
            )

    @action(detail=False, methods=["post"])
    def create_otel_span(self, request, *args, **kwargs):
        try:
            data_arr = self.request.data
            organization = _get_request_organization(self.request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            organization_id = organization.id
            user_id = self.request.user.id
            workspace_id = getattr(getattr(request, "workspace", None), "id", None)
            created_span_ids = []

            from collections.abc import Mapping
            from typing import Any

            from tracer.ee_boundary import NOT_BILLED, check_usage
            from tracer.utils.gateway_zdr import (
                filter_gateway_otel_spans,
                is_gateway_log_storage_off,
                is_gateway_otel_span,
            )
            from tracer.utils.usage_emit import (
                emit_span_ingestion_usage,
                request_payload_bytes,
            )

            raw_spans: Any = data_arr
            if isinstance(raw_spans, list):
                raw_spans, dropped_zdr = filter_gateway_otel_spans(
                    raw_spans, organization_id
                )
                data_arr = raw_spans
                if dropped_zdr:
                    logger.info(
                        "gateway_otel_spans_dropped_zdr",
                        org_id=str(organization_id),
                        dropped_count=dropped_zdr,
                    )
                    if not raw_spans:
                        return self._gm.success_response({"ids": []}, status=201)
            elif (
                isinstance(raw_spans, Mapping)
                and is_gateway_otel_span(raw_spans)
                and is_gateway_log_storage_off(organization_id)
            ):
                logger.info(
                    "gateway_otel_spans_dropped_zdr",
                    org_id=str(organization_id),
                    dropped_count=1,
                )
                return self._gm.success_response({"ids": []}, status=201)

            span_count = len(raw_spans) if isinstance(raw_spans, list) else 1
            usage_check = check_usage(
                str(organization_id),
                "tracing_event",
                amount=max(1, span_count),
            )
            if usage_check is not NOT_BILLED and not usage_check.allowed:
                limited = self._gm.custom_error_response(
                    status.HTTP_402_PAYMENT_REQUIRED,
                    {
                        "message": usage_check.reason or "Usage limit exceeded",
                        "error_code": "USAGE_LIMIT_EXCEEDED",
                    },
                )
                limited.data["error_code"] = "USAGE_LIMIT_EXCEEDED"
                return limited

            # Taken before redaction and conversion change the spans. Only a
            # request of several spans can be stored in part.
            sent_sizes = (
                {index: len(json.dumps(data)) for index, data in enumerate(data_arr)}
                if span_count > 1
                else {}
            )

            # Redact the whole request before any span is stored, so a failure
            # here stores none of them. The fields conversion fills from the ids
            # and from other attributes are scrubbed span by span after it.
            pricing_models: dict[int, str] = {}
            decisions = scrub_pii_in_otel_spans(
                data_arr, organization_id, workspace_id, pricing_models=pricing_models
            )

            # The pool is shut down first, so every stored span has added its
            # row before the request's spans are mirrored in one insert.
            with (
                mirrored_otel_spans() as span_rows,
                concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor,
            ):
                # Every span is converted and scrubbed before the first is
                # stored: when conversion or the scrub fails for any of them,
                # none is stored. Multi-span requests carrying a changed primary
                # key run in one transaction so a stored-id collision rolls back
                # sibling spans too.
                prepared = [
                    executor.submit(
                        prepare_otel_span,
                        data,
                        organization_id,
                        user_id,
                        workspace_id,
                        pii_settings=decisions,
                        pricing_model=pricing_models.get(index),
                    )
                    for index, data in enumerate(data_arr)
                ]
                parsed_spans = [future.result() for future in prepared]
                # Told apart by object: the checks below only leave spans out.
                sent_index = {id(p): index for index, p in enumerate(parsed_spans)}
                stored_spans = []
                store_error = None
                if settings.ID_TOKEN_SECRET and len(parsed_spans) > 1:
                    traces = Trace.all_objects.using("default").in_bulk(
                        [p["trace"] for p in parsed_spans]
                    )
                    parsed_spans = [
                        p
                        for p in parsed_spans
                        if (t := traces.get(uuid.UUID(str(p["trace"])))) is None
                        or (not t.deleted and t.project_id == p["project"].pk)
                    ]
                    if not parsed_spans:
                        return self._gm.bad_request(OTEL_SPAN_PAYLOAD_UNREADABLE)
                # A singleton needs no cross-span check. Its writer checks
                # admission in the same order as the batch path.
                admitted = (
                    admitted_otel_spans(parsed_spans)
                    if len(parsed_spans) > 1
                    else parsed_spans
                )
                if len(admitted) > 1 and any(p.get("changed_pk") for p in admitted):
                    with transaction.atomic(using="default"):
                        hold_projects_to_seed(admitted)
                        for parsed in admitted:
                            observation_span = store_otel_span(
                                parsed, organization_id, span_rows
                            )
                            created_span_ids.append(observation_span.id)
                            stored_spans.append(parsed)
                else:
                    stores = {
                        executor.submit(
                            store_otel_span, parsed, organization_id, span_rows
                        ): parsed
                        for parsed in admitted
                    }

                    for future in concurrent.futures.as_completed(stores):
                        try:
                            observation_span = future.result()
                            created_span_ids.append(observation_span.id)
                        except SpanIdCollisionError:
                            continue  # The strict insert already counted this span.
                        except Exception as exc:  # noqa: BLE001 - raised below
                            # The other spans stay stored: count them first.
                            store_error = store_error or exc
                            continue
                        stored_spans.append(stores[future])

            # A resend cannot store these spans again, their ids are taken, so
            # what is counted here is counted once.
            if created_span_ids:
                distinct_traces = {
                    str(p.get("trace")) for p in stored_spans if p.get("trace")
                }
                emit_span_ingestion_usage(
                    organization_id=organization_id,
                    num_traces=len(distinct_traces),
                    num_spans=len(created_span_ids),
                    payload_bytes=_stored_payload_bytes(
                        request_payload_bytes(request),
                        sent_sizes,
                        {sent_index[id(p)] for p in stored_spans},
                    ),
                    source="create_otel_span",
                )
            if store_error is not None:
                raise store_error
            if len(created_span_ids) != len(parsed_spans):
                return self._gm.bad_request(ID_REFUSAL)
            if len(parsed_spans) != len(data_arr):
                return self._gm.bad_request(OTEL_SPAN_PAYLOAD_UNREADABLE)
            if created_span_ids and request.headers.get("X-Api-Key") is not None:
                properties = get_mixpanel_properties(
                    user=request.user, span=observation_span
                )
                track_mixpanel_event(
                    MixpanelEvents.SDK_OBSERVE_CREATE.value, properties
                )
            return self._gm.success_response({"ids": created_span_ids}, status=201)
        except ResourceLimitError as e:
            logger.warning(
                f"Resource limit error in creating observation span: {str(e)}"
            )
            return self._gm.bad_request(str(e))
        except NumberFieldError as e:
            # The message names the field, never its value.
            logger.warning(
                "otel_span_number_field_rejected",
                error_type=type(e).__name__,
                field=e.field,
            )
            return self._gm.bad_request(str(e))
        except SpanFieldValueError as e:
            # The message names the field, never its value.
            if not isinstance(e, SpanIdCollisionError):
                logger.warning(
                    "otel_span_field_value_rejected", error_type=type(e).__name__
                )
            return self._gm.bad_request(str(e))
        except ValueError as e:
            # The class only, and fixed text in the answer: conversion wraps the
            # text of any error, which can quote a value from the request.
            logger.warning("otel_span_payload_rejected", error_type=type(e).__name__)
            return self._gm.bad_request(OTEL_SPAN_PAYLOAD_UNREADABLE)
        except PIIScrubError as e:
            # Nothing was stored. No traceback: its frames hold the raw request.
            logger.warning("pii_scrub_span_rejected", error_type=type(e).__name__)
            message = get_error_message("FAILED_CREATION_OBSERVATION_SPAN")
            return self._gm.internal_server_error_response(
                f"Error creating observation span: {message}"
            )
        except (Http404, APIException):
            raise
        except (OperationalError, InterfaceError):
            raise
        except Exception as e:  # noqa: BLE001 - request boundary, logs the class only
            # The class only: the message and the traceback's frames can hold
            # values from the request.
            logger.error("otel_span_create_failed", error_type=type(e).__name__)
            return self._gm.internal_server_error_response(
                f"Error creating observation span: {get_error_message('FAILED_CREATION_OBSERVATION_SPAN')}"
            )

    # DRF creates a view per request. Keep only safe scalars while the
    # surrounding PostgreSQL scope still has a chance to replace the response.
    _span_list_phase: _SpanListPhase = "page"
    _span_list_failure = _SpanListFailure("unclassified")

    def _span_list_503(
        self,
        failure: _SpanListFailure,
        message="Span data is temporarily unavailable. Please retry.",
        code="service_unavailable",
    ):
        self._span_list_failure = failure
        return self._gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE, message, code=code
        )

    def _span_list_skill_overflow(self, exc):
        """A SKILL filter over more load keys than one exact replay admits.

        A fixed size refusal, answered as on the trace lists: retrying cannot
        help, narrowing the request can.
        """
        return self._span_list_503(
            _SpanListFailure(
                "skill_replay_too_large",
                clickhouse_error_code(exc),
                type(exc).__name__,
            ),
            SKILL_LIST_TOO_LARGE_MESSAGE,
            code="runtime_read_too_large",
        )

    @bounded_list_request(
        wall_ms=SPAN_LIST_WALL_DEADLINE_MS,
        resource="prototype_spans",
        unavailable_message="Span data is temporarily unavailable. Please retry.",
        on_unavailable=_log_span_list_unavailable,
    )
    @validated_request(
        read_post=True,
        query_serializer=SpanListQuerySerializer,
        responses={
            200: SpanPrototypeListResponseSerializer,
            400: ApiErrorResponseSerializer,
            422: PageDepthExceededErrorSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get", "post"])
    def list_spans(self, request, *args, **kwargs):
        """
        List spans filtered by project ID and project version ID with optimized queries.
        """
        self._span_list_phase = "page"
        try:
            validated_data = getattr(request, "validated_query_data", None)
            if validated_data is None:
                serializer = SpanListQuerySerializer(data=request.query_params)
                if not serializer.is_valid():
                    return self._gm.bad_request(serializer.errors)
                validated_data = serializer.validated_data
            validated_data = dict(validated_data)
            validated_data["filters"] = bind_request_my_annotations_principal(
                request,
                validated_data.get("filters", []),
            )
            project_version_id = str(validated_data["project_version_id"])

            # Tenant gate via PG (ProjectVersion + Project.organization).
            project_version = ProjectVersion.objects.get(
                _project_workspace_scope_q(request),
                id=project_version_id,
                project__organization=_get_request_organization(request),
            )

            # Direct-write CH25-only path post-migration. D-027: the previous PG fallback
            # (huge ObservationSpan.objects.filter + per-config metric
            # annotations + Score subqueries + Python pivot, ~270 LOC)
            # was deleted. CH is the authoritative span + eval store; the
            # eval/annotation pivots live in `_list_spans_non_observe_clickhouse`
            # via SpanListQueryBuilderV2. Legacy routing is not a fallback.
            analytics = V2AnalyticsQueryService()
            return self._list_spans_non_observe_clickhouse(
                request,
                project_version_id,
                project_version,
                analytics,
                validated_data,
                read_deadline=kwargs.get("read_deadline"),
            )

        except ProjectVersion.DoesNotExist:
            return self._gm.bad_request("Project version not found")
        except UnsupportedFilterShapeError:
            return self._gm.bad_request("Span filter configuration is invalid")
        except FilterPrincipalContextError as exc:
            return self._gm.bad_request(str(exc))
        except (RecordingLookupUnavailable, TraceEvidenceUnavailable) as exc:
            logger.warning(
                "span_list_trace_evidence_unavailable",
                project_version_id=str(project_version_id),
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Span data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as exc:  # noqa: BLE001 - request boundary, class-only log
            if is_skill_replay_overflow(exc):
                return self._span_list_skill_overflow(exc)
            if is_read_budget_error(exc) or is_clickhouse_query_error(exc):
                logger.warning(
                    "span_list_query_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._span_list_503(
                    _SpanListFailure.from_read_error(exc, self._span_list_phase)
                )
            logger.error(
                "span_list_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Span data could not be loaded")

    # Primary for the whole request: the result the user gives feedback on is
    # shown from ClickHouse, which can be ahead of a lagging replica, so its
    # span, trace and config may be seconds old.
    @action(detail=False, methods=["post"])
    @primary_required
    def submit_feedback(self, request, *args, **kwargs):
        try:
            serializer = SubmitFeedbackSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            validated_data = serializer.validated_data
            observation_span_id = validated_data.get("observation_span_id", None)
            custom_eval_config_id = validated_data.get("custom_eval_config_id", None)
            feedback_value = validated_data.get("feedback_value", None)
            feedback_explanation = validated_data.get("feedback_explanation", None)
            feedback_improvement = validated_data.get("feedback_improvement", None)

            try:
                custom_eval_config = CustomEvalConfig.objects.get(
                    _project_workspace_scope_q(request),
                    id=custom_eval_config_id,
                    project__organization=_get_request_organization(request),
                )
            except CustomEvalConfig.DoesNotExist:
                raise Exception("Custom eval config not found")  # noqa: B904

            observation_span = _feedback_span(
                request, observation_span_id, custom_eval_config
            )

            # Primary: the result the user gives feedback on is shown from
            # ClickHouse and may be newer than a lagging replica. Two tasks
            # sharing the config may each hold a live result for the span.
            if (
                not EvalLogger.objects.using("default")
                .filter(
                    observation_span=observation_span,
                    custom_eval_config_id=custom_eval_config_id,
                    deleted=False,
                )
                .exists()
            ):
                raise Exception("No eval associated with this span ")

            eval_template = custom_eval_config.eval_template

            feedback = Feedback.objects.create(
                source=(
                    FeedbackSourceChoices.EXPERIMENT.value
                    if observation_span.project_version
                    else FeedbackSourceChoices.OBSERVE.value
                ),
                source_id=observation_span_id,
                value=feedback_value,
                explanation=feedback_explanation,
                eval_template=eval_template,
                feedback_improvement=feedback_improvement,
                user=request.user,
                custom_eval_config_id=custom_eval_config_id,
                organization=observation_span.project.organization,
                workspace=observation_span.project.workspace,
            )

            # The ClickHouse loader attaches a project-scoped trace even
            # when the collector has never written a Postgres trace row.
            trace_data = TraceSerializer(observation_span.trace).data

            # get_fewshots = RAG()
            embedding_manager = EmbeddingManager()

            embedding_manager.data_formatter(
                eval_id=eval_template.id,
                row_dict=trace_data,
                inputs_formater=[observation_span.id],
                organization_id=observation_span.project.organization.id,
                workspace_id=(
                    observation_span.project.workspace.id
                    if observation_span.project.workspace
                    else None
                ),
            )
            embedding_manager.close()

            return self._gm.success_response({"feedback_id": str(feedback.id)})
        except Exception as e:
            logger.exception(f"Error in submitting the feedback: {str(e)}")
            return self._gm.bad_request(
                f"Error submitting feedback: {get_error_message('FAILED_TO_CREATE_FEEDBACK')}"
            )

    @action(detail=False, methods=["post"], url_path="update-tags")
    def update_tags(self, request, *args, **kwargs):
        """Update tags for an observation span."""
        # The docstring above is the published API description; keep it as is.
        # With FI_SAVED_TAGS_ENABLED off (the default) this is the Postgres-only
        # edit: ``tags`` must be a list and the span must have a Postgres row.
        # With it on, ``tags`` is a list of strings or {name, color} objects,
        # checked by normalize_tag_items (the trace tags endpoint applies the
        # same rule), and a span that exists only in ClickHouse can be tagged
        # too. The PII-scrubbed tags are saved to the Postgres row first, when
        # there is one, and then to the saved-tags table. A failed saved-tags
        # write answers 500 and leaves the Postgres edit in place. An optional
        # ``project_id`` limits the edit to that project's span, and is a 404
        # when the caller has no such project; a collector-only span id that
        # several projects hold needs it, and is a 400 without it.
        if not saved_tags_enabled():
            return self._update_tags_postgres_only(request)
        try:
            span_id = request.data.get("span_id")
            if not span_id:
                return self._gm.bad_request("span_id is required")
            raw_tags = request.data.get("tags")
            if raw_tags is None:
                return self._gm.bad_request("tags field is required")
            project_id = parse_tag_project_id(request.data.get("project_id"))
            lookup = {"id": span_id}
            if project_id is not None:
                lookup["project_id"] = project_id
            span = (
                ObservationSpan.objects.using("default")
                .select_related("project")
                .filter(
                    _project_workspace_scope_q(request),
                    project__organization=_get_request_organization(request),
                    **lookup,
                )
                .first()
            )
            if span is None and project_id is not None:
                if not _caller_projects(request).filter(id=project_id).exists():
                    return self._gm.not_found("Project not found")
            project = (
                span.project
                if span is not None
                else _collector_span_project(request, str(span_id), project_id)
            )
            if project is None:
                return self._gm.bad_request("Observation span not found")
            try:
                tags = normalize_tag_items(
                    raw_tags,
                    existing_names=functools.partial(
                        current_tag_names,
                        entity_type=ENTITY_SPAN,
                        project_id=project.id,
                        entity_id=str(span_id),
                        postgres_tags=span.tags if span is not None else None,
                    ),
                )
            except InvalidTagsError as exc:
                return self._gm.bad_request(str(exc))
            row: dict[str, Any] = {"project": project, "tags": tags}
            scrub_pii_in_span_rows([row])
            tags = clamp_redacted_tag_items(row["tags"])
            if span is not None:
                span.tags = tags
                span.save(update_fields=["tags"])
            write_saved_tags(
                project_id=project.id,
                entity_type=ENTITY_SPAN,
                entity_id=span_id,
                tags=tags,
                organization_id=project.organization_id,
                workspace_id=project.workspace_id,
                updated_by=getattr(request.user, "id", None),
            )
            return self._gm.success_response({"id": str(span_id), "tags": tags})
        except TagProjectError as exc:
            return self._gm.bad_request({"project_id": [str(exc)]})
        except SavedTagsError:
            logger.exception("Error saving span tags")
            return self._gm.internal_server_error_response("Error updating tags")
        except (OperationalError, InterfaceError):
            raise
        except Exception as e:  # noqa: BLE001 - request boundary, logs the class only
            logger.error("span_tags_update_failed", error_type=type(e).__name__)
            return self._gm.bad_request("Error updating tags")

    def _update_tags_postgres_only(self, request):
        """The span tags edit while ``FI_SAVED_TAGS_ENABLED`` is off: the
        Postgres row only, with no saved-tags read or write."""
        try:
            span_id = request.data.get("span_id")
            if not span_id:
                return self._gm.bad_request("span_id is required")
            project_id = parse_tag_project_id(request.data.get("project_id"))
            lookup = {"id": span_id}
            if project_id is not None:
                lookup["project_id"] = project_id
            spans = ObservationSpan.objects.using("default").select_related("project")
            span = spans.filter(
                _project_workspace_scope_q(request),
                project__organization=_get_request_organization(request),
                **lookup,
            ).first()
            if span is None:
                if (
                    project_id is not None
                    and not _caller_projects(request).filter(id=project_id).exists()
                ):
                    return self._gm.not_found("Project not found")
                return self._gm.bad_request("Observation span not found")
            tags = request.data.get("tags")
            if tags is None:
                return self._gm.bad_request("tags field is required")
            if not isinstance(tags, list):
                return self._gm.bad_request("tags must be a list")
            row = {"project": span.project, "tags": tags}
            scrub_pii_in_span_rows([row])
            span.tags = row["tags"]
            # updated_at versions the ClickHouse copy of the edit.
            span.save(update_fields=["tags", "updated_at"])
            span_writer.mirror_stored_spans_on_commit([span.pk])
            return self._gm.success_response({"id": str(span.id), "tags": span.tags})
        except TagProjectError as exc:
            return self._gm.bad_request({"project_id": [str(exc)]})
        except (OperationalError, InterfaceError):
            raise
        except Exception as e:  # noqa: BLE001 - request boundary, logs the class only
            logger.error("span_tags_update_failed", error_type=type(e).__name__)
            return self._gm.bad_request("Error updating tags")

    def _recalculate(
        self,
        request,
        observation_span,
        custom_eval_config,
        feedback,
        action_type,
        extra_fields=(),
    ):
        """Retire the span's live result for the config and recompute it.
        Raises ``RecalculationRefused`` before writing anything (the
        feedback's action type included) when the result may not be replaced
        now, and ``_RecalculateLeftNoResult``, after putting the retired
        result back where it can, when the recompute leaves no live result.

        Not one transaction: the eval activities close the request's
        connection when called (close_old_connections), which would end it.
        Each recalculation is recorded instead (``EvalRecalculation``), so the
        request finishes it, or the eval-task sweep does if the request dies.
        """
        feedback_id = str(feedback.id)
        # Primary: the live result may be newer than a lagging
        # replica (a fresh eval, or the previous recalculate's).
        rows = list(
            EvalLogger.objects.using("default").filter(
                observation_span=observation_span,
                custom_eval_config=custom_eval_config,
                deleted=False,
            )[:2]
        )
        if len(rows) > 1:
            # The request cannot say which result to recompute.
            raise RecalculationRefused(SEVERAL_TASK_RESULTS)
        if not rows:
            # Retired by a Recalculate of a result with no task that is still
            # evaluating: say so, rather than that the span has no eval.
            refuse_while_untasked_runs(observation_span.id, custom_eval_config.id)
            raise Exception("No eval associated with this span")
        eval_logger = rows[0]
        task_id = eval_logger.eval_task_id
        # Classed by its task link alone: a task's entry on a span that also
        # has a project_version is still that task's entry, and must not be
        # retired as a result with no task while the engine runs it.
        task_result = bool(task_id)
        if task_result:
            # Only a finished result, and not another Recalculate's
            # replacement: refused whatever the task's status.
            refuse_unfinished(eval_logger)

        properties = get_mixpanel_properties(
            user=request.user,
            span=observation_span,
            eval=custom_eval_config.eval_template,
            count=1,
            type=MixpanelTypes.FEEDBACK.value,
        )

        if task_result:
            # A result an eval task produced is an entry of that task's
            # engine. The per-span activity refuses task work (it only
            # re-wakes the task), so recompute the entry the way the engine
            # does.
            entry = begin_recalculation(eval_logger)
            # Recorded inside the recalculation's guarded region: if it
            # raises, the replacement is retired and the previous result put
            # back, as for a failed run.
            return _recompute_task_result(
                eval_logger,
                entry,
                feedback_id,
                accepted=lambda: _accepted(
                    feedback, action_type, properties, extra_fields
                ),
            )

        # Two-phase: the result keeps its Error Feed memberships until its
        # replacement exists, so a recompute that fails puts it back whole.
        # Conditional on it still being live: a second request is refused
        # here instead of evaluating alongside this one.
        journal = begin_untasked_recalculation(eval_logger)
        try:
            # Inside the guarded region: if it raises, the recalculation is
            # closed (the previous result put back) before the error goes on.
            _accepted(feedback, action_type, properties, extra_fields)
            if observation_span.project_version:
                # Experiment spans: results carry no eval task, and the
                # activity takes (span, config, feedback_id).
                status = evaluate_observation_span(
                    str(observation_span.id),
                    str(custom_eval_config.id),
                    feedback_id=feedback_id,
                    project_id=str(observation_span.project_id),
                )
            else:
                status = evaluate_observation_span_observe(
                    str(observation_span.id),
                    str(custom_eval_config.id),
                    task_id,
                    feedback_id,
                    project_id=str(observation_span.project_id),
                )
        except Exception as exc:
            # Keeps a result the eval wrote before it raised, or puts the
            # previous one back; never both.
            outcome = close_untasked_recalculation(journal)
            if outcome == KEPT:
                raise
            logger.exception(
                "recalculate_untasked_result_raised",
                eval_logger_id=str(eval_logger.pk),
            )
            raise _RecalculateLeftNoResult(outcome) from exc
        outcome = close_untasked_recalculation(journal)
        if outcome != KEPT:
            raise _RecalculateLeftNoResult(outcome)
        return status

    # Primary for the whole request, as submit_feedback: the recalculate it
    # runs in place reads the same fresh span and config.
    @action(detail=False, methods=["post"])
    @primary_required
    def submit_feedback_action_type(self, request, *args, **kwargs):
        try:
            serializer = SubmitFeedbackActionTypeSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            validated_data = serializer.validated_data
            observation_span_id = validated_data.get("observation_span_id", None)
            action_type = validated_data.get("action_type", None)
            custom_eval_config_id = validated_data.get("custom_eval_config_id", None)
            feedback_id = validated_data.get("feedback_id", None)

            try:
                feedback = Feedback.objects.get(
                    id=feedback_id, user=request.user, source_id=observation_span_id
                )
            except Feedback.DoesNotExist:
                raise Exception("Feedback not found")  # noqa: B904

            try:
                custom_eval_config = CustomEvalConfig.objects.get(
                    _project_workspace_scope_q(request),
                    id=custom_eval_config_id,
                    project__organization=_get_request_organization(request),
                )
            except CustomEvalConfig.DoesNotExist:
                raise Exception("Custom eval config not found")  # noqa: B904

            observation_span = _feedback_span(
                request, observation_span_id, custom_eval_config
            )

            edit_fields: list[str] = []
            if "value" in validated_data:
                feedback.value = validated_data["value"]
                edit_fields.append("value")
            if "explanation" in validated_data:
                feedback.feedback_improvement = validated_data["explanation"]
                edit_fields.append("feedback_improvement")
            if action_type != "recalculate":
                # A Recalculate records it once it is accepted: a refused
                # duplicate must not overwrite what the winning request wrote.
                _record_action_type(feedback, action_type, edit_fields)

            if action_type == "retune":
                pass  ### This is coz we are using mapping_fields fxn in utils

            elif action_type == "recalculate":
                # Retire the live result and compute its replacement as one
                # unit: if the recompute leaves no live result (it raised, or
                # returned without saving one), the retirement rolls back and
                # the previous result stays live.
                try:
                    status = self._recalculate(
                        request,
                        observation_span,
                        custom_eval_config,
                        feedback,
                        action_type,
                        extra_fields=edit_fields,
                    )
                except RecalculationRefused as refused:
                    # Refused before anything changed: the feedback too.
                    return self._gm.bad_request(refused.message)
                except _RecalculateLeftNoResult as left:
                    return self._gm.bad_request(left.message)

                if status:
                    count = 1
                    failed = 0
                else:
                    failed = 1
                    count = 0
                properties = get_mixpanel_properties(
                    user=request.user,
                    span=observation_span,
                    eval=custom_eval_config.eval_template,
                    count=count,
                    failed=failed,
                    type=MixpanelTypes.FEEDBACK.value,
                )
                track_mixpanel_event(
                    MixpanelEvents.EVAL_RUN_COMPLETED.value, properties
                )

            return self._gm.success_response(
                {"message": "Action type submitted successfully"}
            )
        except Exception:
            logger.exception("Error in submitting the feedback action type")
            return self._gm.bad_request(
                "Unable to submit feedback action. Please try again."
            )

    @bounded_list_request(
        wall_ms=SPAN_LIST_WALL_DEADLINE_MS,
        resource="observe_spans",
        unavailable_message="Span data is temporarily unavailable. Please retry.",
        on_unavailable=_log_span_list_unavailable,
    )
    @validated_request(
        read_post=True,
        query_serializer=SpanObserveListQuerySerializer,
        serializer_context=lambda request: {"for_agent": for_agent(request)},
        responses={
            200: SpanObserveListResponseSerializer,
            400: ApiErrorResponseSerializer,
            422: PageDepthExceededErrorSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get", "post"], pagination_class=None)
    def list_spans_observe(self, request, *args, **kwargs):
        self._span_list_phase = "page"
        try:
            validated_data = dict(request.validated_query_data)
            if kwargs.get("bounded_export"):
                validated_data.update(
                    page_number=0,
                    page_size=BOUNDED_SPAN_EXPORT_PAGE_SIZE,
                    cursor_mode=True,
                    # Rule B's wall bounds an interactive page, not a
                    # download. The users export already opts out this way.
                    page_wall=False,
                )
                # Later export pages resume the signed continuation of the
                # page before; the cursor is bound to this same query.
                if kwargs.get("export_cursor"):
                    validated_data["cursor"] = kwargs["export_cursor"]
            validated_data["filters"] = bind_request_my_annotations_principal(
                request,
                validated_data.get("filters", []),
            )

            project_id = (
                str(validated_data["project_id"])
                if validated_data.get("project_id")
                else None
            )
            org = _get_request_organization(request)

            org_project_ids = None
            if project_id:
                try:
                    Project.objects.get(
                        _project_workspace_scope_q(self.request, project_prefix=""),
                        id=project_id,
                        organization=org,
                    )
                except Project.DoesNotExist:
                    return self._gm.bad_request("Project not found or access denied")
            else:
                org_project_ids = list(
                    Project.objects.filter(
                        _project_workspace_scope_q(self.request, project_prefix=""),
                        organization=org,
                        deleted=False,
                    ).values_list("id", flat=True)
                )
                # An organization with no visible projects is an exact empty
                # scope. Do not construct an org-scoped builder with an empty
                # project list: BaseQueryBuilder would otherwise fall back to
                # the single-project predicate and bind ``project_id=None``.
                if not org_project_ids:
                    return self._gm.success_response(
                        {
                            "metadata": {"total_rows": 0},
                            "table": [],
                            **(
                                {}
                                if for_agent(request)
                                else {
                                    "config": get_default_span_config(
                                        include_user_fields=True
                                    )
                                }
                            ),
                        }
                    )
            if for_agent(request) and not kwargs.get("bounded_export"):
                validated_data = list_query(
                    validated_data, SPAN, org_project_ids or [project_id]
                )

            # Direct-write CH25-only path post-migration. D-027: the previous PG fallback
            # body (ObservationSpan.objects.filter + per-config metric
            # annotations + Score subqueries + Python pivot, ~350 LOC) was
            # deleted. CH is the authoritative span + eval store and the
            # pivot now lives in `_list_spans_clickhouse` via
            # SpanListQueryBuilderV2. A CH read failure surfaces via the outer
            # handler instead of silently degrading to the empty post-migration
            # Postgres path, which masked CH failures as "0 rows".
            analytics = V2AnalyticsQueryService()
            return self._list_spans_clickhouse(
                request,
                project_id,
                validated_data,
                analytics,
                org_project_ids=org_project_ids,
                org=org,
                read_deadline=kwargs.get("read_deadline"),
                bounded_export=bool(kwargs.get("bounded_export")),
            )

        except ListCursorError as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, str(exc), code=exc.code
            )
        except AgentFilterError as exc:
            return self._gm.bad_request(str(exc))
        except UnsupportedFilterShapeError as exc:
            return self._gm.bad_request(
                f"These filters cannot be used together: {exc}."
                if for_agent(request)
                else "Span filter configuration is invalid"
            )
        except FilterPrincipalContextError as exc:
            return self._gm.bad_request(str(exc))
        except Exception as exc:  # noqa: BLE001 - request boundary, class-only log
            if is_skill_replay_overflow(exc):
                return self._span_list_skill_overflow(exc)
            # A recording verdict not reached makes the page unavailable, as a
            # read that did not finish does; it is not a ClickHouse outcome.
            if isinstance(exc, (RecordingLookupUnavailable, TraceEvidenceUnavailable)):
                failure = _SpanListFailure(
                    "recording_verdict_unavailable", exc_class=type(exc).__name__
                )
            elif isinstance(exc, ApplicationPostgresReadError):
                failure = _SpanListFailure(
                    "postgres_read_unavailable", exc_class=type(exc).__name__
                )
            elif is_clickhouse_api_read_unavailable_error(exc):
                failure = _SpanListFailure.from_read_error(exc, self._span_list_phase)
            else:
                failure = None
            if failure is not None:
                logger.warning(
                    "observe_span_list_query_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._span_list_503(failure)
            logger.error(
                "observe_span_list_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Span data could not be loaded",
                code="server_error",
            )

    def _list_spans_clickhouse(
        self,
        request,
        project_id,
        validated_data,
        analytics,
        org_project_ids=None,
        org=None,
        read_deadline=None,
        bounded_export=False,
    ):
        """List spans from the direct-write ClickHouse 25 schema."""
        from tracer.services.clickhouse.query_builders import SpanListQueryBuilder

        read_deadline = read_deadline or ReadDeadline.start(SPAN_LIST_WALL_DEADLINE_MS)

        org_scope = bool(org_project_ids)
        if org is None:
            org = _get_request_organization(request)
        # Keep the v1 class import only for its schema-agnostic static pivot
        # helpers below. Query construction is always SpanListQueryBuilderV2.

        filters = list(validated_data.get("filters", []) or [])
        attested_filters = list(filters)
        page_number = validated_data["page_number"]
        page_size = validated_data["page_size"]
        cursor_token = validated_data.get("cursor")
        cursor_requested = bool(cursor_token or validated_data.get("cursor_mode"))
        scope_project_ids = [
            str(value)
            for value in (org_project_ids or ([project_id] if project_id else []))
        ]
        cursor_scope = cursor_scope_for_request(request, project_ids=scope_project_ids)
        cursor_query = dict(validated_data)
        cursor_state = None
        if cursor_token:
            cursor_state = decode_list_cursor(
                cursor_token,
                resource="observe_spans",
                scope=cursor_scope,
                query=cursor_query,
                page_size=page_size,
            )
            if (
                len(cursor_state.order) != 6
                or not isinstance(cursor_state.order[0], datetime)
                or not all(isinstance(value, str) for value in cursor_state.order[1:])
            ):
                raise ListCursorError(
                    "invalid_cursor", "The continuation cursor is invalid."
                )
            filters.append(frozen_window_filter(cursor_state))
            page_number = 0
        # P3b step2 precondition — user_id → end_user reverse-resolve (CH, not PG).
        # The old PG `EndUser.objects.get(user_id=…).id` FREEZES post-step2: a
        # NET-NEW user (first seen after the ingest get_or_create is dropped) has
        # NO `tracer_enduser` row, only a CH `end_users` row keyed by its
        # deterministic id + spans carrying that id — so the PG lookup raised
        # "User not found" and the list was empty for it. Instead, inject a
        # synthetic `user_id` filter and let the SHIPPED, remap-aware
        # `ClickHouseFilterBuilder._build_enduser_string_condition` resolve it:
        # it builds the curated id-set from `end_users FINAL` (historical + net-new
        # deterministic + straddler's both) and matches it against each span's
        # `end_user_id` resolved new→old via `end_user_id_remap`. This REPLACES the
        # bespoke `end_user_id=` builder arg (the only non-test caller of it) with
        # the canonical filter path — zero duplicated SQL, and net-new now returns
        # rows. Pre-flip a no-op vs the old single-id filter (gate B): historical /
        # straddler resolve to the same curated id-set. An unknown user resolves to
        # an EMPTY id-set → empty list (was an exception; net-new is no longer
        # "not found", the intended fix).
        user_id = validated_data.get("user_id")
        if user_id:
            filters.append(
                {
                    "column_id": "user_id",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": str(user_id),
                    },
                }
            )
        filters = resolve_session_filter_values(
            filters,
            project_ids=scope_project_ids,
            analytics=analytics,
            deadline=read_deadline,
        )

        if not cursor_token and _span_filtered_page_depth_exceeded(
            filters, page_number, page_size
        ):
            logger.info(
                "span_list_page_depth_exceeded_preflight",
                page_number=page_number,
                page_size=page_size,
            )
            return self._gm.custom_error_response(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                PAGE_DEPTH_EXCEEDED_MESSAGE,
                code=PAGE_DEPTH_EXCEEDED_CODE,
            )

        # Eval configuration metadata is small and remains in PostgreSQL. Do
        # not infer which configs have data through PG ObservationSpan or
        # EvalLogger telemetry: direct-write CH25 is authoritative.
        eval_config_ids = []
        if org_scope:
            eval_configs = CustomEvalConfig.objects.filter(
                NOT_A_RESCORE_COPY,
                project_id__in=org_project_ids,
                deleted=False,
            ).select_related("eval_template")
            eval_config_ids = [str(c.id) for c in eval_configs]

        else:
            # Configuration metadata is already a finite project-scoped PG
            # read. A window-wide CH discovery query before the page selector
            # consumed the entire endpoint deadline on high-volume tenants.
            # Include all project configs; page-scoped eval hydration below is
            # bounded by the selected span identities and simply returns no
            # cell for configs without page data.
            eval_configs = list(
                CustomEvalConfig.objects.filter(
                    NOT_A_RESCORE_COPY,
                    project_id=project_id,
                    deleted=False,
                ).select_related("eval_template")
            )
            eval_config_ids = [str(c.id) for c in eval_configs]

        eval_output_types = {
            str(config.id): eval_output_type_for_config(config)
            for config in eval_configs
        }
        eval_declared_choices = {
            str(config.id): list(config.eval_template.choices or [])
            for config in eval_configs
            if getattr(config, "eval_template", None) is not None
        }
        eval_target_types: dict[str, str | None] = {}
        eval_observed_choice_labels: dict[str, list[str]] = {}

        # Labels can be project-local or org/shared labels referenced by span
        # scores. Completeness is project-local, so retain that mapping for the
        # residual classifier instead of feeding it an org-wide union.
        annotation_label_ids_by_project = None
        if org_scope:
            labels_by_project = get_annotation_labels_by_project(
                [str(project_id) for project_id in org_project_ids],
                organization=org,
            )
            annotation_label_ids_by_project = {
                project_key: [str(label.id) for label in labels]
                for project_key, labels in labels_by_project.items()
            }
            annotation_labels = list(
                {
                    str(label.id): label
                    for labels in labels_by_project.values()
                    for label in labels
                }.values()
            )
        else:
            annotation_labels = list(get_annotation_labels_for_project(project_id))
        annotation_label_ids = [str(lbl.id) for lbl in annotation_labels]
        label_types = {str(lbl.id): lbl.type for lbl in annotation_labels}

        # No `end_user_id=` arg: the user filter is now a synthetic `user_id`
        # filter in `filters` (resolved via the remap-aware `end_users` path
        # above), so the builder's bespoke single-id end_user path is unused here.
        cursor_supported = snapshot_cursor_supported(
            filters,
            resource="observe_spans",
            project_ids=org_project_ids if org_scope else project_id,
        )
        if cursor_state is not None and not cursor_supported:
            raise ListCursorError(
                "cursor_unsupported",
                "Cursor pagination is unavailable for this query shape.",
            )
        cursor_enabled = cursor_requested and cursor_supported
        builder = SpanListQueryBuilderV2(
            project_id=None if org_scope else str(project_id),
            project_ids=[str(p) for p in org_project_ids] if org_scope else None,
            filters=filters,
            page_number=page_number,
            page_size=page_size,
            eval_config_ids=eval_config_ids,
            annotation_label_ids=annotation_label_ids,
            annotation_label_ids_by_project=annotation_label_ids_by_project,
            eval_count_mode=True,
            bounded_internal_scan=cursor_enabled,
        )
        requires_cursor = builder.requires_cursor_for_long_filtered_read()
        if requires_cursor and not cursor_supported:
            # A cursor-ineligible long filter must fail closed before any
            # broad legacy ClickHouse read can be attempted.
            raise UnsupportedFilterShapeError(
                "Long-window span filter is not cursor-safe"
            )
        if not cursor_requested and requires_cursor:
            if "cursor_mode" in getattr(
                getattr(request, "validated_query_serializer", None),
                "initial_data",
                request.query_params,
            ):
                return self._gm.custom_error_response(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    CURSOR_REQUIRED_MESSAGE,
                    code=CURSOR_REQUIRED_CODE,
                )
            logger.info(
                "span_list_legacy_numbered_cursor_compatibility",
                page_number=page_number,
            )
        # Custom-sort/time-only legacy reads do not apply the bounded
        # selector's keyset tuple. Advertising a cursor for that path would
        # replay the first page forever, so keep its existing numbered-page
        # contract and fail closed if a continuation somehow reaches it.
        if cursor_enabled and not builder.supports_bounded_filter_scan():
            if cursor_state is not None:
                raise ListCursorError(
                    "cursor_unsupported",
                    "Cursor pagination is unavailable for this query shape.",
                )
            cursor_enabled = False
            builder._bounded_internal_scan = False
        # Freeze the finite request window and keyset, not mutable physical
        # versions. ReplacingMergeTree merges can discard the old version a
        # ceiling needs, so each page resolves current latest state instead.
        page_read_settings = SPAN_LIST_READ_SETTINGS

        # Phase 1: Paginated spans (light columns — no input/output).
        bounded_page = None
        bounded_error_code = builder.bounded_filter_degraded_error_code()
        if bounded_error_code == "unsupported_filter_shape":
            raise UnsupportedFilterShapeError(
                "Span filter cannot be evaluated by the bounded list reader"
            )
        try:
            # Only a cursor page can stop early and still resume exactly, so
            # only a cursor page runs its acquisition at the page wall.
            # An export is cursor-capable but it is not a page: it keeps
            # filling its bounded page under the request budget rather than
            # stopping at the wall a reader would resume from.
            candidate_deadline_ms = read_deadline.remaining_ms(
                SPAN_LIST_PAGE_WALL_MS
                if (cursor_enabled and validated_data.get("page_wall", True))
                else SPAN_LIST_CANDIDATE_DEADLINE_MS
            )
        except ReadDeadlineExceeded as exc:
            return self._span_list_503(_SpanListFailure.from_read_error(exc, "page"))
        if builder.supports_bounded_filter_scan():
            from tracer.selectors.trace_filter_reads import read_bounded_filter_page
            from tracer.services.clickhouse.query_service import QueryResult

            bounded_page = read_bounded_filter_page(
                builder=builder,
                analytics=analytics,
                filters=filters,
                key_field="id",
                page_number=page_number,
                page_size=page_size,
                deadline_ms=candidate_deadline_ms,
                cursor_start_time=(
                    cursor_state.order[0] if cursor_state is not None else None
                ),
                cursor_order_token=(
                    tuple(cursor_state.order[1:]) if cursor_state is not None else None
                ),
                read_settings=page_read_settings,
                include_incomplete_rows=cursor_enabled,
                continuation_slice_start=(
                    cursor_state.scan_slice_start if cursor_state is not None else None
                ),
                continuation_slice_end=(
                    cursor_state.scan_slice_end if cursor_state is not None else None
                ),
                continuation_before_start_time=(
                    cursor_state.scan_before_start_time
                    if cursor_state is not None
                    else None
                ),
                continuation_before_id=(
                    cursor_state.scan_before_id if cursor_state is not None else None
                ),
                bounded_continuation=cursor_enabled,
                # Keep the widened scan slice across cursor responses, as the
                # trace list does. Without it every continuation restarts at the
                # initial five-minute slice, so a sparse filter re-reads the same
                # hours in many small seeds before it reaches older matches.
                carry_continuation_slice_width=cursor_enabled,
                # Span lanes without a seed width policy replay a carried slice
                # as their first statement; keep it within the width a policy
                # lane may read unmeasured.
                carried_slice_width_cap=(
                    SPAN_LIST_CARRIED_SLICE_WIDTH_CAP if cursor_enabled else None
                ),
            )
            if not bounded_page.complete:
                if bounded_page.error_code == PAGE_DEPTH_EXCEEDED_CODE:
                    logger.info(
                        "span_list_page_depth_exceeded",
                        page_number=page_number,
                        page_size=page_size,
                    )
                    return self._gm.custom_error_response(
                        status.HTTP_422_UNPROCESSABLE_ENTITY,
                        PAGE_DEPTH_EXCEEDED_MESSAGE,
                        code=PAGE_DEPTH_EXCEEDED_CODE,
                    )
                # The attempt history also keeps optional probes that failed
                # and were recovered from; only the selector knows which
                # statement ended the page.
                failed_attempt = bounded_page.terminal_failure
                safe_cursor_checkpoint = bool(
                    cursor_enabled and bounded_page.continuation_slice_end is not None
                )
                if failed_attempt is not None and not safe_cursor_checkpoint:
                    logger.warning(
                        "span_list_bounded_statement_failed",
                        page_number=page_number,
                        error_code=failed_attempt.error_code,
                    )
                    return self._span_list_503(
                        _SpanListFailure.from_failed_attempt(failed_attempt),
                        "Filtered span data is temporarily unavailable. Please retry.",
                    )
                if failed_attempt is not None:
                    logger.warning(
                        "span_list_bounded_statement_checkpoint_published",
                        page_number=page_number,
                        error_code=failed_attempt.error_code,
                    )
                logger.warning(
                    "span_list_bounded_read_incomplete",
                    page_number=page_number,
                    error_code=bounded_page.error_code,
                )
                if not cursor_enabled or bounded_page.continuation_slice_end is None:
                    incomplete_message = (
                        "Filtered span data is temporarily unavailable. Please retry."
                    )
                    if (
                        not cursor_enabled
                        and bounded_page.error_code == "scan_budget_exceeded"
                    ):
                        incomplete_message = SCAN_BUDGET_EXCEEDED_MESSAGE
                    return self._span_list_503(
                        _SpanListFailure("bounded_read_incomplete"),
                        incomplete_message,
                    )
            result = QueryResult(
                data=bounded_page.rows,
                row_count=len(bounded_page.rows),
                backend_used="clickhouse",
                query_time_ms=bounded_page.elapsed_ms,
            )
            has_more = bounded_page.has_more
        elif bounded_error_code:
            logger.warning(
                "span_list_filter_unsupported",
                page_number=page_number,
                error_code=bounded_error_code,
            )
            return self._span_list_503(
                _SpanListFailure("filter_unsupported"),
                "Filtered span data is temporarily unavailable. Please retry.",
            )
        else:
            query, params = builder.build()
            result = analytics.execute_ch_query(
                query,
                params,
                timeout_ms=read_deadline.remaining_ms(1_200),
                settings=SPAN_LIST_SINGLE_WORKER_READ_SETTINGS,
            )

            result.data, has_more = paginate_deduped(
                result.data,
                _span_page_dedup_fields(result.data, builder),
                page_number,
                page_size,
            )

        self._span_list_phase = "enrichment"
        span_ids = [str(row.get("id", "")) for row in result.data if row.get("id")]
        # OTel span IDs are unique only within their trace. Carry that logical
        # identity through every page-scoped read and merge; a bare span ID can
        # otherwise attach content/evals/annotations from another trace.
        span_identities, span_entities, app_identities_by_external = (
            _span_page_identity_sets(
                result.data,
                default_project_id=None if org_scope else str(project_id),
                builder=builder,
            )
        )
        # Oldest created_at on the page — lower bound for the eval/annotation
        # reads below. Both tables are PARTITION BY toYYYYMM(created_at) and an
        # eval/score row cannot be created before its span row exists, so the
        # bound (with a 7-day margin in the builder) only prunes partitions
        # that cannot hold matches — measured 55x fewer rows read.
        page_created_ats = [
            row.get("created_at") for row in result.data if row.get("created_at")
        ]
        page_min_created_at = min(page_created_ats) if page_created_ats else None

        query_count = bounded_page.query_count if bounded_page is not None else 1
        query_rows_returned = (
            bounded_page.rows_returned if bounded_page is not None else len(result.data)
        )
        query_result_payload_bytes = (
            bounded_page.result_payload_bytes
            if bounded_page is not None
            else len(
                json.dumps(
                    result.data,
                    default=str,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
        )

        # Build count SQL on the request thread: filter translation may read PG
        # metadata, whose connections must remain request-thread owned.
        if bounded_page is None:
            count_query, count_params = builder.build_count_query()
        else:
            count_query, count_params = "", {}

        end_user_ids = {
            str(row.get("end_user_id")) for row in result.data if row.get("end_user_id")
        }
        from tracer.services.clickhouse.v2.end_user_dict_reader import (
            resolve_end_user_fields,
        )

        def _stats(
            value: Any, rows: Any, query_executed: bool
        ) -> tuple[Any, int, int, int]:
            if not query_executed:
                return value, 0, 0, 0
            return (
                value,
                1,
                len(rows),
                len(
                    json.dumps(
                        rows,
                        default=str,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ),
            )

        # Phases 1b/2/3 + count are independent once the page ids are known —
        # run them concurrently so request latency is Phase1 + max(rest), not
        # the serial sum. `analytics.ch_client` uses the driver's queue-backed
        # connection pool, so these independent reads do not share a socket.
        # Programming defects still propagate; only typed CH/read-budget
        # failures become a sanitized unavailable response below.
        def _fetch_content():
            if not span_identities:
                return _stats([], [], False)
            content_query, content_params = builder.build_content_query(
                span_ids,
                span_identities=span_identities,
            )
            if not content_query:
                return _stats([], [], False)
            content_result = analytics.execute_ch_query(
                content_query,
                content_params,
                timeout_ms=read_deadline.remaining_ms(SPAN_LIST_ENRICHMENT_TIMEOUT_MS),
                settings=SPAN_LIST_SINGLE_WORKER_READ_SETTINGS,
            )
            return _stats(content_result.data, content_result.data, True)

        def _fetch_count():
            if bounded_page is not None:
                return _stats(
                    bounded_page.total_rows_lower_bound,
                    [],
                    False,
                )
            # Short-TTL cache keyed by the query + bindings: the count re-scans
            # the full filtered window (measured 0.65-1.15s at 10M+ rows) and is
            # identical across pages of the same view. Value is exact; staleness
            # is bounded by the TTL.
            #
            # The time-window params are bucketed to the minute before hashing.
            # On a default (unfiltered) view start_date/end_date default to
            # `datetime.utcnow()`-based values that are microsecond-fresh per
            # request (base.py parse_time_range), so hashing them raw mints a new
            # key every request and the cache never hits on exactly the view it
            # targets. Minute-bucketing makes the key stable across a view's
            # pages; the count is a display value, so a sub-minute window drift
            # against the cached value is immaterial and TTL-bounded.
            cache_params = {
                k: (
                    v.replace(second=0, microsecond=0) if isinstance(v, datetime) else v
                )
                for k, v in count_params.items()
            }
            count_key = (
                "span_list_count:"
                + hashlib.sha256(
                    (count_query + repr(sorted(cache_params.items(), key=str))).encode()
                ).hexdigest()
            )
            cached_total = django_cache.get(count_key)
            if cached_total is not None:
                return _stats(cached_total, [], False)
            count_result = analytics.execute_ch_query(
                count_query,
                count_params,
                timeout_ms=read_deadline.remaining_ms(SPAN_LIST_ENRICHMENT_TIMEOUT_MS),
                settings=SPAN_LIST_SINGLE_WORKER_READ_SETTINGS,
            )
            total = count_result.data[0].get("total", 0) if count_result.data else 0
            django_cache.set(count_key, total, timeout=60)
            return _stats(total, count_result.data, True)

        def _fetch_evals():
            if not (span_entities and eval_config_ids):
                return _stats({}, [], False)
            eval_query, eval_params = builder.build_eval_query(
                span_ids,
                created_after=page_min_created_at,
                span_entities=span_entities,
                count_mode=True,
            )
            if not eval_query:
                return _stats({}, [], False)
            eval_result = analytics.execute_ch_query(
                eval_query,
                eval_params,
                timeout_ms=read_deadline.remaining_ms(SPAN_LIST_ENRICHMENT_TIMEOUT_MS),
                settings=SPAN_LIST_SINGLE_WORKER_READ_SETTINGS,
            )
            external_map = SpanListQueryBuilder.pivot_eval_results(
                eval_result.data,
                key_by_trace=True,
                count_mode=True,
                output_types=eval_output_types,
                declared_choices=eval_declared_choices,
            )
            target_types, observed_labels = count_column_metadata(
                eval_result.data, external_map, eval_output_types
            )
            eval_target_types.update(target_types)
            eval_observed_choice_labels.update(observed_labels)
            # Every copy gets the pivot; the table below keeps only the
            # columns of configs owned by the row's project.
            value = {
                app_identity: values
                for external_key, values in external_map.items()
                for app_identity in app_identities_by_external.get(external_key, ())
            }
            return _stats(value, eval_result.data, True)

        def _fetch_annotations():
            if not (span_entities and annotation_label_ids):
                return _stats({}, [], False)
            ann_query, ann_params = builder.build_annotation_query(
                span_ids,
                created_after=page_min_created_at,
                span_entities=span_entities,
            )
            if not ann_query:
                return _stats({}, [], False)
            ann_result = analytics.execute_ch_query(
                ann_query,
                ann_params,
                timeout_ms=read_deadline.remaining_ms(SPAN_LIST_ENRICHMENT_TIMEOUT_MS),
                settings=SPAN_LIST_SINGLE_WORKER_READ_SETTINGS,
            )
            value = _span_page_annotation_map(
                ann_result.data, label_types, app_identities_by_external
            )
            return _stats(value, ann_result.data, True)

        def _fetch_end_users():
            if not end_user_ids:
                return _stats({}, [], False)
            value = resolve_end_user_fields(
                end_user_ids,
                project_ids={
                    str(row["project_id"])
                    for row in result.data
                    if row.get("end_user_id") and row.get("project_id")
                },
                timeout_ms=read_deadline.remaining_ms(SPAN_LIST_ENRICHMENT_TIMEOUT_MS),
                settings=SPAN_LIST_SINGLE_WORKER_READ_SETTINGS,
            )
            return _stats(value, list(value.items()), True)

        # Each row's trace, for the recording gate below: a span is served as
        # its whole trace is, decided by every physical row of the trace with
        # one evidence read for the page (``read_trace_evidence``).
        page_traces = [
            (
                (str(row["project_id"]), str(row["trace_id"]))
                if row.get("project_id") and row.get("trace_id")
                else None
            )
            for row in result.data
        ]
        trace_keys = list(dict.fromkeys(filter(None, page_traces)))
        # Only a call of the request's organization is ever withheld, so the
        # page's traces are read where it has any simulation call, or is
        # unknown (asked here on the request thread, once per request, the CSV
        # export's pages included), and the read then starts beside the
        # content read; elsewhere only where a row of the page names a call or
        # a simulation mark (read from the page's content, below). A provider
        # call id alone names no call of an organization with none.
        from simulate.utils.recording_visibility import organization_has_calls
        from tracer.services.simulation_recordings import (
            recording_lookups,
            request_organization,
            request_recording_memo,
        )

        organization_may_link = False
        recording_memo = request_recording_memo(request)
        if trace_keys:
            with recording_lookups():
                organization_may_link = organization_has_calls(
                    request_organization(request), recording_memo
                )

        def _fetch_trace_evidence(
            content_future: concurrent.futures.Future[Any],
        ) -> tuple[Any, int, int, int]:
            # Looked up when the read runs, so a stand-in for the executor is
            # seen here. Statements only: no Postgres lookup runs in the pool.
            from tracer.services import simulation_recordings

            if not trace_keys:
                return _stats(None, [], False)
            if not organization_may_link:
                content = content_future.result(
                    timeout=read_deadline.remaining_ms() / 1000
                )[0]
                # A row whose resource paths hold a simulation mark starts the
                # read as well (its flag is never served); the read decides.
                if not any(
                    row.get("has_resource_mark") for row in content or ()
                ) and not simulation_recordings.spans_name_a_link(
                    (
                        (merged_row_span_attributes(row), row.get("metadata"))
                        for row in content or ()
                    ),
                    provider_ids=False,
                ):
                    # Not read: each row is gated by its own links.
                    return _stats(None, [], False)
            # Statements sent and rows they returned: one row per trace.
            sent: list[list[dict[str, Any]]] = []

            def _execute(
                query: str,
                params: dict[str, Any],
                statement_settings: dict[str, Any],
                timeout_ms: int,
            ) -> list[dict[str, Any]]:
                rows = simulation_recordings.evidence_execute(
                    query, params, statement_settings, timeout_ms
                )
                sent.append(rows)
                return rows

            # Its own statements, settings and per-request memo, under what is
            # left of the list's wall; a failure or a trace the read finds no
            # row of raises ``TraceEvidenceUnavailable``.
            value = simulation_recordings.read_trace_evidence(
                trace_keys,
                execute=_execute,
                deadline=read_deadline,
                memo=recording_memo,
            )
            rows = [row for statement in sent for row in statement]
            payload = len(
                json.dumps(
                    rows, default=str, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
            )
            return value, len(sent), len(rows), payload

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=6)
        content_future = pool.submit(_fetch_content)
        future_names = {
            content_future: "content",
            pool.submit(_fetch_count): "count",
            pool.submit(_fetch_evals): "evals",
            pool.submit(_fetch_annotations): "annotations",
            pool.submit(_fetch_end_users): "end_users",
            pool.submit(_fetch_trace_evidence, content_future): "trace_evidence",
        }
        completed: dict[str, tuple[Any, int, int, int]] = {}
        try:
            wait_seconds = read_deadline.remaining_ms() / 1000
            for future in concurrent.futures.as_completed(
                future_names, timeout=wait_seconds
            ):
                completed[future_names[future]] = future.result()
            read_deadline.remaining_ms()
        except (concurrent.futures.TimeoutError, ReadDeadlineExceeded) as exc:
            logger.warning(
                "span_list_enrichment_deadline_exceeded",
                error_type=type(exc).__name__,
                page_number=page_number,
            )
            return self._span_list_503(
                _SpanListFailure.from_read_error(exc, "enrichment")
            )
        except TraceEvidenceUnavailable as exc:
            # No recording verdict was reached for the page's traces: the page
            # is unavailable, never served without one.
            logger.warning(
                "span_list_trace_evidence_unavailable",
                error_type=type(exc).__name__,
                project_id=str(project_id) if project_id else None,
                page_number=page_number,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Span data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as exc:
            logger.warning(
                "span_list_enrichment_failed",
                error_type=type(exc).__name__,
                page_number=page_number,
            )
            if not (is_read_budget_error(exc) or is_clickhouse_query_error(exc)):
                raise
            return self._span_list_503(
                _SpanListFailure.from_read_error(exc, "enrichment")
            )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        if set(completed) != set(future_names.values()):
            raise AssertionError("span enrichment futures did not all complete")

        for _value, phase_queries, phase_rows, phase_bytes in completed.values():
            query_count += phase_queries
            query_rows_returned += phase_rows
            query_result_payload_bytes += phase_bytes

        content_rows = completed["content"][0]
        total_count = completed["count"][0]
        eval_map = completed["evals"][0]
        annotation_map = completed["annotations"][0]
        end_user_map = completed["end_users"][0]
        trace_evidence = completed["trace_evidence"][0]
        if span_identities and len(content_rows) < len(span_identities):
            logger.warning(
                "span_list_content_replay_incomplete",
                returned=len(content_rows),
                requested=len(span_identities),
            )
            return self._span_list_503(_SpanListFailure("content_replay_incomplete"))

        # Phase 1b merge: input/output/attributes_extra AND the typed attr maps
        # (attrs_string/attrs_number/attrs_bool) onto the page rows. The typed
        # maps are read by flatten_span_attributes_into_entry() below to populate
        # custom span-attribute columns — build_content_query fetches them, so
        # dropping them here renders every typed-map custom column empty. Use the
        # shared helper (null-safe factory defaults for the map keys), matching
        # the trace-list read path.
        if not _merge_span_page_content(
            result.data,
            content_rows,
            builder=builder,
            keys=(
                "input",
                "output",
                "tags",
                "attributes_extra",
                "attrs_string",
                "attrs_number",
                "attrs_bool",
                # Read only for the simulation call link the recording gate
                # below reads; not served.
                "metadata",
            ),
        ):
            return self._span_list_503(
                _SpanListFailure("content_replay_incomplete"),
                "Span data changed during hydration. Please retry.",
            )

        _overlay_saved_span_list_tags(
            result.data, analytics=analytics, project_id=project_id
        )

        self._span_list_phase = "response"
        # Build column config (from PG config tables)
        column_config = get_default_span_config(include_user_fields=True)
        column_config = update_column_config_based_on_eval_config(
            column_config,
            eval_configs,
            skip_choices=True,
            target_types=eval_target_types,
            observed_choice_labels=eval_observed_choice_labels,
            count_mode=True,
        )
        column_config = update_span_column_config_based_on_annotations(
            column_config,
            annotation_labels,
            project_id=None if org_scope else project_id,
            project_ids=org_project_ids if org_scope else None,
        )

        # Batch-resolve end_user UUIDs → (user_id, user_id_type, user_id_hash)
        # so each row can surface the human-readable user identifier. CH only
        # stores the UUID; the curated display fields live on the v2 `end_users`
        # dimension (its dict). P3b step2 precondition: swap the PG
        # `EndUser.objects.filter(id__in=…)` lookup (which is EMPTY for a net-new
        # user's id — no PG row post-flip) for the SHIPPED, remap-aware
        # `end_user_dict_reader.resolve_end_user_fields`. It resolves each id
        # new→old through `end_user_id_remap` then reads the curated `end_users`
        # fields, so a net-new span's deterministic id (no remap entry → resolves
        # to itself) still yields its `end_users` fields, a straddler's new-id
        # span resolves to the old curated row, and a missing/orphan id → all-None
        # (faithful to the old FK miss). Returns {id (str): {user_id,
        # user_id_type, user_id_hash}}.

        # Spans linked to a simulation call whose run keeps no recordings are
        # served without them, each with its whole trace, as the trace detail
        # serves it; asked once for the page, on the request thread. A
        # withheld trace's rows are served in strict mode, no URL at all.
        # Their attributes are withheld before the custom columns cut them to
        # a preview. No row carries an attachment reference, on any trace.
        from simulate.utils.recording_visibility import (
            without_attachment_attributes,
            without_attachment_references,
        )
        from tracer.services.simulation_recordings import TracePageRecordingGate

        # Each row's link is read by the resolver every surface shares, its
        # metadata included where the row carries it. A trace is decided by
        # every physical row of it, with the evidence read above
        # (``_fetch_trace_evidence``), the page's rows and its root included;
        # where it did not run (``None``), by each row's own links. Lookups
        # are shared by the pages of one request (the CSV export).
        page_attributes = [merged_row_span_attributes(row) for row in result.data]
        recording_gate = TracePageRecordingGate(
            request_organization(request),
            page_attributes,
            page_traces,
            span_metadata=[row.get("metadata") for row in result.data],
            evidence=trace_evidence,
            memo=recording_memo,
        )

        # Format response matching PG format
        table_data = []
        for row, span_attributes, page_trace in zip(
            result.data, page_attributes, page_traces, strict=True
        ):
            span_id = str(row.get("id", ""))
            span_entity = (
                str(row.get("project_id", "")),
                str(row.get("trace_id", "")),
                span_id,
            )
            cost = row.get("cost")
            eu = (
                end_user_map.get(str(row.get("end_user_id")))
                if row.get("end_user_id")
                else None
            )
            entry = {
                "project_id": str(row.get("project_id", "")),
                "span_id": span_id,
                **_span_identity_payload(row),
                "input": bound_observe_list_value(
                    without_attachment_references(row.get("input", ""))
                ),
                "output": bound_observe_list_value(
                    without_attachment_references(row.get("output", ""))
                ),
                "trace_id": str(row.get("trace_id", "")),
                "created_at": row.get("created_at"),
                "node_type": row.get("observation_type", ""),
                "span_name": row.get("name", ""),
                # `eu` is now a {user_id, user_id_type, user_id_hash} dict from
                # `resolve_end_user_fields` (was a PG EndUser instance) — read by
                # key, defaulting to None (the all-None record for a missing id).
                "user_id": eu.get("user_id") if eu else None,
                "user_id_type": eu.get("user_id_type") if eu else None,
                "user_id_hash": eu.get("user_id_hash") if eu else None,
                "start_time": row.get("start_time"),
                "status": row.get("status"),
                "latency_ms": row.get("latency_ms"),
                "total_tokens": row.get("total_tokens"),
                "prompt_tokens": row.get("prompt_tokens"),
                "completion_tokens": row.get("completion_tokens"),
                "model": row.get("model"),
                "provider": row.get("provider"),
                "tags": parse_ingested_tags(row.get("tags")),
                "cost": round(cost, 6) if cost is not None else None,
            }

            # Add eval metrics
            span_evals = eval_map.get(span_entity, {})
            for config in eval_configs:
                # As in the trace list: across projects, a config's column is
                # its own project's score, never another copy's.
                if org_scope and str(config.project_id) != span_entity[0]:
                    continue
                config_id = str(config.id)
                if config_id not in span_evals:
                    continue
                entry[config_id] = span_evals[config_id]

            # Add annotations
            span_annotations = annotation_map.get(span_entity, {})
            for label in annotation_labels:
                label_id = str(label.id)
                if label_id in span_annotations:
                    entry[label_id] = span_annotations[label_id]

            # Include span attributes (typed maps + attributes_extra) for custom columns
            # Omitted attribute_keys keeps every attribute for API clients.
            flatten_span_attributes_into_entry(
                entry,
                row,
                recording_gate.attributes(span_attributes, page_trace),
                keys=validated_data.get("attribute_keys"),
            )
            recording_gate.payload(entry, span_attributes, page_trace)

            # A list row serves no attachment reference, in any column.
            table_data.append(without_attachment_attributes(entry))

        try:
            read_deadline.remaining_ms()
        except ReadDeadlineExceeded as exc:
            logger.warning(
                "span_list_response_deadline_exceeded", page_number=page_number
            )
            return self._span_list_503(
                _SpanListFailure.from_read_error(exc, "response")
            )

        next_cursor = None
        cursor_seen_rows = (
            cursor_state.seen_rows
            if cursor_state is not None
            else page_number * page_size
        ) + len(result.data)
        cursor_has_more = False
        if cursor_enabled and (
            (bounded_page is None and has_more)
            or (
                bounded_page is not None
                and bounded_page.complete
                and bounded_page.has_more
            )
            or (
                bounded_page is not None
                and not bounded_page.complete
                and (
                    bounded_page.has_more
                    or bounded_page.continuation_slice_end is not None
                )
            )
        ):
            window_start, window_end = builder.parse_time_range(filters)
            next_cursor = encode_list_cursor(
                resource="observe_spans",
                scope=cursor_scope,
                query=cursor_query,
                page_size=page_size,
                window_start=window_start,
                window_end=window_end,
                order=_span_cursor_order_for_partial_page(
                    rows=result.data,
                    bounded_page=bounded_page,
                    cursor_state=cursor_state,
                ),
                seen_rows=cursor_seen_rows,
                scan_slice_start=(
                    bounded_page.continuation_slice_start
                    if bounded_page is not None and not bounded_page.has_more
                    else None
                ),
                scan_slice_end=(
                    bounded_page.continuation_slice_end
                    if bounded_page is not None and not bounded_page.has_more
                    else None
                ),
                scan_before_start_time=(
                    bounded_page.continuation_before_start_time
                    if bounded_page is not None and not bounded_page.has_more
                    else None
                ),
                scan_before_id=(
                    bounded_page.continuation_before_id
                    if bounded_page is not None and not bounded_page.has_more
                    else None
                ),
            )
            cursor_has_more = True

        metadata = {"total_rows": total_count}
        if any(is_span_bookmark_filter(item) for item in filters):
            metadata["bookmark_filter_truncated"] = builder.bookmark_filter_truncated
        if bounded_page is not None:
            public_chunk_complete = bounded_chunk_complete(
                read_complete=bounded_page.complete,
                cursor_has_more=cursor_has_more,
                published_rows=len(bounded_page.rows),
            )
            metadata.update(
                {
                    "total_rows_is_lower_bound": True,
                    "has_more": cursor_has_more,
                    "query_complete": public_chunk_complete,
                    "query_status": (
                        "complete" if public_chunk_complete else bounded_page.status
                    ),
                    "query_error_code": (
                        None if public_chunk_complete else bounded_page.error_code
                    ),
                    "query_elapsed_ms": round(read_deadline.elapsed_ms(), 3),
                    "query_count": query_count,
                    "query_rows_returned": query_rows_returned,
                    "query_result_payload_bytes": query_result_payload_bytes,
                    **list_page_exactness(complete=public_chunk_complete),
                }
            )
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
        if metadata.get(
            "total_rows_is_lower_bound"
        ) and exact_total_explicitly_required(
            request,
            validated_data,
            allow_exact_cursor_lower_bound=True,
        ):
            # Retrying the same request does the same read and fails the same
            # way, so say how to get an answer instead of asking for a retry.
            return self._span_list_503(
                _SpanListFailure("strict_total_refused"),
                message=EXACT_TOTAL_UNAVAILABLE_MESSAGE,
                code=EXACT_TOTAL_UNAVAILABLE_CODE,
            )
        if project_id:
            filter_evidence = applied_filter_attestation(
                project_id=project_id,
                observe_type="span",
                filters=attested_filters,
            )
            if filter_evidence["query_applied_filter_count"]:
                metadata.update(filter_evidence)
        response = {
            "metadata": metadata,
            "table": table_data,
            "config": column_config,
        }
        if for_agent(request) and not bounded_export:
            response = list_page(
                response,
                SPAN,
                query=validated_data,
                names={
                    str(item.id): item.name  # type: ignore[attr-defined]
                    for item in (*eval_configs, *annotation_labels)
                },
                output_types=eval_output_types,
                window=builder.parse_time_range(filters),
            )

        return self._gm.success_response(response)

    def _list_spans_non_observe_clickhouse(
        self,
        request,
        project_version_id,
        project_version,
        analytics,
        validated_data,
        *,
        read_deadline=None,
    ):
        """List prompt-version/eval-task spans from direct-write ClickHouse 25."""
        from tracer.services.clickhouse.query_builders import SpanListQueryBuilder

        filters = validated_data.get("filters", [])
        page_number = validated_data.get("page_number", 0)
        page_size = validated_data.get("page_size", 30)

        project_id = str(project_version.project_id)
        read_deadline = read_deadline or ReadDeadline.start(SPAN_LIST_WALL_DEADLINE_MS)
        filters = resolve_session_filter_values(
            filters,
            project_ids=[project_id],
            analytics=analytics,
            deadline=read_deadline,
        )

        if _span_filtered_page_depth_exceeded(filters, page_number, page_size):
            logger.info(
                "prototype_span_list_page_depth_exceeded_preflight",
                page_number=page_number,
                page_size=page_size,
            )
            return self._gm.custom_error_response(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                PAGE_DEPTH_EXCEEDED_MESSAGE,
                code=PAGE_DEPTH_EXCEEDED_CODE,
            )

        # Configuration metadata stays in PG; telemetry presence is CH-only.
        # The former EvalLogger→ObservationSpan PG join is empty/stale after
        # direct-write cutover and silently removed eval columns from this
        # task/prompt-version list.
        project_configs = list(
            CustomEvalConfig.objects.filter(
                project_id=project_id, deleted=False
            ).select_related("eval_template")
        )
        candidate_ids = [str(config.id) for config in project_configs]
        ids_with_data: set[str] = set()
        if candidate_ids:
            window_days = SpanListQueryBuilderV2.window_days_covering(filters)
            cache_key = (
                "span_list_non_observe_eval_cfgs:"
                + hashlib.sha256(
                    (
                        project_id
                        + "|"
                        + ",".join(sorted(candidate_ids))
                        + f"|w={window_days}"
                    ).encode()
                ).hexdigest()
            )
            cached_ids = django_cache.get(cache_key)
            if cached_ids is not None:
                ids_with_data = set(cached_ids)
            else:
                ids_with_data = set(
                    analytics.get_eval_config_ids_with_data_ch(
                        project_id,
                        timeout_ms=read_deadline.remaining_ms(
                            SPAN_LIST_ENRICHMENT_TIMEOUT_MS
                        ),
                        candidate_config_ids=candidate_ids,
                        window_days=window_days,
                    )
                )
                django_cache.set(cache_key, list(ids_with_data), timeout=120)
        eval_configs = [
            config for config in project_configs if str(config.id) in ids_with_data
        ]
        eval_config_ids = [str(c.id) for c in eval_configs]

        # Labels can be project-local or org/shared labels that are referenced
        # by span scores. Use the score-backed helper so span columns and
        # annotation filters match the actual data returned from ClickHouse.
        annotation_labels = get_annotation_labels_for_project(project_id)
        annotation_label_ids = [str(lbl.id) for lbl in annotation_labels]
        label_types = {str(lbl.id): lbl.type for lbl in annotation_labels}

        builder = SpanListQueryBuilderV2(
            project_id=project_id,
            filters=filters,
            page_number=page_number,
            page_size=page_size,
            eval_config_ids=eval_config_ids,
            annotation_label_ids=annotation_label_ids,
            project_version_id=str(project_version_id),
        )

        # Phase 1: Paginated spans (light columns — no input/output). Filtered
        # task/prompt-version reads use the same bounded, latest-state reader as
        # Observe. The project-version predicate is compiled into both the seed
        # and exact classifier, so this path never widens to the whole project.
        bounded_page = None
        bounded_error_code = builder.bounded_filter_degraded_error_code()
        if bounded_error_code == "unsupported_filter_shape":
            raise UnsupportedFilterShapeError(
                "Span filter cannot be evaluated by the bounded list reader"
            )
        if builder.supports_bounded_filter_scan():
            from tracer.selectors.trace_filter_reads import read_bounded_filter_page
            from tracer.services.clickhouse.query_service import QueryResult

            bounded_page = read_bounded_filter_page(
                builder=builder,
                analytics=analytics,
                filters=filters,
                key_field="id",
                page_number=page_number,
                page_size=page_size,
                deadline_ms=read_deadline.remaining_ms(4_500),
            )
            if not bounded_page.complete:
                if bounded_page.error_code == PAGE_DEPTH_EXCEEDED_CODE:
                    logger.info(
                        "prototype_span_list_page_depth_exceeded",
                        page_number=page_number,
                        page_size=page_size,
                    )
                    return self._gm.custom_error_response(
                        status.HTTP_422_UNPROCESSABLE_ENTITY,
                        PAGE_DEPTH_EXCEEDED_MESSAGE,
                        code=PAGE_DEPTH_EXCEEDED_CODE,
                    )
                logger.warning(
                    "non_observe_span_list_bounded_read_incomplete",
                    page_number=page_number,
                    error_code=bounded_page.error_code,
                )
                return self._span_list_503(
                    _SpanListFailure.from_failed_attempt(bounded_page.terminal_failure),
                    "Filtered span data is temporarily unavailable. Please retry.",
                )
            result = QueryResult(
                data=bounded_page.rows,
                row_count=len(bounded_page.rows),
                backend_used="clickhouse",
                query_time_ms=bounded_page.elapsed_ms,
            )
        elif not bounded_error_code:
            query, params = builder.build()
            result = analytics.execute_ch_query(
                query,
                params,
                timeout_ms=read_deadline.remaining_ms(SPAN_LIST_CANDIDATE_DEADLINE_MS),
            )
            result.data, _has_more = paginate_deduped(
                result.data,
                _span_page_dedup_fields(result.data, builder),
                page_number,
                page_size,
            )
        else:
            return self._span_list_503(
                _SpanListFailure("filter_unsupported"),
                "Filtered span data is temporarily unavailable. Please retry.",
            )

        # Phase 1b: Fetch input/output for the page
        self._span_list_phase = "enrichment"
        span_ids = [str(row.get("id", "")) for row in result.data if row.get("id")]
        span_identities, span_entities, app_identities_by_external = (
            _span_page_identity_sets(
                result.data,
                default_project_id=project_id,
                builder=builder,
            )
        )
        content_rows: list[dict[str, Any]] = []
        if span_identities:
            content_query, content_params = builder.build_content_query(
                span_ids, span_identities=span_identities
            )
            content_result = None
            if content_query:
                content_result = analytics.execute_ch_query(
                    content_query,
                    content_params,
                    timeout_ms=read_deadline.remaining_ms(
                        SPAN_LIST_ENRICHMENT_TIMEOUT_MS
                    ),
                )
            if content_result is not None:
                merge_keys: tuple[str, ...] = (
                    "input",
                    "output",
                    "tags",
                    "metadata",
                    "attributes_extra",
                    "attrs_string",
                    "attrs_number",
                    "attrs_bool",
                )
                content_rows = list(content_result.data or ())
                if not _merge_span_page_content(
                    result.data,
                    content_rows,
                    builder=builder,
                    keys=merge_keys,
                ):
                    return self._span_list_503(
                        _SpanListFailure("content_replay_incomplete"),
                        "Span data changed during hydration. Please retry.",
                    )

        _overlay_saved_span_list_tags(
            result.data, analytics=analytics, project_id=project_id
        )

        # A bounded filtered read intentionally reports the proven lower bound;
        # re-running the old full-window count would reintroduce the timeout the
        # bounded path avoids. Unfiltered reads retain their exact count.
        if bounded_page is not None:
            total_count = bounded_page.total_rows_lower_bound
        else:
            count_query, count_params = builder.build_count_query()
            count_result = analytics.execute_ch_query(
                count_query,
                count_params,
                timeout_ms=read_deadline.remaining_ms(SPAN_LIST_ENRICHMENT_TIMEOUT_MS),
            )
            total_count = (
                count_result.data[0].get("total", 0) if count_result.data else 0
            )

        # Phase 2: Eval scores
        eval_map = {}
        if span_entities and eval_config_ids:
            eval_query, eval_params = builder.build_eval_query(
                span_ids, span_entities=span_entities
            )
            if eval_query:
                eval_result = analytics.execute_ch_query(
                    eval_query,
                    eval_params,
                    timeout_ms=read_deadline.remaining_ms(5_000),
                )
                external_map = SpanListQueryBuilder.pivot_eval_results(
                    eval_result.data,
                    key_by_trace=True,
                    # Same type source as the trace list and session detail.
                    output_types={
                        str(config.id): (
                            derive_output_type(config.eval_template)
                            if config.eval_template
                            else None
                        )
                        for config in eval_configs
                    },
                )
                eval_map = {
                    app_identity: values
                    for external_key, values in external_map.items()
                    for app_identity in app_identities_by_external.get(external_key, ())
                }

        # Phase 3: Annotations
        annotation_map = {}
        if span_entities and annotation_label_ids:
            ann_query, ann_params = builder.build_annotation_query(
                span_ids, span_entities=span_entities
            )
            if ann_query:
                ann_result = analytics.execute_ch_query(
                    ann_query,
                    ann_params,
                    timeout_ms=read_deadline.remaining_ms(5_000),
                )
                annotation_map = _span_page_annotation_map(
                    ann_result.data, label_types, app_identities_by_external
                )

        self._span_list_phase = "response"
        # Build column config
        column_config = get_default_span_config()
        column_config = update_column_config_based_on_eval_config(
            column_config, eval_configs
        )
        column_config = update_span_column_config_based_on_annotations(
            column_config, annotation_labels, project_id=project_id
        )

        # Recording gate matching list_spans_observe: decide each span by every
        # stored physical row of its trace, reading has_resource_mark from the
        # unmerged content rows before payload assembly.
        # No list row serves an attachment reference in its content.
        from simulate.utils.recording_visibility import (
            organization_has_calls,
            without_attachment_references,
        )
        from tracer.services import simulation_recordings
        from tracer.services.simulation_recordings import (
            TracePageRecordingGate,
            recording_lookups,
            request_organization,
            request_recording_memo,
        )

        page_traces = [
            (
                (str(row["project_id"]), str(row["trace_id"]))
                if row.get("project_id") and row.get("trace_id")
                else None
            )
            for row in result.data
        ]
        trace_keys = list(dict.fromkeys(filter(None, page_traces)))
        recording_memo = request_recording_memo(request)
        organization = request_organization(request)
        page_attributes = [merged_row_span_attributes(row) for row in result.data]
        trace_evidence = None
        if trace_keys:
            with recording_lookups():
                organization_may_link = organization_has_calls(
                    organization, recording_memo
                )
            needs_evidence = (
                organization_may_link
                or any(row.get("has_resource_mark") for row in content_rows)
                or simulation_recordings.spans_name_a_link(
                    (
                        (attrs, row.get("metadata"))
                        for attrs, row in zip(page_attributes, result.data, strict=True)
                    ),
                    provider_ids=False,
                )
            )
            if needs_evidence:
                trace_evidence = simulation_recordings.read_trace_evidence(
                    trace_keys,
                    execute=simulation_recordings.evidence_execute,
                    deadline=read_deadline,
                    memo=recording_memo,
                )

        recording_gate = TracePageRecordingGate(
            organization,
            page_attributes,
            page_traces,
            span_metadata=[row.get("metadata") for row in result.data],
            evidence=trace_evidence,
            memo=recording_memo,
        )

        # Format response matching PG format
        table_data = []
        for row, span_attributes, page_trace in zip(
            result.data, page_attributes, page_traces, strict=True
        ):
            span_id = str(row.get("id", ""))
            span_entity = (
                str(row.get("project_id", "")),
                str(row.get("trace_id", "")),
                span_id,
            )
            entry = {
                "project_id": str(row.get("project_id", "")),
                "node_type": row.get("observation_type", ""),
                "span_id": span_id,
                **_span_identity_payload(row),
                "input": without_attachment_references(row.get("input", "")),
                "output": without_attachment_references(row.get("output", "")),
                "trace_id": str(row.get("trace_id", "")),
                "span_name": row.get("name", ""),
                "start_time": row.get("start_time"),
                "status": row.get("status"),
                "tags": parse_ingested_tags(row.get("tags")),
            }

            # Add eval metrics
            span_evals = eval_map.get(span_entity, {})
            for config in eval_configs:
                config_id = str(config.id)
                if config_id not in span_evals:
                    continue
                val = span_evals[config_id]
                if isinstance(val, dict) and (
                    isinstance(val.get("status"), str) or val.get("error")
                ):
                    # Lifecycle marker — loading/pending/skipped or errored.
                    entry[config_id] = val
                elif (
                    isinstance(val, dict)
                    and not val.get("error")
                    and not val.get("score")
                    and val
                ):
                    for choice, pct in val.items():
                        entry[f"{config_id}**{choice}"] = pct
                elif isinstance(val, dict):
                    entry[config_id] = val.get("score")
                else:
                    entry[config_id] = val

            # Add annotations
            span_annotations = annotation_map.get(span_entity, {})
            for label in annotation_labels:
                label_id = str(label.id)
                if label_id in span_annotations:
                    entry[label_id] = span_annotations[label_id]

            recording_gate.payload(entry, span_attributes, page_trace)

            table_data.append(entry)

        metadata = {"total_rows": total_count}
        if bounded_page is not None:
            metadata.update(
                {
                    "total_rows_is_lower_bound": True,
                    "has_more": bounded_page.has_more,
                    "query_complete": bounded_page.complete,
                    "query_status": bounded_page.status,
                    "query_error_code": bounded_page.error_code,
                    "query_elapsed_ms": round(bounded_page.elapsed_ms, 3),
                    "query_count": bounded_page.query_count,
                    "query_rows_returned": bounded_page.rows_returned,
                    "query_result_payload_bytes": bounded_page.result_payload_bytes,
                    **list_page_exactness(complete=bounded_page.complete),
                }
            )
        if metadata.get(
            "total_rows_is_lower_bound"
        ) and exact_total_explicitly_required(request, validated_data):
            return self._span_list_503(
                _SpanListFailure("strict_total_refused"),
                EXACT_TOTAL_REFUSED_NO_CURSOR_MESSAGE,
            )

        response = {
            "column_config": column_config,
            "metadata": metadata,
            "table": table_data,
        }

        return self._gm.success_response(response)

    # The POST body carries graph filters only and the handler writes nothing,
    # so workspace Viewers may call it.
    @read_only_post
    @bounded_graph_action_request(resource="span_graph")
    @validated_request(
        query_serializer=ObserveGraphDataQuerySerializer,
        request_serializer=ObserveGraphDataRequestSerializer,
        responses={
            200: ObserveGraphDataResponseSerializer,
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["post"])
    def get_graph_methods(self, request, *args, **kwargs):
        """
        Fetch data for the observe graph with optimized queries
        """
        deadline = kwargs.pop("_graph_action_deadline", None)
        deadline = deadline or start_graph_action_deadline()

        def finish(response):
            return finish_graph_action_response(deadline, response)

        try:
            body = request.validated_data
            refresh = request.validated_query_data.get("refresh", False)
            project_id = str(body["project_id"])

            try:
                with graph_action_postgres_budget(deadline):
                    project = Project.objects.get(
                        _project_workspace_scope_q(self.request, project_prefix=""),
                        id=project_id,
                        organization=_get_request_organization(request),
                    )
            except Project.DoesNotExist:
                return finish(
                    self._gm.bad_request("Project not found or access denied")
                )
            if project.trace_type != "observe":
                return finish(self._gm.bad_request("Project should be of type observe"))

            filters = bind_request_my_annotations_principal(
                request,
                body["filters"],
            )
            filters = graph_execution_filters(filters)
            evidence_filters = filters
            _property = body["property"]
            interval = body["interval"]
            req_data_config = body["req_data_config"]
            try:
                validate_property_graph_namespace(
                    req_data_config.get("property_id"),
                    expected_definition_source="spans",
                )
            except ValueError:
                return finish(
                    self._gm.bad_request(
                        "property_id is not valid for this graph endpoint"
                    )
                )

            metric_type = req_data_config.get("type", None)
            if metric_type not in ["EVAL", "ANNOTATION", "SYSTEM_METRIC"]:
                return finish(self._gm.bad_request("Filter property type is not valid"))
            metric_id = req_data_config.get("id", "latency")
            # PostgreSQL remains authoritative for small config metadata and
            # authorization only. Telemetry still comes exclusively from CH25.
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
            elif metric_type == "ANNOTATION":
                try:
                    uuid.UUID(str(metric_id or ""))
                except (ValueError, TypeError, AttributeError):
                    return finish(
                        self._gm.bad_request(
                            "Annotation label is not available for this project"
                        )
                    )
                with graph_action_postgres_budget(deadline):
                    annotation_label_available = (
                        get_annotation_labels_for_project(project_id)
                        .filter(id=metric_id)
                        .exists()
                    )
                if not annotation_label_available:
                    return finish(
                        self._gm.bad_request(
                            "Annotation label is not available for this project"
                        )
                    )

            # CH-only path post-migration. D-027: the previous PG fallback
            # (ObservationSpan.objects.filter + per-config eval-metric
            # annotations + Score subqueries + Python pivot, ~270 LOC) was
            # deleted. SPAN_GRAPH is served by the three CH helpers
            # (fetch_system_metric_graph_ch / fetch_eval_graph_ch /
            # fetch_annotation_graph_ch).
            # Spans/traces are direct-write CH25 only. Use the process-wide V2
            # pool and return a typed unavailable response on bounded read
            # failure; never rebuild telemetry from stale PostgreSQL rows.
            analytics = V2AnalyticsQueryService()
            workspace_id = getattr(getattr(request, "workspace", None), "id", None)
            # A request that resolved no workspace queues no graph refresh.
            graph_organization_id: str | None = (
                str(project.organization_id)
                if workspace_id and getattr(project, "organization_id", None)
                else None
            )
            try:
                try:
                    filters = resolve_session_filter_values(
                        filters,
                        project_ids=[project_id],
                        analytics=analytics,
                        deadline=deadline,
                    )
                except (DatabaseError, ReadDeadlineExceeded) as exc:
                    raise GraphActionUnavailable(
                        "Graph action session filter lookup unavailable"
                    ) from exc
                if metric_type == "SYSTEM_METRIC":
                    graph = fetch_system_metric_graph_ch(
                        analytics=analytics,
                        project_id=project_id,
                        filters=filters,
                        interval=interval,
                        metric_id=metric_id,
                        observe_type="span",
                        refresh=refresh,
                        organization_id=graph_organization_id,
                        workspace_id=str(workspace_id) if workspace_id else None,
                        timeout_ms=graph_action_remaining_ms(deadline),
                    )
                elif metric_type == "EVAL":
                    graph = fetch_eval_graph_ch(
                        analytics=analytics,
                        project_id=project_id,
                        filters=filters,
                        interval=interval,
                        req_data_config=req_data_config,
                        observe_type="span",
                        refresh=refresh,
                        organization_id=graph_organization_id,
                        workspace_id=str(workspace_id) if workspace_id else None,
                        timeout_ms=graph_action_remaining_ms(deadline),
                    )
                else:
                    graph = fetch_annotation_graph_ch(
                        analytics=analytics,
                        project_id=project_id,
                        filters=filters,
                        interval=interval,
                        req_data_config=req_data_config,
                        observe_type="span",
                        refresh=refresh,
                        organization_id=graph_organization_id,
                        workspace_id=str(workspace_id) if workspace_id else None,
                        timeout_ms=graph_action_remaining_ms(deadline),
                    )
                graph.update(
                    graph_query_evidence(
                        project_id=project_id,
                        observe_type="span",
                        filters=evidence_filters,
                    )
                )
                graph = enforce_exact_graph_data_contract(graph)
                if not graph_payload_is_publishable(
                    graph,
                    allow_sampled=False,
                ):
                    return finish(
                        self._gm.custom_error_response(
                            status.HTTP_503_SERVICE_UNAVAILABLE,
                            "Graph data is temporarily unavailable. Please retry.",
                            code="service_unavailable",
                        )
                    )
                return finish(self._gm.success_response(graph))
            except Exception as exc:
                if (
                    isinstance(exc, BoundedGraphReadError)
                    and exc.error_code == "runtime_read_too_large"
                ):
                    return finish(
                        self._gm.custom_error_response(
                            status.HTTP_503_SERVICE_UNAVAILABLE,
                            "Too many skill matches. Narrow the graph's time range or filters.",
                            code=exc.error_code,
                        )
                    )
                if not (
                    isinstance(exc, BoundedGraphReadError)
                    or is_clickhouse_api_read_unavailable_error(exc)
                ):
                    # A programming defect is not a successful degraded graph.
                    # Re-raise into the outer sanitized handler, which records
                    # the traceback without exposing it in the API response.
                    raise
                logger.warning(
                    "span_graph_query_unavailable",
                    project_id=project_id,
                    metric_type=metric_type,
                    metric_id=metric_id,
                    error_type=type(exc).__name__,
                )
                return finish(
                    self._gm.custom_error_response(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Graph data is temporarily unavailable. Please retry.",
                        code="service_unavailable",
                    )
                )

        except GraphActionUnavailable:
            logger.warning(
                "span_graph_action_deadline_exceeded",
                project_id=str(
                    getattr(request, "validated_data", {}).get("project_id", "")
                ),
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Graph data is temporarily unavailable. Please retry.",
                code="service_unavailable",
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
            logger.exception(
                "span_graph_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Graph data could not be loaded",
                code="server_error",
            )

    @validated_request(
        query_serializer=ObservationAttributeListQuerySerializer,
        responses={
            200: ObservationAttributeListResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"])
    def get_span_attributes_list(self, request, *args, **kwargs):
        """Distinct span_attributes keys for a project (spans surface).

        Query params:
            filters: JSON {"project_id": "<uuid>"} (required)

        Returns:
            List of attribute key strings.
        """
        project_id = request.validated_query_data["filters"]["project_id"]
        exact_key = request.validated_query_data.get("q")
        if not self._attribute_project_for_request(request, project_id):
            return self._gm.not_found("Project not found")

        selector = AttributeReadSelector(
            typed_only=True,
            json_attribute_mode="structured",
        )
        try:
            keys, metadata = self._get_span_attribute_inventory(
                project_id,
                selector=selector,
                exact_key=exact_key,
            )
            if not self._attribute_metadata_allows_success(
                metadata,
                has_verified_results=bool(keys),
                allow_empty_sample=exact_key is not None,
            ):
                return self._attribute_read_unavailable_response()
            return self._attribute_list_response(keys, metadata)
        except (InvalidAttributeKey, InvalidAttributeSearch):
            return self._gm.bad_request("Attribute filter configuration is invalid")
        except Exception as exc:
            if isinstance(exc, IncompleteLatestStateReplay) or (
                is_clickhouse_api_read_unavailable_error(exc)
            ):
                logger.warning(
                    "span_attribute_discovery_unavailable",
                    project_id=str(project_id),
                    error_type=type(exc).__name__,
                )
                return self._attribute_read_unavailable_response()
            logger.exception(
                "span_attribute_discovery_failed",
                project_id=str(project_id),
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Span attributes could not be loaded",
                code="server_error",
            )

    @validated_request(
        query_serializer=ObservationAttributeListQuerySerializer,
        responses={
            200: ObservationAttributeListResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"])
    def get_eval_attributes_list(self, request, *args, **kwargs):
        """Attribute paths the EvalPicker exposes per row_type.

        Query params:
            filters: JSON {"project_id": "<uuid>"} (required)
            row_type: spans | traces | sessions (default spans;
                      voiceCalls aliases to spans)

        Returns:
            spans/voiceCalls: distinct span_attributes keys
            traces:           trace fields + spans.<n> + spans.<n>.<key>
            sessions:         session fields + traces.<i> + traces.<i>.<trace_field>
                              + traces.<i>.spans.<j> + traces.<i>.spans.<j>.<key>

        Indexed positions are sized to the project's observed maxes;
        ordering of ``traces.<i>`` / ``spans.<n>`` slots is decided at
        resolve time (see ``_resolve_session_path`` / ``_resolve_trace_path``).
        """
        project_id = request.validated_query_data["filters"]["project_id"]
        row_type = request.validated_query_data["row_type"]
        exact_key = request.validated_query_data.get("q")
        if not self._attribute_project_for_request(request, project_id):
            return self._gm.not_found("Project not found")

        selector = AttributeReadSelector(
            typed_only=True,
            # Eval field mapping can resolve arbitrary JSON values.  Unlike a
            # filter picker it needs the key even when the value is an object,
            # null, or a JSON-only scalar.
            json_attribute_mode="all",
        )
        try:
            span_attribute_keys, discovery_metadata = (
                self._get_span_attribute_inventory(
                    project_id,
                    selector=selector,
                    exact_key=exact_key,
                )
            )
            if not self._attribute_metadata_allows_success(
                discovery_metadata,
                has_verified_results=bool(span_attribute_keys),
                allow_empty_sample=exact_key is not None,
            ):
                return self._attribute_read_unavailable_response()
            if row_type in ("spans", "voiceCalls"):
                return self._attribute_list_response(
                    span_attribute_keys, discovery_metadata
                )

            cardinality = selector.sample_cardinality(
                [project_id],
                # Trace pickers only need spans-per-trace and must not pay for
                # the targeted session lane. Session pickers explicitly opt in.
                ensure_session_sample=row_type == "sessions",
            )
            cardinality_has_verified_results = cardinality.max_spans_per_trace > 0 and (
                row_type != "sessions" or cardinality.max_traces_per_session > 0
            )
            if not self._attribute_metadata_allows_success(
                cardinality.metadata,
                has_verified_results=cardinality_has_verified_results,
                # A project with no verified session-bearing spans still has
                # valid static session fields (name/bookmarked). Publish those
                # with explicit sample coverage and zero invented
                # ``traces.<n>`` positions. Resource/deadline failures remain
                # degraded and continue to return the sanitized 503 below.
                allow_empty_sample=row_type == "sessions",
            ):
                return self._attribute_read_unavailable_response()
            metadata = merge_read_metadata(discovery_metadata, cardinality.metadata)
            if row_type == "traces":
                paths = self._build_trace_attribute_paths(
                    project_id,
                    span_attribute_keys,
                    max_spans=cardinality.max_spans_per_trace,
                )
                return self._attribute_list_response(paths, metadata)

            if row_type == "sessions":
                paths = self._build_session_attribute_paths(
                    project_id,
                    span_attribute_keys,
                    max_traces=cardinality.max_traces_per_session,
                    max_spans=cardinality.max_spans_per_trace,
                )
                return self._attribute_list_response(paths, metadata)

            return self._gm.bad_request("Unknown row type")
        except (InvalidAttributeKey, InvalidAttributeSearch):
            return self._gm.bad_request("Attribute filter configuration is invalid")
        except Exception as exc:
            if isinstance(exc, IncompleteLatestStateReplay) or (
                is_clickhouse_api_read_unavailable_error(exc)
            ):
                logger.warning(
                    "evaluation_attribute_discovery_unavailable",
                    project_id=str(project_id),
                    row_type=row_type,
                    error_type=type(exc).__name__,
                )
                return self._attribute_read_unavailable_response()
            logger.exception(
                "evaluation_attribute_discovery_failed",
                project_id=str(project_id),
                row_type=row_type,
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Evaluation attributes could not be loaded",
                code="server_error",
            )

    # Trace + session model fields the resolver allow-lists; mirrors the
    # frozensets in tracer.utils.eval. Hand-synced so a model change shows
    # up in both places at review time.
    _TRACE_PUBLIC_FIELDS = (
        "input",
        "output",
        "name",
        "error",
        "tags",
        "metadata",
        "external_id",
    )
    _SESSION_PUBLIC_FIELDS = ("name", "bookmarked")

    # Cap on how many entities to scan when computing observed maxes.
    # Most projects' traces have a few-to-dozens of spans; bounding the
    # sample keeps the path enumeration query cheap.
    _OBSERVED_MAX_SAMPLE_SIZE = 100

    @staticmethod
    def _attribute_metadata_allows_success(
        metadata: AttributeReadMetadata,
        *,
        has_verified_results: bool,
        allow_empty_sample: bool = False,
    ) -> bool:
        """Accept exact reads or an explicitly labelled finite-cap sample only."""

        return metadata.query_complete or (
            (has_verified_results or allow_empty_sample)
            and metadata.query_status == "sampled"
            and metadata.query_error_code == "sample_limit"
        )

    @staticmethod
    def _attribute_read_unavailable_response():
        return GeneralMethods().custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Attribute values are temporarily unavailable. Please retry.",
            code="service_unavailable",
        )

    @staticmethod
    def _attribute_list_response(paths: list[str], metadata: AttributeReadMetadata):
        response = GeneralMethods().success_response(paths)
        response.data.update(metadata.public_payload())
        return response

    @staticmethod
    def _attribute_project_for_request(request, project_id: str):
        project_manager = getattr(Project, "no_workspace_objects", Project.objects)
        return (
            project_manager.filter(
                _project_workspace_scope_q(request, project_prefix=""),
                id=project_id,
                organization=_get_request_organization(request),
                deleted=False,
            )
            .only("id")
            .first()
        )

    @staticmethod
    def _get_span_attribute_inventory(
        project_id: str,
        *,
        selector: AttributeReadSelector,
        exact_key: str | None,
    ) -> tuple[list[str], AttributeReadMetadata]:
        if exact_key is None:
            # Generic pickers need a useful bounded inventory, not a seven-day
            # first statement that can exceed the selector's 500k-row ceiling
            # on dense voice projects. The selector already defines six hours
            # as its production-safe dense segment. Prefer that frozen recent
            # sample; only sparse/empty projects pay for the existing adaptive
            # one-year search below.
            window_end = selector.query_window_end
            recent_read = selector.discover_keys(
                [project_id],
                window_start=window_end - ATTRIBUTE_READ_EXPLICIT_SEGMENT,
                window_end=window_end,
            )
            recent_metadata = recent_read.metadata
            recent_read_is_publishable = recent_metadata.query_complete or (
                recent_metadata.query_status == "sampled"
                and recent_metadata.query_error_code == "sample_limit"
            )
            if recent_read.rows and recent_read_is_publishable:
                # Even an exact six-hour result is only a sample of the
                # endpoint's historical inventory. Keep that coverage honest
                # instead of presenting it as a complete all-time key list.
                sampled_metadata = replace(
                    recent_metadata,
                    query_complete=False,
                    query_status="sampled",
                    query_error_code="sample_limit",
                )
                return [row.key for row in recent_read.rows], sampled_metadata

        read = selector.discover_keys([project_id], exact_key=exact_key)
        return [row.key for row in read.rows], read.metadata

    def _get_span_attribute_keys(self, project_id: str) -> list:
        """Project's distinct span_attributes keys, sourced from CH.

        Single source for both ``get_span_attributes_list`` (which wraps
        it in a DRF response) and the trace + session path builders.

        CH returns ``[{"key": ..., "type": ...}, ...]`` (spans picker
        renders type chips); the trace + session path builders need
        bare strings. The normalization loop below collapses both
        shapes to ``list[str]`` so callers never see dicts f-stringed
        into paths like ``traces.0.spans.0.{'key': '...', ...}``.

        CH25 close-out (2026-05-26): PG fallback removed alongside the
        routing toggle. Span attribute keys come from the CH ``attrs_*``
        typed-Map indexes (the authoritative inventory).
        """
        analytics = AnalyticsQueryService()
        raw = analytics.get_span_attribute_keys_ch(str(project_id))

        keys = []
        for item in raw or []:
            if isinstance(item, dict):
                k = item.get("key")
                if k:
                    keys.append(k)
            elif isinstance(item, str) and item:
                keys.append(item)
        return keys

    def _max_spans_per_trace(self, project_id: str) -> int:
        """Bounded CH25-only span cardinality sample for legacy callers."""

        return (
            AttributeReadSelector()
            .sample_cardinality([project_id], ensure_session_sample=False)
            .max_spans_per_trace
        )

    def _max_traces_per_session(self, project_id: str) -> int:
        """Bounded CH25-only trace cardinality sample for legacy callers."""

        return (
            AttributeReadSelector()
            .sample_cardinality([project_id])
            .max_traces_per_session
        )

    _SPAN_PUBLIC_FIELDS = (
        "latency_ms",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cost",
        "response_time",
        "model",
        "name",
        "observation_type",
        "status",
        "status_message",
        "provider",
    )

    def _build_trace_attribute_paths(
        self,
        project_id: str,
        span_attribute_keys: list,
        *,
        max_spans: int | None = None,
    ) -> list:
        """Trace-level paths: trace fields + ``spans.<n>`` and
        ``spans.<n>.<key>`` for each index up to the observed max
        spans-per-trace."""
        paths = list(self._TRACE_PUBLIC_FIELDS)
        if max_spans is None:
            max_spans = self._max_spans_per_trace(project_id)
        for i in range(max_spans):
            paths.append(f"spans.{i}")
            for field in self._SPAN_PUBLIC_FIELDS:
                paths.append(f"spans.{i}.{field}")
            for key in span_attribute_keys:
                paths.append(f"spans.{i}.{key}")
        return paths

    def _build_session_attribute_paths(
        self,
        project_id: str,
        span_attribute_keys: list,
        *,
        max_traces: int | None = None,
        max_spans: int | None = None,
    ) -> list:
        """Session-level paths: session fields, the whole conversation
        (``transcript``, and ``transcript_full`` with tool calls) +
        ``traces.<i>`` + ``traces.<i>.<trace_field>`` +
        ``traces.<i>.spans.<j>`` + ``traces.<i>.spans.<j>.<key>`` up to
        the observed max traces-per-session and spans-per-trace."""
        from tracer.utils.eval import (
            SESSION_FULL_TRANSCRIPT_FIELD,
            SESSION_TRANSCRIPT_FIELD,
        )

        paths = [
            *self._SESSION_PUBLIC_FIELDS,
            SESSION_TRANSCRIPT_FIELD,
            SESSION_FULL_TRANSCRIPT_FIELD,
        ]
        if max_traces is None:
            max_traces = self._max_traces_per_session(project_id)
        if max_spans is None:
            max_spans = self._max_spans_per_trace(project_id)
        for i in range(max_traces):
            paths.append(f"traces.{i}")
            for trace_field in self._TRACE_PUBLIC_FIELDS:
                paths.append(f"traces.{i}.{trace_field}")
            for j in range(max_spans):
                paths.append(f"traces.{i}.spans.{j}")
                for field in self._SPAN_PUBLIC_FIELDS:
                    paths.append(f"traces.{i}.spans.{j}.{field}")
                for key in span_attribute_keys:
                    paths.append(f"traces.{i}.spans.{j}.{key}")
        return paths

    @action(detail=False, methods=["get"])
    def get_observation_span_fields(self, request, *args, **kwargs):
        try:
            # Get fields from observation span model
            fields = []
            for field in ObservationSpan._meta.get_fields():
                field_type = field.get_internal_type()

                # Map Django field types to DataTypeChoices
                if field_type == "JSONField":
                    field_type = DataTypeChoices.JSON.value
                elif field_type == "CharField" or field_type == "TextField":
                    field_type = DataTypeChoices.TEXT.value
                elif field_type == "BooleanField":
                    field_type = DataTypeChoices.BOOLEAN.value
                elif field_type == "IntegerField":
                    field_type = DataTypeChoices.INTEGER.value
                elif field_type == "FloatField" or field_type == "DecimalField":
                    field_type = DataTypeChoices.FLOAT.value
                elif field_type == "ArrayField":
                    field_type = DataTypeChoices.ARRAY.value
                elif field_type == "DateTimeField":
                    field_type = DataTypeChoices.DATETIME.value
                else:
                    field_type = DataTypeChoices.OTHERS.value

                fields.append({"name": field.name, "type": field_type})

            # Add virtual fields exposed via ClickHouse export (not model fields)
            fields.append({"name": "child_spans", "type": DataTypeChoices.JSON.value})
            fields.append({"name": "session_id", "type": DataTypeChoices.TEXT.value})

            return self._gm.success_response(fields)

        except Exception as exc:
            logger.exception(
                "observation_span_fields_failed", error_type=type(exc).__name__
            )
            return self._gm.bad_request("Observation span fields could not be loaded")

    _EVAL_DETAIL_PG_SPAN_CAP = 5000
    _ZERO_UUID = "00000000-0000-0000-0000-000000000000"

    def _gate_eval_detail_payload(
        self,
        payload,
        *,
        observation_span_id,
        project_id,
        trace_id,
    ):
        """Apply trace recording rules over every stored row of the span's trace.

        A trace whose PostgreSQL sibling rows exceed the per-request bound is
        served in strict mode, as the evidence read serves a trace over its
        bound. Fails closed when the trace cannot be identified, or when the
        recording evidence read or a lookup fails or runs past its statement
        timeout.
        """
        from django.db.utils import ProgrammingError

        from model_hub.utils.eval_playground_span_context import (
            TRACE_SPAN_EVIDENCE_WALL_MS,
        )
        from simulate.utils.recording_visibility import (
            EVERY_URL_KEYS,
            _bounded_lookup,
        )
        from tracer.services import simulation_recordings
        from tracer.services.clickhouse.read_budget import ReadDeadline
        from tracer.services.clickhouse.v2.query_builders.trace_detail import (
            _without_quoted_recordings,
        )

        resolved_trace_id = (
            str(trace_id) if trace_id and str(trace_id) != self._ZERO_UUID else None
        )
        if not resolved_trace_id:
            with simulation_recordings.recording_lookups():
                try:
                    with _bounded_lookup():
                        pg_trace_id = (
                            ObservationSpan.no_workspace_objects.filter(
                                id=observation_span_id, project_id=project_id
                            )
                            .values_list("trace_id", flat=True)
                            .first()
                        )
                except ProgrammingError:
                    pg_trace_id = None
            if pg_trace_id is not None and str(pg_trace_id) != self._ZERO_UUID:
                resolved_trace_id = str(pg_trace_id)
        if not resolved_trace_id:
            raise simulation_recordings.TraceEvidenceUnavailable(
                "eval_detail_trace_id_missing"
            )

        organization = simulation_recordings.request_organization(self.request)
        memo = simulation_recordings.request_recording_memo(self.request)
        trace_metadata = simulation_recordings.trace_row_metadata(
            resolved_trace_id, project_id
        )
        pg_span_rows = []
        try:
            trace_uuid = uuid.UUID(str(resolved_trace_id))
            project_uuid = uuid.UUID(str(project_id))
        except (TypeError, ValueError):
            trace_uuid = None
            project_uuid = None
        if trace_uuid is not None and project_uuid is not None:
            row_cap = self._EVAL_DETAIL_PG_SPAN_CAP
            with simulation_recordings.recording_lookups():
                try:
                    with _bounded_lookup():
                        pg_span_rows = list(
                            ObservationSpan.no_workspace_objects.filter(
                                project_id=project_uuid, trace_id=trace_uuid
                            ).values_list(
                                "span_attributes", "metadata", "resource_attributes"
                            )[: row_cap + 1]
                        )
                except ProgrammingError:
                    pg_span_rows = []
            if len(pg_span_rows) > row_cap:
                # Over the bound: strict mode, as read_trace_evidence serves
                # a trace over its own bound (STRICT_OVER_BOUND).
                scrubbed = simulation_recordings.strict_mode_payload(payload)
                return _without_quoted_recordings(scrubbed, EVERY_URL_KEYS)

        evidence_key = simulation_recordings.trace_evidence_key(
            project_id, resolved_trace_id
        )
        evidence = simulation_recordings.read_trace_evidence(
            [evidence_key],
            execute=simulation_recordings.evidence_execute,
            deadline=ReadDeadline.start(TRACE_SPAN_EVIDENCE_WALL_MS),
            memo=memo,
        )
        gate_attrs: list[dict[str, Any]] = [{}]
        gate_keys: list[Any] = [evidence_key]
        gate_meta: list[Any] = [trace_metadata]
        gate_resources: list[dict[str, Any] | None] = [None]
        for attrs, meta, resources in pg_span_rows:
            gate_attrs.append(attrs if isinstance(attrs, dict) else {})
            gate_keys.append(evidence_key)
            gate_meta.append(meta)
            gate_resources.append(
                simulation_recordings.recording_resource_marks(resources)
            )
        gate = simulation_recordings.TracePageRecordingGate(
            organization,
            gate_attrs,
            gate_keys,
            span_metadata=gate_meta,
            span_resources=gate_resources,
            evidence=evidence,
            memo=memo,
        )
        if not gate.withholds_trace(evidence_key):
            return payload

        scrubbed = simulation_recordings.strict_mode_payload(payload)
        return _without_quoted_recordings(scrubbed, EVERY_URL_KEYS)

    def _get_evaluation_details_clickhouse(
        self,
        observation_span_id,
        custom_eval_config_id,
        project_id,
        analytics,
    ):
        """Get evaluation details from ClickHouse."""
        # Span- and trace-target rows both anchor to observation_span_id;
        # session rows don't and are served by /trace-session/:id/eval_logs/.
        row = analytics.get_eval_detail_ch(
            observation_span_id,
            custom_eval_config_id,
            project_id=project_id,
        )
        if not row:
            return self._gm.bad_request(
                "No eval logger found for the given observation span id and custom eval config id"
            )

        output_metadata = row.get("output_metadata")
        if not output_metadata or not isinstance(output_metadata, dict):
            output_metadata = {}
        localization = self._observe_localization_payload(
            row.get("id"), output_metadata, _get_request_organization(self.request)
        )

        # Handle error case — consistent with retrieve() and _retrieve_clickhouse()
        if row.get("error") or row.get("output_str") == "ERROR":
            payload = {
                **localization,
                "score": None,
                "explanation": row.get("error_message"),
                "error": True,
            }
            return self._gm.success_response(
                self._gate_eval_detail_payload(
                    payload,
                    observation_span_id=observation_span_id,
                    project_id=project_id,
                    trace_id=row.get("trace_id"),
                )
            )

        evaluation_result = (
            row.get("output_bool")
            if row.get("output_bool") is not None
            else (
                row.get("output_float")
                if row.get("output_float") is not None
                else row.get("output_str_list")
            )
        )
        evaluation_explanation = (
            row.get("eval_explanation")
            if row.get("eval_explanation")
            else row.get("error_message")
        )

        payload = {
            **localization,
            "score": evaluation_result,
            "explanation": evaluation_explanation,
        }
        return self._gm.success_response(
            self._gate_eval_detail_payload(
                payload,
                observation_span_id=observation_span_id,
                project_id=project_id,
                trace_id=row.get("trace_id"),
            )
        )

    @staticmethod
    def _observe_localization_payload(eval_logger_id, output_metadata, organization):
        """Localization fields for one span eval result.

        The result's ``output_metadata`` carries a finished analysis once CDC
        has copied the worker's write to ClickHouse; the localization task
        carries its status and the failure or skip reason, which never reach
        ``output_metadata``. A completed task also fills the analysis while
        ClickHouse still lags behind the write.
        """
        from model_hub.selectors.error_localizer import (
            get_observe_error_localizer_state,
        )

        payload = {
            "error_analysis": output_metadata.get("error_analysis"),
            "selected_input_key": output_metadata.get("selected_input_key"),
            "input_data": output_metadata.get("input_data"),
            "input_types": output_metadata.get("input_types"),
            "error_localizer_status": None,
            "error_localizer_message": None,
        }
        state = get_observe_error_localizer_state(
            eval_logger_id, organization=organization
        )
        if state is None:
            return payload
        status_value = state.get("error_localizer_status")
        payload["error_localizer_status"] = status_value
        if status_value in ("failed", "skipped", "completed"):
            payload["error_localizer_message"] = state.get("error_localizer_message")
        if status_value == "completed" and not payload["error_analysis"]:
            for key in (
                "error_analysis",
                "selected_input_key",
                "input_data",
                "input_types",
            ):
                payload[key] = state.get(key)
        return payload

    @validated_request(
        responses={
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        }
    )
    @action(detail=False, methods=["get"])
    def get_evaluation_details(self, request, *args, **kwargs):
        observation_span_id = None
        try:
            observation_span_id = self.request.query_params.get(
                "observation_span_id", None
            )
            custom_eval_config_id = self.request.query_params.get(
                "custom_eval_config_id", None
            )

            if not observation_span_id or not custom_eval_config_id:
                return self._gm.bad_request(
                    "Observation span id and custom eval config id are required"
                )

            # The eval table has no project column.  Authorize the config through
            # the request's organization/workspace project scope before any CH
            # telemetry read, then pass that project anchor into the CH selector.
            # Use one generic absence response so foreign config UUIDs do not
            # become an existence oracle.
            # Primary: the result is read from ClickHouse, which can be ahead
            # of a lagging replica, so its config may be seconds old.
            config_scope = (
                CustomEvalConfig.no_workspace_objects.using("default")
                .filter(
                    _project_workspace_scope_q(self.request),
                    id=custom_eval_config_id,
                    project__organization=_get_request_organization(self.request),
                    deleted=False,
                )
                .values("project_id")
                .first()
            )
            if config_scope is None:
                return self._gm.bad_request(
                    "No eval logger found for the given observation span id and custom eval config id"
                )
            project_id = str(config_scope["project_id"])

            # CH25-only path. V2AnalyticsQueryService keeps the direct CH25
            # connection while honoring the independently configured eval
            # table name.
            analytics = V2AnalyticsQueryService()
            return self._get_evaluation_details_clickhouse(
                observation_span_id,
                custom_eval_config_id,
                project_id,
                analytics,
            )

        except Exception as exc:
            from tracer.services import simulation_recordings

            if is_clickhouse_api_read_unavailable_error(exc) or isinstance(
                exc,
                (
                    simulation_recordings.TraceEvidenceUnavailable,
                    simulation_recordings.RecordingLookupUnavailable,
                ),
            ):
                logger.warning(
                    "evaluation_detail_query_unavailable",
                    span_id=str(observation_span_id or ""),
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Evaluation details are temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            logger.exception(
                "evaluation_detail_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Evaluation details could not be loaded",
                code="server_error",
            )

    def _collect_span_export_pages(self, request):
        """Walk the list view's cursor pages for one bounded span export.

        Each page is the exact ``list_spans_observe`` read (same filters,
        project and workspace scope), resumed from the signed cursor of the
        page before. The walk stops at the end of the population, at the row
        or CSV cell limit, or when the shared deadline expires. Any stop
        before the end publishes ``has_more`` so the CSV ends with the
        truncation row.

        Returns ``(failure, rows, metadata, column_names)``; ``failure`` is the
        first page's own error response when that page failed, and ``None``
        otherwise.
        """

        max_rows = settings.TRACER_SPAN_EXPORT_MAX_ROWS
        export_deadline = ReadDeadline.start(SPAN_LIST_WALL_DEADLINE_MS)
        rows: list[dict[str, Any]] = []
        columns: set[str] = set()
        text_chars = 0
        metadata: dict[str, Any] = {}
        column_names: dict[str, str] = {}
        cursor = None
        stopped_early = False
        inexact = False
        while True:
            if cursor is not None:
                try:
                    remaining_ms = export_deadline.remaining_ms()
                except ReadDeadlineExceeded:
                    remaining_ms = 0
                if remaining_ms < SPAN_EXPORT_MIN_PAGE_MS:
                    stopped_early = True
                    break
            page_response = self.list_spans_observe(
                request,
                bounded_export=True,
                read_deadline=export_deadline,
                export_cursor=cursor,
            )
            if page_response.status_code != status.HTTP_200_OK:
                # The first page's failure, or a later page losing project or
                # workspace scope, fails the export closed: no rows are
                # released. Other later failures keep the rows already read
                # and end the CSV with the truncation row.
                if cursor is None or page_response.status_code in _SCOPE_FAILURES:
                    return page_response, [], {}, {}
                logger.warning(
                    "observation_span_export_page_failed",
                    status_code=page_response.status_code,
                    exported_rows=len(rows),
                )
                stopped_early = True
                break
            result = (page_response.data or {}).get("result", {})
            metadata = dict(result.get("metadata") or {})
            column_names.update(id_column_names(result.get("config")))
            page_rows = result.get("table") or ()
            # An empty, unfinished scan checkpoint proves nothing about any
            # exported row, so its exactness is not the export's. Every other
            # page's exactness is, whether or not the walk continues after it.
            if page_rows or metadata.get("query_complete") is not False:
                inexact = inexact or (
                    metadata.get("query_exact") is False
                    or metadata.get("ordering_exact") is False
                )
            for row in page_rows:
                # New keys widen the header and *every* earlier row, not just
                # this row. Reject an over-wide row before copying its keys.
                max_columns = SPAN_EXPORT_MAX_CELLS // (len(rows) + 2)
                row_chars = sum(
                    len(str(value)) for value in row.values() if value is not None
                )
                if (
                    len(rows) >= max_rows
                    or len(row) > max_columns
                    or len(columns.union(row)) > max_columns
                    or text_chars + row_chars > SPAN_EXPORT_MAX_TEXT_CHARS
                ):
                    stopped_early = True
                    break
                columns.update(row)
                rows.append(row)
                text_chars += row_chars
            if stopped_early:
                break
            next_cursor = metadata.get("next_cursor")
            if not (metadata.get("has_more") and next_cursor):
                break
            if len(rows) >= max_rows:
                stopped_early = True
                break
            cursor = next_cursor

        if stopped_early:
            metadata["has_more"] = True
        # The export is exact only if every page that carried rows was.
        metadata.pop("query_exact", None)
        metadata.pop("ordering_exact", None)
        if inexact:
            metadata["query_exact"] = False
        return None, rows, metadata, column_names

    @validated_request(
        query_serializer=SpanExportQuerySerializer,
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
    def get_spans_export_data(self, request, *args, **kwargs):
        try:
            validated_data = request.validated_query_data
            project_id = str(validated_data["project_id"])
            project = Project.objects.filter(
                _project_workspace_scope_q(request, project_prefix=""),
                id=project_id,
                organization=_get_request_organization(request),
            ).first()
            if not project:
                return self._gm.bad_request("Project not found")

            failure, rows, metadata, column_names = self._collect_span_export_pages(
                request
            )
            if failure is not None:
                # The first page failed: keep its typed status, not a CSV.
                return failure
            return bounded_page_csv_response(
                rows=rows,
                metadata=metadata,
                column_names=column_names,
                filename=f"{project.name or 'project'}_spans.csv",
            )

        except Exception as exc:
            logger.exception(
                "observation_span_export_failed", error_type=type(exc).__name__
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Span export could not be generated",
                code="server_error",
            )

    @validated_request(request_serializer=AddObservationSpanAnnotationsSerializer)
    @action(detail=False, methods=["post"])
    def add_annotations(self, request, *args, **kwargs):
        try:
            data = request.validated_data
            observation_span_id = data.get("observation_span_id")
            annotation_values = data.get("annotation_values")
            trace_id = data.get("trace_id")
            notes = data.get("notes")

            if (not observation_span_id and not trace_id) or not annotation_values:
                raise Exception(
                    "Observation span id and annotation values are required"
                )

            organization = _get_request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")

            observation_span = _resolve_span_to_annotate(
                request,
                organization,
                observation_span_id=observation_span_id,
                trace_id=trace_id,
                project_id=data.get("project_id"),
            )
            if observation_span is None:
                raise Exception("Observation span not found")
            is_pg_span = isinstance(observation_span, ObservationSpan)
            if is_pg_span:
                project_version = observation_span.project_version
            else:
                project_version = _collector_span_project_version(
                    request, organization, observation_span
                )

            failed_labels = []
            failed_reasons = {}
            success_labels = []
            for label_id, given_annotation_value in annotation_values.items():
                try:
                    try:
                        annotation_label = AnnotationsLabels.objects.get(
                            id=label_id,
                            organization=organization,
                        )
                    except AnnotationsLabels.DoesNotExist:
                        raise Exception("Annotation label not found")  # noqa: B904

                    annotation_type = annotation_label.type

                    # Validate annotation value against label type and settings
                    from tracer.utils.annotation_validation import (
                        validate_annotation_value as validate_ann_value,
                    )

                    validation_error = _validate_add_annotation_value(
                        validate_ann_value,
                        annotation_type,
                        annotation_label.settings,
                        given_annotation_value,
                    )
                    if validation_error:
                        failed_labels.append(label_id)
                        failed_reasons[str(label_id)] = str(validation_error)
                        continue

                    score_value = _to_score_value(
                        annotation_type, given_annotation_value
                    )

                    # Write to unified Score model.
                    # Use no_workspace_objects + _id fields to avoid the
                    # LEFT JOIN on nullable workspace FK that triggers
                    # PostgreSQL's "FOR UPDATE cannot be applied to the
                    # nullable side of an outer join".
                    #
                    # Resolve a default queue item up-front so the upsert
                    # lookup keys on queue_item — the per-queue Score
                    # uniqueness ``(source, label, annotator, queue_item)``
                    # would otherwise produce duplicate orphan rows on
                    # repeated writes from this legacy endpoint. Falls
                    # back to NULL if the source has no resolvable scope
                    # (rare, e.g. orphaned span).
                    from model_hub.utils.annotation_queue_helpers import (
                        DefaultQueueArchived,
                        attach_unlinked_scores,
                        span_source_trace_id,
                        tracer_project_id_for_source,
                    )

                    tracer_project_id = tracer_project_id_for_source(
                        "observation_span", observation_span
                    )
                    span_trace_id = span_source_trace_id(
                        "observation_span", observation_span
                    )
                    # Keep each label independent. Recheck the span's project
                    # before resolving or locking its default queue item.
                    with score_project_write(
                        "observation_span",
                        [tracer_project_id],
                        organization.pk,
                        workspace=getattr(request, "workspace", None),
                    ) as using:
                        if using is None:
                            return self._gm.bad_request(
                                "The source project is no longer available."
                            )
                        try:
                            default_item = _resolve_and_hold_queue_item(
                                None,
                                "observation_span",
                                observation_span,
                                organization,
                                request.user,
                                request=request,
                            )
                        except DefaultQueueArchived as exc:
                            # An archived default queue is restored only by a
                            # queue manager, so the label is reported as failed.
                            failed_labels.append(label_id)
                            failed_reasons[str(label_id)] = str(exc)
                            logger.warning(
                                "score_skip_default_queue_archived",
                                source_type="observation_span",
                                source_id=str(observation_span.pk),
                                label_id=str(annotation_label.pk),
                                reason=str(exc),
                            )
                            continue
                        if default_item is None:
                            # Per-queue Score uniqueness requires a queue_item.
                            # Skip rather than insert with queue_item=NULL —
                            # NULL ≠ NULL in Postgres, so a silent orphan
                            # insert could accumulate duplicates the on_commit
                            # auto-attach hook can no longer migrate safely.
                            failed_labels.append(label_id)
                            failed_reasons[str(label_id)] = (
                                "No active default annotation queue is available "
                                "for this span."
                            )
                            logger.warning(
                                "score_skip_no_default_queue_scope",
                                source_type="observation_span",
                                source_id=str(observation_span.pk),
                                label_id=str(annotation_label.pk),
                            )
                            continue
                        # The answer this one replaces may belong to no item yet.
                        attach_unlinked_scores(
                            default_item,
                            [annotation_label.pk],
                            project_id=tracer_project_id,
                            annotator_id=request.user.pk,
                        )
                        scores = Score.no_workspace_objects.using(using)
                        score, _ = scores.update_or_create(
                            observation_span_id=observation_span.pk,
                            label_id=annotation_label.pk,
                            annotator_id=request.user.pk,
                            queue_item=default_item,
                            deleted=False,
                            defaults={
                                "source_type": "observation_span",
                                "value": score_value,
                                "score_source": "human",
                                "notes": notes or "",
                                "organization": organization,
                                **(
                                    {"trace_id": span_trace_id} if span_trace_id else {}
                                ),
                                **(
                                    {"tracer_project_id": tracer_project_id}
                                    if tracer_project_id
                                    else {}
                                ),
                            },
                        )
                        if notes is not None:
                            from model_hub.models.annotation_queues import QueueItemNote

                            if notes:
                                QueueItemNote.no_workspace_objects.update_or_create(
                                    queue_item=default_item,
                                    annotator=request.user,
                                    deleted=False,
                                    defaults={
                                        "notes": notes,
                                        "organization": organization,
                                        "workspace": getattr(request, "workspace", None)
                                        or default_item.workspace,
                                    },
                                )
                            else:
                                QueueItemNote.no_workspace_objects.filter(
                                    queue_item=default_item,
                                    annotator=request.user,
                                    deleted=False,
                                ).update(deleted=True, deleted_at=timezone.now())

                    success_labels.append(label_id)

                    # update projectversion annotations

                    if project_version is not None:
                        annotation = project_version.annotations
                        organization = _get_request_organization(request)
                        if (
                            annotation is not None
                            and annotation.organization_id != organization.id
                        ):
                            # The run points at an annotation of another
                            # organization: leave it and the run unchanged.
                            logger.warning(
                                "span_annotation_run_annotation_skipped",
                                project_version_id=str(project_version.pk),
                            )
                        elif annotation is not None:
                            annotation.labels.add(annotation_label)
                            annotation.save()
                        else:
                            annotation = Annotations.objects.create(
                                organization=organization,
                                name=f"Annotation for {project_version.name}",
                            )
                            annotation.labels.add(annotation_label)
                            project_version.annotations = annotation
                            project_version.save()
                except AnnotationsLabels.DoesNotExist:
                    failed_labels.append(label_id)
                    failed_reasons[str(label_id)] = "Annotation label not found"

            # Auto-create queue items for default queues and auto-complete (bidirectional sync)
            if success_labels:
                try:
                    # Attach only this copy's scores: the span id can also have
                    # a collector copy in another project.
                    _auto_create_queue_items_for_default_queues(
                        "observation_span",
                        observation_span,
                        success_labels,
                        organization=_get_request_organization(request),
                        score_project_id=observation_span.project_id,
                    )
                except Exception:
                    logger.exception(
                        "Error in auto-creating queue items for default queues"
                    )
                try:
                    _auto_complete_queue_items(
                        "observation_span", observation_span, request.user
                    )
                except Exception:
                    logger.exception("Error in auto-completing queue items")

            # A collector span keeps its note on the queue item only: a span
            # note keyed by span id alone could show on another copy of the id.
            if notes is not None and is_pg_span:
                note_org = _get_request_organization(request) or getattr(
                    observation_span.project, "organization", None
                )
                note_project = observation_span.project
                existing_qs = SpanNotes.objects.filter(
                    span=observation_span, created_by_user=request.user
                )
                if note_org is not None:
                    existing_qs = existing_qs.filter(
                        Q(organization=note_org) | Q(organization__isnull=True)
                    )
                if notes:
                    span_note = existing_qs.first()
                    if span_note is not None:
                        span_note.notes = notes
                        update_fields = ["notes"]
                        if span_note.organization_id is None and note_org is not None:
                            span_note.organization = note_org
                            update_fields.append("organization")
                        if span_note.project_id is None and note_project is not None:
                            span_note.project = note_project
                            update_fields.append("project")
                        span_note.save(update_fields=update_fields)
                    else:
                        SpanNotes.objects.create(
                            span=observation_span,
                            organization=note_org,
                            project=note_project,
                            notes=notes,
                            created_by_user=request.user,
                            created_by_annotator=str(request.user.id),
                        )
                else:
                    existing_qs.delete()

            return self._gm.success_response(
                {
                    "id": str(observation_span.id),
                    "failed_labels": failed_labels,
                    "failed_reasons": failed_reasons,
                    "success_labels": success_labels,
                }
            )
        except Exception as e:
            logger.exception(f"Error in adding annotations: {str(e)}")

            return self._gm.bad_request(
                f"Error adding annotations: {get_error_message('FAILED_TO_ADD_ANNOTATIONS')}"
            )

    @action(detail=False, methods=["delete"])
    def delete_annotation_label(self, request, *args, **kwargs):
        try:
            label_id = self.request.query_params.get("label_id")
            if not label_id:
                return self._gm.bad_request("label_id query parameter is required")
            label = AnnotationsLabels.objects.get(
                _project_workspace_scope_q(request, project_prefix=""),
                id=label_id,
                organization=_get_request_organization(request),
            )
            archive_label(label, refuse_if_in_use=True)

            return self._gm.success_response(
                {"message": "Annotation label deleted successfully"}
            )
        except LabelInUseError:
            return self._gm.bad_request(
                "Cannot delete label: it is in use by active annotation tasks"
            )
        except AnnotationsLabels.DoesNotExist:
            return self._gm.bad_request("Annotation label not found")
        except Exception:
            logger.exception("Error deleting annotation label")
            return self._gm.bad_request(
                "Unable to delete the annotation label. Please try again."
            )

    def _bounded_span_navigation_response(
        self,
        *,
        project_id,
        span_id,
        filters,
        project_version_id=None,
        end_user_id=None,
    ):
        """Return adjacent trace ids from the exact bounded span-list order."""

        from tracer.selectors.trace_filter_reads import read_bounded_filter_neighbors
        from tracer.services.clickhouse.v2.query_builders.span_list import (
            SpanListQueryBuilderV2,
        )

        analytics = V2AnalyticsQueryService()
        resolved_filters = resolve_session_filter_values(
            list(filters or []),
            project_ids=[str(project_id)],
            analytics=analytics,
            timeout_ms=SPAN_NAVIGATION_WALL_DEADLINE_MS,
        )
        builder = SpanListQueryBuilderV2(
            project_id=str(project_id),
            page_number=0,
            page_size=SPAN_NAVIGATION_CANDIDATE_LIMIT,
            eval_count_mode=project_version_id is None,
            filters=resolved_filters,
            project_version_id=(
                str(project_version_id) if project_version_id is not None else None
            ),
            end_user_id=str(end_user_id) if end_user_id is not None else None,
            bounded_internal_scan=True,
            bounded_identity_only=True,
        )
        error_code = builder.bounded_filter_degraded_error_code()
        if error_code or not builder.supports_bounded_filter_scan():
            raise SpanNavigationReadUnavailable(
                error_code or "unsupported_filter_shape"
            )
        neighbors = read_bounded_filter_neighbors(
            builder=builder,
            analytics=analytics,
            filters=resolved_filters,
            key_field="id",
            target_id=str(span_id),
            scan_limit=SPAN_NAVIGATION_CANDIDATE_LIMIT,
            page_size=SPAN_NAVIGATION_SCAN_PAGE_SIZE,
            deadline_ms=SPAN_NAVIGATION_WALL_DEADLINE_MS,
            max_query_count=SPAN_NAVIGATION_MAX_QUERIES,
            require_unique_target=True,
        )
        if not neighbors.complete or neighbors.current is None:
            code = neighbors.error_code or "read_incomplete"
            if code in {"target_not_found", "ambiguous_identity"}:
                code = "ambiguous_span_identity"
            raise SpanNavigationReadUnavailable(code)

        newer_row = neighbors.newer
        older_row = neighbors.older
        return self._gm.success_response(
            {
                "next_trace_id": (
                    str(older_row.get("trace_id")) if older_row else None
                ),
                "previous_trace_id": (
                    str(newer_row.get("trace_id")) if newer_row else None
                ),
            }
        )

    @validated_request(
        read_post=True,
        query_serializer=SpanIndexQuerySerializer,
        responses={200: TraceNavigationResponseSerializer},
    )
    @action(detail=False, methods=["get", "post"])
    def get_trace_id_by_index_spans_as_base(self, request, *args, **kwargs):
        """
        Get the previous and next span id by index for non-observe projects.
        Mirrors the query/filter logic of list_spans.
        """
        # CH25-TODO: this endpoint is the prev/next navigation companion
        # to list_spans (non-observe). It needs the same eval/annotation
        # filter pivot that the CH SpanListQueryBuilder produces plus a
        # cursor-style "find by start_time before/after span_id" step.
        #
        # Wave-3 partial coverage (commit 93c5c415f): the reader exposes
        # `prev_next_span_by_start_time(project_id=, span_id=,
        # project_version_id=, observation_type=)` which covers the
        # unfiltered walk but
        #   (a) returns span_ids while this endpoint returns trace_ids,
        #       and
        #   (b) does not accept the eval/annotation/span-attribute
        #       filters this endpoint applies (FilterEngine pivots +
        #       build_annotation_subqueries) before walking.
        # The frontend always sends `filters` (could be []) so a
        # drop-in swap would silently change the navigation set under
        # any non-empty filter. Staying PG-only.
        #
        # Reader-gap proposal:
        #   prev_next_trace_id_by_span_start_time(*, project_id,
        #       span_id, project_version_id=None, observation_type=None,
        #       filters=None) -> tuple[Optional[str], Optional[str]]
        # where `filters` accepts the SpanListQueryBuilder filter shape
        # (system metrics + eval pivots + annotation joins + span
        # attributes) and the return is (prev_trace_id, next_trace_id).
        try:
            query = request.validated_query_data
            span_id = query["span_id"]
            project_version_id = str(query["project_version_id"])

            project_version = ProjectVersion.objects.get(
                _project_workspace_scope_q(request),
                id=project_version_id,
                project__organization=_get_request_organization(request),
            )

            return self._bounded_span_navigation_response(
                project_id=project_version.project_id,
                project_version_id=project_version_id,
                span_id=span_id,
                filters=query["filters"],
            )

            base_query = ObservationSpan.objects.filter(
                _project_workspace_scope_q(request),
                project_version_id=project_version_id,
                project__organization=_get_request_organization(request),
            ).annotate(
                node_type=F("observation_type"),
                span_id=F("id"),
                span_name=F("name"),
            )

            eval_configs = CustomEvalConfig.objects.filter(
                id__in=EvalLogger.objects.filter(
                    observation_span__project_id=project_version.project.id
                )
                .values("custom_eval_config_id")
                .distinct(),
                deleted=False,
            ).select_related("eval_template")

            for config in eval_configs:
                choices = (
                    config.eval_template.choices
                    if config.eval_template.choices
                    else None
                )
                metric_subquery = (
                    EvalLogger.objects.filter(
                        observation_span_id=OuterRef("id"),
                        custom_eval_config_id=config.id,
                        observation_span__project__organization=_get_request_organization(
                            request
                        ),
                    )
                    .exclude(Q(output_str="ERROR") | Q(error=True))
                    .values("custom_eval_config_id")
                    .annotate(
                        float_score=Round(Avg("output_float") * 100, 2),
                        bool_score=Round(
                            Avg(
                                Case(
                                    When(output_bool=True, then=100),
                                    When(output_bool=False, then=0),
                                    default=None,
                                    output_field=FloatField(),
                                )
                            ),
                            2,
                        ),
                        str_list_score=JSONObject(
                            **{
                                f"{value}": JSONObject(
                                    score=Round(
                                        100.0
                                        * Count(
                                            Case(
                                                When(
                                                    output_str_list__contains=[value],
                                                    then=1,
                                                ),
                                                default=None,
                                                output_field=IntegerField(),
                                            )
                                        )
                                        / Count("output_str_list"),
                                        2,
                                    )
                                )
                                for value in choices or []
                            }
                        ),
                    )
                    .values("float_score", "bool_score", "str_list_score")[:1]
                )

                base_query = base_query.annotate(
                    **{
                        f"metric_{config.id}": Case(
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        observation_span_id=OuterRef("id"),
                                        custom_eval_config_id=config.id,
                                        output_float__isnull=False,
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(
                                        metric_subquery.values("float_score")
                                    )
                                ),
                            ),
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        observation_span_id=OuterRef("id"),
                                        custom_eval_config_id=config.id,
                                        output_bool__isnull=False,
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(metric_subquery.values("bool_score"))
                                ),
                            ),
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        observation_span_id=OuterRef("id"),
                                        custom_eval_config_id=config.id,
                                        output_str_list__isnull=False,
                                    )
                                ),
                                then=Subquery(metric_subquery.values("str_list_score")),
                            ),
                            default=None,
                            output_field=JSONField(),
                        )
                    }
                )

            organization = _get_request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            annotation_labels = get_annotation_labels_for_project(
                project_version.project.id
            )
            base_query = build_annotation_subqueries(
                base_query,
                annotation_labels,
                organization,
                span_filter_kwargs={"observation_span_id": OuterRef("id")},
            )

            filters = query["filters"]
            if filters:
                combined_filter_conditions = Q()

                system_filter_conditions = (
                    FilterEngine.get_filter_conditions_for_system_metrics(filters)
                )
                if system_filter_conditions:
                    combined_filter_conditions &= system_filter_conditions

                annotation_col_types = {"ANNOTATION"}
                annotation_column_ids = {"my_annotations", "annotator"}
                non_annotation_filters = [
                    f
                    for f in filters
                    if (f.get("filter_config") or {}).get("col_type")
                    not in annotation_col_types
                    and f.get("column_id") not in annotation_column_ids
                ]

                eval_filter_conditions = (
                    FilterEngine.get_filter_conditions_for_non_system_metrics(
                        non_annotation_filters
                    )
                )
                if eval_filter_conditions:
                    combined_filter_conditions &= eval_filter_conditions

                annotation_filter_conditions, extra_annotations = (
                    FilterEngine.get_filter_conditions_for_voice_call_annotations(
                        filters,
                        user_id=request.user.id,
                        span_filter_kwargs={"observation_span_id": OuterRef("id")},
                    )
                )
                if extra_annotations:
                    base_query = base_query.annotate(**extra_annotations)
                if annotation_filter_conditions:
                    combined_filter_conditions &= annotation_filter_conditions

                span_attribute_conditions = (
                    FilterEngine.get_filter_conditions_for_span_attributes(filters)
                )
                if span_attribute_conditions:
                    combined_filter_conditions &= span_attribute_conditions

                if combined_filter_conditions:
                    base_query = base_query.filter(combined_filter_conditions)

            base_query = base_query.order_by("-start_time", "-id")

            current_span = base_query.filter(id=span_id).values("start_time").first()
            if not current_span:
                raise Exception("Span not found in the list")

            previous_trace = None
            next_trace = None

            if current_span["start_time"] is not None:
                previous_trace = (
                    base_query.filter(start_time__lt=current_span["start_time"])
                    .order_by("-start_time")
                    .values_list("trace_id", flat=True)
                    .first()
                )
                next_trace = (
                    base_query.filter(start_time__gt=current_span["start_time"])
                    .order_by("start_time")
                    .values_list("trace_id", flat=True)
                    .first()
                )

            response = {
                "next_trace_id": str(previous_trace) if previous_trace else None,
                "previous_trace_id": str(next_trace) if next_trace else None,
            }

            return self._gm.success_response(response)

        except SpanNavigationReadUnavailable as exc:
            logger.warning(
                "span_navigation_bounded_read_incomplete", error_code=exc.code
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Span navigation is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as exc:
            logger.exception("span_navigation_failed", error_type=type(exc).__name__)
            if is_read_budget_error(exc) or is_clickhouse_query_error(exc):
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Span navigation is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            return self._gm.bad_request("Span navigation could not be loaded")

    @validated_request(
        read_post=True,
        query_serializer=SpanObserveIndexQuerySerializer,
        responses={200: TraceNavigationResponseSerializer},
    )
    @action(detail=False, methods=["get", "post"])
    def get_trace_id_by_index_spans_as_observe(self, request, *args, **kwargs):
        """
        Get the previous and next trace id by index for observe projects.
        Mirrors the query/filter logic of list_spans_as_observe.
        """
        # CH25-TODO: observe sibling of get_trace_id_by_index_spans_as_base.
        # Same reader-gap rationale — staying on PG.
        #
        # Wave-3 partial coverage (commit 93c5c415f):
        # `prev_next_span_by_start_time` does the unfiltered walk but
        #   (a) returns span_ids while this endpoint returns trace_ids,
        #   (b) does not accept the eval/annotation/span-attribute
        #       filters this endpoint applies before walking, and
        #   (c) the observe variant also applies an `end_user_id` scope
        #       (from EndUser lookup) that the reader method doesn't
        #       expose.
        # The frontend always sends `filters` (could be []) so a
        # drop-in swap would silently change the navigation set under
        # any non-empty filter. Staying PG-only.
        #
        # Reader-gap proposal (shared with non-observe variant above):
        #   prev_next_trace_id_by_span_start_time(*, project_id,
        #       span_id, project_version_id=None, observation_type=None,
        #       end_user_id=None, filters=None)
        #       -> tuple[Optional[str], Optional[str]]
        try:
            query = request.validated_query_data
            span_id = query["span_id"]
            project_id = str(query["project_id"])
            user_id = query.get("user_id") or None

            project = Project.objects.get(
                _project_workspace_scope_q(request, project_prefix=""),
                id=project_id,
                organization=_get_request_organization(request),
            )
            if project.trace_type not in ("observe", "experiment"):
                raise SpanNavigationReadUnavailable("unsupported_project_type")
            if user_id:
                # The exact bounded classifier does not yet support the curated
                # end-user remap as an order-preserving predicate.  Fail closed
                # instead of silently navigating the unscoped span list.
                raise SpanNavigationReadUnavailable("unsupported_filter_modifiers")
            return self._bounded_span_navigation_response(
                project_id=project_id,
                span_id=span_id,
                filters=query["filters"],
            )

            # P3b step2 precondition — user_id → end_user reverse-resolve (CH, not
            # PG). The old PG `EndUser.objects.get(user_id=…).id` raised "User not
            # found" for a NET-NEW user (no `tracer_enduser` row post-step2). Read
            # the curated id-SET from CH `end_users` instead (historical + net-new
            # deterministic + straddler's both — the state-robust reverse-resolve,
            # PG_ORM_READ_MIGRATION). The id-set then filters the spans below via
            # `end_user_id__in` so a straddler's old + new ids both match.
            #
            # NOTE this endpoint's prev/next WALK stays PG (a documented CH25-TODO
            # reader-gap above): a span carrying a resolved end_user_id is matched
            # in PG `tracer_observationspan`. Post-step2 in production the collector
            # writes the deterministic end_user_id onto the PG span, so the walk
            # finds a net-new user's spans; it only fails to in a CH-ONLY rehearsal
            # where the net-new spans were manufactured in CH but not PG. An empty
            # id-set (unknown user) now yields an empty walk instead of raising —
            # net-new is no longer "User not found", the intended fix.
            end_user_ids: list[str] = []
            if user_id:
                from tracer.services.clickhouse.v2.end_user_dict_reader import (
                    resolve_end_user_ids_by_user_id,
                )

                end_user_ids = resolve_end_user_ids_by_user_id(
                    user_id, project_id=project_id
                )

            project = Project.objects.get(
                _project_workspace_scope_q(request, project_prefix=""),
                id=project_id,
                organization=_get_request_organization(request),
            )
            if project.trace_type not in ("observe", "experiment"):
                raise Exception("Project should be of type observe or experiment")

            base_query = ObservationSpan.objects.filter(
                _project_workspace_scope_q(request),
                project_id=project_id,
                project__organization=_get_request_organization(request),
            ).annotate(
                node_type=F("observation_type"),
                span_id=F("id"),
                span_name=F("name"),
                user_id=F("end_user__user_id"),
                user_id_type=F("end_user__user_id_type"),
                user_id_hash=F("end_user__user_id_hash"),
            )

            if end_user_ids:
                # IN over the curated id-set so a straddler's old + new ids both
                # match (single-id `=` would miss half its spans post-flip).
                base_query = base_query.filter(end_user_id__in=end_user_ids)

            eval_configs = CustomEvalConfig.objects.filter(
                id__in=EvalLogger.objects.filter(
                    observation_span__project_id=project_id,
                    observation_span__project__organization=_get_request_organization(
                        request
                    ),
                )
                .values("custom_eval_config_id")
                .distinct(),
                deleted=False,
            ).select_related("eval_template")

            for config in eval_configs:
                choices = (
                    config.eval_template.choices
                    if config.eval_template.choices
                    else None
                )
                metric_subquery = (
                    EvalLogger.objects.filter(
                        observation_span_id=OuterRef("id"),
                        custom_eval_config_id=config.id,
                        observation_span__project__organization=_get_request_organization(
                            request
                        ),
                    )
                    .exclude(Q(output_str="ERROR") | Q(error=True))
                    .values("custom_eval_config_id")
                    .annotate(
                        float_score=Round(Avg("output_float") * 100, 2),
                        bool_score=Round(
                            Avg(
                                Case(
                                    When(output_bool=True, then=100),
                                    When(output_bool=False, then=0),
                                    default=None,
                                    output_field=FloatField(),
                                )
                            ),
                            2,
                        ),
                        str_list_score=JSONObject(
                            **{
                                f"{value}": JSONObject(
                                    score=Round(
                                        100.0
                                        * Count(
                                            Case(
                                                When(
                                                    output_str_list__contains=[value],
                                                    then=1,
                                                ),
                                                default=None,
                                                output_field=IntegerField(),
                                            )
                                        )
                                        / Count("output_str_list"),
                                        2,
                                    )
                                )
                                for value in choices or []
                            }
                        ),
                    )
                    .values("float_score", "bool_score", "str_list_score")[:1]
                )

                base_query = base_query.annotate(
                    **{
                        f"metric_{config.id}": Case(
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        observation_span_id=OuterRef("id"),
                                        custom_eval_config_id=config.id,
                                        output_float__isnull=False,
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(
                                        metric_subquery.values("float_score")
                                    )
                                ),
                            ),
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        observation_span_id=OuterRef("id"),
                                        custom_eval_config_id=config.id,
                                        output_bool__isnull=False,
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(metric_subquery.values("bool_score"))
                                ),
                            ),
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        observation_span_id=OuterRef("id"),
                                        custom_eval_config_id=config.id,
                                        output_str_list__isnull=False,
                                    )
                                ),
                                then=Subquery(metric_subquery.values("str_list_score")),
                            ),
                            default=None,
                            output_field=JSONField(),
                        )
                    }
                )

            organization = _get_request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            annotation_labels = get_annotation_labels_for_project(project_id)
            base_query = build_annotation_subqueries(
                base_query,
                annotation_labels,
                organization,
                span_filter_kwargs={"observation_span_id": OuterRef("id")},
            )

            filters = query["filters"]

            if filters:
                combined_filter_conditions = Q()

                system_filter_conditions = (
                    FilterEngine.get_filter_conditions_for_system_metrics(filters)
                )
                if system_filter_conditions:
                    combined_filter_conditions &= system_filter_conditions

                annotation_col_types = {"ANNOTATION"}
                annotation_column_ids = {"my_annotations", "annotator"}
                non_annotation_filters = [
                    f
                    for f in filters
                    if (f.get("filter_config") or {}).get("col_type")
                    not in annotation_col_types
                    and f.get("column_id") not in annotation_column_ids
                ]

                eval_filter_conditions = (
                    FilterEngine.get_filter_conditions_for_non_system_metrics(
                        non_annotation_filters
                    )
                )
                if eval_filter_conditions:
                    combined_filter_conditions &= eval_filter_conditions

                annotation_filter_conditions, extra_annotations = (
                    FilterEngine.get_filter_conditions_for_voice_call_annotations(
                        filters,
                        user_id=request.user.id,
                        span_filter_kwargs={"observation_span_id": OuterRef("id")},
                    )
                )
                if extra_annotations:
                    base_query = base_query.annotate(**extra_annotations)
                if annotation_filter_conditions:
                    combined_filter_conditions &= annotation_filter_conditions

                span_attribute_conditions = (
                    FilterEngine.get_filter_conditions_for_span_attributes(filters)
                )
                if span_attribute_conditions:
                    combined_filter_conditions &= span_attribute_conditions

                has_eval_condition = FilterEngine.get_filter_conditions_for_has_eval(
                    filters, observe_type="span"
                )
                if has_eval_condition:
                    combined_filter_conditions &= has_eval_condition

                # Apply has_annotation filter
                has_annotation_condition = (
                    FilterEngine.get_filter_conditions_for_has_annotation(
                        filters, observe_type="span"
                    )
                )
                if has_annotation_condition:
                    combined_filter_conditions &= has_annotation_condition

                if combined_filter_conditions:
                    base_query = base_query.filter(combined_filter_conditions)

            base_query = base_query.order_by("-start_time", "-id")

            current_span = base_query.filter(id=span_id).values("start_time").first()
            if not current_span:
                raise Exception("Span not found in the list")

            previous_trace = None
            next_trace = None

            if current_span["start_time"] is not None:
                previous_trace = (
                    base_query.filter(start_time__lt=current_span["start_time"])
                    .order_by("-start_time")
                    .values_list("trace_id", flat=True)
                    .first()
                )
                next_trace = (
                    base_query.filter(start_time__gt=current_span["start_time"])
                    .order_by("start_time")
                    .values_list("trace_id", flat=True)
                    .first()
                )

            response = {
                "next_trace_id": str(previous_trace) if previous_trace else None,
                "previous_trace_id": str(next_trace) if next_trace else None,
            }

            return self._gm.success_response(response)

        except SpanNavigationReadUnavailable as exc:
            logger.warning(
                "span_navigation_bounded_read_incomplete", error_code=exc.code
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Span navigation is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as exc:
            logger.exception("span_navigation_failed", error_type=type(exc).__name__)
            if is_read_budget_error(exc) or is_clickhouse_query_error(exc):
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Span navigation is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            return self._gm.bad_request("Span navigation could not be loaded")

    def _gate_postgres_single_span(
        self,
        request,
        span_obj: Any,
        span_payload: dict[str, Any],
        *,
        extra_spans: list[ObservationSpan] | tuple[ObservationSpan, ...] = (),
        extra_trace_spans: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
        evals_metrics: dict[str, Any] | None = None,
        force_withhold: bool = False,
        missing: Literal["unavailable", "strict"] = "strict",
    ) -> tuple[dict[str, Any], dict[str, Any] | None, bool]:
        """Apply the trace-detail recording rules to a Postgres-backed span response
        and optional ``evals_metrics``, including all Postgres sibling rows.

        A trace with more Postgres rows than the gate reads is served in strict
        mode, with no URL. So is a trace ClickHouse holds no row of, unless
        ``missing`` is ``"unavailable"``: a caller that needs a verdict, not only
        a safe payload, then gets ``_SpanRecordingsUnavailable``."""
        from model_hub.utils.eval_playground_span_context import (
            TRACE_SPAN_EVIDENCE_WALL_MS,
            TraceSpanEvidence,
            TraceSpansUnavailable,
            _span_gate,
            span_for_run,
        )
        from simulate.utils.recording_visibility import recording_urls_in, without_urls
        from tracer.services import simulation_recordings
        from tracer.services.clickhouse.v2.query_builders.trace_detail import (
            _without_quoted_recordings,
        )
        from tracer.services.simulation_recordings import (
            recording_resource_marks,
            request_organization,
            request_recording_memo,
            trace_row_metadata,
        )

        organization = request_organization(request)
        recording_memo = request_recording_memo(request)
        deadline = ReadDeadline.start(TRACE_SPAN_EVIDENCE_WALL_MS)

        seen_ids: set[str] = set()
        gate_objs: list[Any] = []
        for candidate in (span_obj, *extra_spans):
            cid = str(getattr(candidate, "id", ""))
            if cid and cid in seen_ids:
                continue
            if cid:
                seen_ids.add(cid)
            gate_objs.append(candidate)

        try:
            trace_spans: list[dict[str, Any]] = [
                {
                    "span_attributes": obj.span_attributes,
                    "metadata": obj.metadata,
                    "resource_marks": recording_resource_marks(obj.resource_attributes),
                }
                for obj in gate_objs
            ]
            trace_over_bound = False
            if span_obj.project_id and span_obj.trace_id:
                trace_key = (str(span_obj.project_id), str(span_obj.trace_id))
                pg_siblings, over_bound = _batch_pg_trace_span_marks([trace_key])
                trace_spans.extend(pg_siblings.get(trace_key, ()))
                trace_over_bound = trace_key in over_bound
            if extra_trace_spans:
                trace_spans.extend(extra_trace_spans)

            trace_metadata = trace_row_metadata(span_obj.trace_id, span_obj.project_id)
            span_resource = recording_resource_marks(span_obj.resource_attributes)

            triples: list[tuple[Any, ...]] = [
                (row["span_attributes"], row["metadata"], row["resource_marks"])
                for row in trace_spans
            ]
            if trace_metadata is not None:
                triples.append(({}, trace_metadata, None))

            # Over the bound no verdict can be reached: strict mode, unread.
            span_evidence = TraceSpanEvidence(strict=trace_over_bound)
            if span_obj.project_id and span_obj.trace_id and not trace_over_bound:
                evidence_key = simulation_recordings.trace_evidence_key(
                    span_obj.project_id, span_obj.trace_id
                )
                needs_evidence = simulation_recordings.spans_may_link_a_call(
                    organization, triples, recording_memo
                )
                if not needs_evidence:
                    needs_evidence = bool(
                        simulation_recordings.read_resource_marked_traces(
                            [evidence_key],
                            execute=simulation_recordings.evidence_execute,
                            deadline=deadline,
                        )
                    )
                if needs_evidence:
                    evidence = simulation_recordings.read_trace_evidence(
                        [evidence_key],
                        execute=simulation_recordings.evidence_execute,
                        deadline=deadline,
                        missing=missing,
                        memo=recording_memo,
                    )
                    if evidence_key in evidence.strict:
                        span_evidence = TraceSpanEvidence(strict=True)
                    elif evidence_key not in evidence.elements:
                        raise _SpanRecordingsUnavailable(
                            "recording_evidence_unavailable"
                        )
                    else:
                        span_evidence = TraceSpanEvidence(
                            elements=tuple(evidence.elements.get(evidence_key, ()))
                        )

            strict_mode = span_evidence.strict or (
                organization is None and bool(span_evidence.elements)
            )
            recording_gate = _span_gate(
                span_payload,
                organization,
                recording_memo,
                trace_spans,
                trace_metadata,
                span_evidence=span_evidence.elements,
                span_resource=span_resource,
            )
            withheld = bool(
                strict_mode or recording_gate.withholds_any or force_withhold
            )
            if withheld:
                effective_strict = strict_mode or (
                    force_withhold and not recording_gate.withholds_any
                )
                effective_evidence = (
                    TraceSpanEvidence(strict=True)
                    if effective_strict
                    else span_evidence
                )
                if evals_metrics is not None:
                    urls = (
                        (set() if effective_strict else set(recording_gate.call_urls()))
                        | recording_urls_in(span_payload)
                        | recording_urls_in(evals_metrics)
                        | recording_urls_in(trace_metadata)
                    )
                    for other in trace_spans:
                        urls |= recording_urls_in(other["span_attributes"])
                        urls |= recording_urls_in(other["metadata"])
                    evals_metrics = without_urls(evals_metrics)
                    evals_metrics = _without_quoted_recordings(
                        evals_metrics, frozenset(urls)
                    )
                span_payload = span_for_run(
                    span_payload,
                    organization,
                    recording_memo,
                    trace_spans=trace_spans,
                    trace_metadata=trace_metadata,
                    span_resource=span_resource,
                    span_evidence=effective_evidence,
                )
            deadline.remaining_ms(floor_ms=1)
        except _SpanRecordingsUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed on lookup/evidence error
            if not (
                isinstance(
                    exc,
                    (
                        DatabaseError,
                        RecordingLookupUnavailable,
                        TraceEvidenceUnavailable,
                        TraceSpansUnavailable,
                        ReadDeadlineExceeded,
                    ),
                )
                or is_clickhouse_api_read_unavailable_error(exc)
            ):
                raise
            logger.warning(
                "postgres_span_recordings_unavailable",
                error_type=type(exc).__name__,
            )
            raise _SpanRecordingsUnavailable("span recordings unavailable") from exc
        return span_payload, evals_metrics, withheld

    def _gate_postgres_span_list(
        self,
        request,
        instances: list[ObservationSpan],
        rows: list[dict[str, Any]],
    ) -> None:
        """Apply page recording rules in place to serialized Postgres span rows."""
        from tracer.services import simulation_recordings
        from tracer.services.simulation_recordings import (
            TracePageRecordingGate,
            recording_resource_marks,
            request_organization,
            request_recording_memo,
        )

        if not rows:
            return
        organization = request_organization(request)
        recording_memo = request_recording_memo(request)
        deadline = ReadDeadline.start(SPAN_LIST_WALL_DEADLINE_MS)

        try:
            page_traces: list[tuple[str, str] | None] = [
                (
                    (str(obj.project_id), str(obj.trace_id))
                    if obj.project_id and obj.trace_id
                    else None
                )
                for obj in instances
            ]
            # Fresh dict per row so PageRecordingGate keys each row distinctly by id().
            row_attributes: list[dict[str, Any]] = [
                dict(row["span_attributes"])
                if isinstance(row.get("span_attributes"), dict)
                else {}
                for row in rows
            ]
            row_metadata = [row.get("metadata") for row in rows]
            row_resources = [
                recording_resource_marks(obj.resource_attributes) for obj in instances
            ]
            trace_keys = list(dict.fromkeys(filter(None, page_traces)))
            trace_metadata_by_key = _batch_trace_row_metadata(trace_keys)
            trace_sibling_spans_by_key, over_bound = _batch_pg_trace_span_marks(
                trace_keys
            )
            # Served in strict mode below, so their evidence is not read.
            trace_keys = [key for key in trace_keys if key not in over_bound]

            gate_attributes = list(row_attributes)
            gate_traces: list[tuple[str, str] | None] = list(page_traces)
            gate_metadata = list(row_metadata)
            gate_resources = list(row_resources)
            for meta_key, trace_meta in trace_metadata_by_key.items():
                gate_attributes.append({})
                gate_traces.append(meta_key)
                gate_metadata.append(trace_meta)
                gate_resources.append(None)
            for sib_key, sibling_spans in trace_sibling_spans_by_key.items():
                for sib in sibling_spans:
                    sib_attrs = sib["span_attributes"]
                    gate_attributes.append(
                        dict(sib_attrs) if isinstance(sib_attrs, dict) else {}
                    )
                    gate_traces.append(sib_key)
                    gate_metadata.append(sib["metadata"])
                    gate_resources.append(sib["resource_marks"])

            triples = list(
                zip(gate_attributes, gate_metadata, gate_resources, strict=True)
            )
            evidence = None
            if trace_keys and (
                simulation_recordings.spans_may_link_a_call(
                    organization, triples, recording_memo
                )
                or simulation_recordings.read_resource_marked_traces(
                    trace_keys,
                    execute=simulation_recordings.evidence_execute,
                    deadline=deadline,
                )
            ):
                # A trace ClickHouse holds no row of is served in strict mode,
                # as the trace headers serve it.
                evidence = simulation_recordings.read_trace_evidence(
                    trace_keys,
                    execute=simulation_recordings.evidence_execute,
                    deadline=deadline,
                    missing="strict",
                    memo=recording_memo,
                )

            recording_gate = TracePageRecordingGate(
                organization,
                gate_attributes,
                gate_traces,
                span_metadata=gate_metadata,
                span_resources=gate_resources,
                evidence=evidence,
                memo=recording_memo,
            )
            for row, attrs, page_trace in zip(
                rows, row_attributes, page_traces, strict=True
            ):
                if page_trace in over_bound:
                    simulation_recordings.strict_mode_payload(row)
                    continue
                if isinstance(row.get("span_attributes"), dict):
                    row["span_attributes"] = recording_gate.attributes(
                        attrs, page_trace
                    )
                recording_gate.payload(row, attrs, page_trace)
            deadline.remaining_ms(floor_ms=1)
        except _SpanRecordingsUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed on lookup/evidence error
            if not (
                isinstance(
                    exc,
                    (
                        DatabaseError,
                        RecordingLookupUnavailable,
                        TraceEvidenceUnavailable,
                        ReadDeadlineExceeded,
                    ),
                )
                or is_clickhouse_api_read_unavailable_error(exc)
            ):
                raise
            logger.warning(
                "postgres_span_list_recordings_unavailable",
                error_type=type(exc).__name__,
            )
            raise _SpanRecordingsUnavailable("span recordings unavailable") from exc

    def update(self, request, *args, **kwargs):
        # Gate before mutating so withheld spans cannot be detached or stripped
        # of link metadata and unavailable gates fail closed with zero DB write.
        # (No docstring: it would become the API description.)
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        pre_project_id = instance.project_id
        pre_trace_id = instance.trace_id
        pre_attrs = copy.deepcopy(instance.span_attributes)
        pre_metadata = copy.deepcopy(instance.metadata)
        pre_resource = copy.deepcopy(instance.resource_attributes)
        pre_payload = dict(self.get_serializer(instance).data)

        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)

        validated = serializer.validated_data
        post_trace_id = (
            getattr(validated["trace"], "pk", validated["trace"])
            if "trace" in validated
            else pre_trace_id
        )
        post_project_id = (
            getattr(validated["project"], "pk", validated["project"])
            if "project" in validated
            else pre_project_id
        )
        reparented = str(post_trace_id or "") != str(pre_trace_id or "") or str(
            post_project_id or ""
        ) != str(pre_project_id or "")
        metadata_changed = (
            "metadata" in validated and validated["metadata"] != pre_metadata
        )
        # Moving the span or changing its metadata can drop a link, so it waits
        # for a verdict. Any other edit only needs a safe response body.
        missing: Literal["unavailable", "strict"] = (
            "unavailable" if reparented or metadata_changed else "strict"
        )
        try:
            _, _, pre_withheld = self._gate_postgres_single_span(
                request, instance, pre_payload, missing=missing
            )
        except _SpanRecordingsUnavailable:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Span data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        if pre_withheld and (reparented or metadata_changed):
            return self._gm.bad_request(
                "Trace, project, and metadata cannot be modified on this span."
            )

        if reparented or metadata_changed:
            target_stub = SimpleNamespace(
                id=instance.id,
                project_id=post_project_id,
                trace_id=post_trace_id,
                span_attributes=pre_attrs,
                metadata=validated.get("metadata", pre_metadata),
                resource_attributes=pre_resource,
            )
            try:
                self._gate_postgres_single_span(
                    request, target_stub, dict(pre_payload), missing=missing
                )
            except _SpanRecordingsUnavailable:
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Span data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )

        self.perform_update(serializer)

        if getattr(instance, "_prefetched_objects_cache", None):
            instance._prefetched_objects_cache = {}

        data = dict(serializer.data)
        from tracer.services.simulation_recordings import (
            recording_resource_marks,
            strict_mode_payload,
        )

        pre_snapshot = {
            "span_attributes": pre_attrs,
            "metadata": pre_metadata,
            "resource_marks": recording_resource_marks(pre_resource),
        }
        try:
            data, _, _ = self._gate_postgres_single_span(
                request,
                instance,
                data,
                extra_trace_spans=(pre_snapshot,),
                force_withhold=pre_withheld,
            )
        except _SpanRecordingsUnavailable:
            # The edit is saved: an error would invite the client to send it
            # again. With no verdict, the span is echoed with no URL.
            data = strict_mode_payload(data)
        return Response(data)

    def list(self, request, *args, **kwargs):
        # Apply trace recording rules to Postgres span rows before serving.
        # (No docstring: it would become the API description.)
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        instances = list(page if page is not None else queryset)
        serializer = self.get_serializer(instances, many=True)
        rows = list(serializer.data)
        try:
            self._gate_postgres_span_list(request, instances, rows)
        except _SpanRecordingsUnavailable:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Span data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        if page is not None:
            return self.get_paginated_response(rows)
        return Response(rows)


def get_observation_spans(filters):
    """
    Fetch an observation span based on its ID.
    Filters is a required object that must contain the following fields:
    - project_id (optional)
    - project_version_id (optional)
    - trace_id (optional)

    CH25-TODO: this helper feeds the legacy compare_traces and the
    PG-only retrieve fallback (now removed). The orphaned-span tree
    walk + dummy-parent construction is too entangled with the PG
    schema to lift to CH without a dedicated reader method (would
    need orphaned-span detection that compares parent_span_id against
    the same trace's id set). Staying PG-only until compare_traces is
    either retired or its callers move to the CH retrieve path.
    """
    project_id = filters.get("project_id", None)
    project_version_id = filters.get("project_version_id", None)
    trace_id = filters.get("trace_id", None)

    if not project_id and not project_version_id and not trace_id:
        raise Exception(
            "At least one of the following fields is required: observation_span_id, project_id, project_version_id, trace_id."
        )

    base_filters = {
        "project": project_id,
        "project_version": project_version_id,
        "trace": trace_id,
    }
    base_filters = {k: v for k, v in base_filters.items() if v is not None}

    response_data = []

    # Process actual parent spans
    response_data.extend(_process_parent_spans(base_filters))

    # Process orphaned spans
    response_data.extend(_process_orphaned_spans(base_filters))

    return response_data


def fetch_children_span_ids(root_span: ObservationSpan):
    try:
        rows = SQL_query_handler.fetch_children_ids_query(str(root_span.id))

        result_ids = [str(row[0]) for row in rows]

        return result_ids

    except Exception as e:
        logger.exception(f"Error in fetching children span ids: {str(e)}")
        return []


def _stored_span_events(value):
    """Drop file-read evidence and keep the value's form (JSON text or list)."""
    if value is None:
        return None
    events = stored_events(value)
    return json.dumps(events) if isinstance(value, str) else events


def fetch_children(root_span: ObservationSpan):
    try:
        close_old_connections()

        span_map = {}  # span_id -> span data structure
        parent_map = {}  # span_id -> parent_id

        rows = SQL_query_handler.fetch_children_query(str(root_span.id))
        updated_rows = [
            {
                "id": row[0],
                "parent_span_id": row[1],
                "name": row[2],
                "observation_type": row[3],
                "prompt_tokens": row[4],
                "total_tokens": row[5],
                "latency_ms": row[6],
                "completion_tokens": row[7],
                "span_events": _stored_span_events(row[8]),
                "trace_id": row[9],
                "cost": row[10],
            }
            for row in rows
        ]

        # Batch queries to reduce DB hits
        total_span_ids = [span["id"] for span in updated_rows]

        eval_counts = fetch_evals_count(total_span_ids)
        annotation_counts = fetch_annotation_count(
            total_span_ids, project_id=root_span.project_id
        )

        # Build span objects
        for span in updated_rows:
            data = span
            if data["cost"] and data["cost"] > 0:
                data["cost"] = round(data["cost"], 6)
            data["total_evals_count"] = eval_counts.get(span["id"], 0)
            data["total_annotations_count"] = annotation_counts.get(span["id"], 0)
            span_map[span["id"]] = {"observation_span": data, "children": []}
            parent_map[span["id"]] = span["parent_span_id"]

        # Build tree
        root_data = {
            "id": root_span.id,
            "name": root_span.name,
            "observation_type": root_span.observation_type,
            "prompt_tokens": root_span.prompt_tokens,
            "total_tokens": root_span.total_tokens,
            "latency_ms": root_span.latency_ms,
            "completion_tokens": root_span.completion_tokens,
            "span_events": _stored_span_events(root_span.span_events),
            "total_evals_count": eval_counts.get(root_span.id, 0),
            "total_annotations_count": annotation_counts.get(root_span.trace.id, 0),
            "trace_id": str(root_span.trace.id),
            "parent_span_id": str(root_span.parent_span_id),
            "cost": (
                round(root_span.cost, 6) if root_span.cost and root_span.cost > 0 else 0
            ),
        }
        root_node = {"observation_span": root_data, "children": []}
        span_map[root_span.id] = root_node

        for span_id, node in span_map.items():
            parent_id = parent_map.get(span_id)
            if parent_id is not None and parent_id in span_map:
                children_list = span_map[parent_id].get("children", [])
                if isinstance(children_list, list):
                    children_list.append(node)

        return root_node["children"]

    except Exception as e:
        logger.exception(f"Error in fetching children: {str(e)}")
    finally:
        close_old_connections()


def fetch_annotation_count(span_ids: list[str], *, project_id=None):
    """
    Fetch annotation count for a list of span ids scoped to project_id when provided.

    Args:
        span_ids (list[str]): List of span ids
        project_id: Optional tracer project id to isolate collector-span scores
    Returns:
        dict: Dictionary mapping span id to annotation count
    """
    qs = Score.objects.filter(
        observation_span_id__in=span_ids,
        deleted=False,
    )
    if project_id is not None:
        qs = qs.filter(
            Q(tracer_project_id=project_id)
            | Q(tracer_project_id__isnull=True, observation_span__project_id=project_id)
        )
    annotation_results = qs.values("observation_span_id").annotate(count=Count("id"))

    return {row["observation_span_id"]: row["count"] for row in annotation_results}


def fetch_evals_count(span_ids: list[str]):
    """
    Fetch evals count for a list of span ids.

    Args:
        span_ids (list[str]): List of span ids
    Returns:
        dict: Dictionary mapping span id to evals count
    """
    eval_results = (
        EvalLogger.objects.filter(observation_span_id__in=span_ids)
        .values("observation_span_id")
        .annotate(count=Count("id"))
    )

    return {row["observation_span_id"]: row["count"] for row in eval_results}


def _process_parent_spans(base_filters):
    """
    Process spans that have no parent (root spans).

    Args:
        base_filters (dict): Base query filters

    Returns:
        list: List of observation span data with children
    """
    parent_filters = {**base_filters, "parent_span_id__isnull": True}
    parent_spans = ObservationSpan.objects.filter(**parent_filters).order_by(
        "start_time"
    )

    return [_build_span_response(parent_span) for parent_span in parent_spans]


def _process_orphaned_spans(base_filters):
    """
    Process orphaned spans (spans with missing parents) and create dummy parents.

    Args:
        base_filters (dict): Base query filters

    Returns:
        list: List of dummy parent spans with their orphaned children
    """
    orphaned_spans = _find_orphaned_spans(base_filters)
    if not orphaned_spans:
        return []

    orphaned_groups = _group_orphaned_spans_by_parent(orphaned_spans)
    return [
        _create_dummy_parent_response(parent_id, children, base_filters)
        for parent_id, children in orphaned_groups.items()
    ]


def _find_orphaned_spans(base_filters):
    """
    Find spans that reference non-existent parent spans.

    Args:
        base_filters (dict): Base query filters

    Returns:
        list: List of orphaned ObservationSpan objects
    """
    parent_exists = ObservationSpan.objects.filter(
        id=OuterRef("parent_span_id"), **base_filters
    )

    orphaned_spans = (
        ObservationSpan.objects.filter(**base_filters, parent_span_id__isnull=False)
        .annotate(parent_exists=Exists(parent_exists))
        .filter(parent_exists=False)
    )

    return list(orphaned_spans)


def _group_orphaned_spans_by_parent(orphaned_spans):
    """
    Group orphaned spans by their missing parent_span_id.

    Args:
        orphaned_spans (list): List of orphaned ObservationSpan objects

    Returns:
        dict: Dictionary mapping parent_id to list of child spans
    """
    orphaned_groups = defaultdict(list)
    for span in orphaned_spans:
        orphaned_groups[span.parent_span_id].append(span)
    return orphaned_groups


def _create_dummy_parent_response(missing_parent_id, child_spans, base_filters):
    """
    Create a dummy parent span response for orphaned children.

    Args:
        missing_parent_id (str): ID of the missing parent span
        child_spans (list): List of orphaned child spans
        base_filters (dict): Base query filters

    Returns:
        dict: Dummy parent span response with children
    """
    earliest_child = child_spans[0]

    dummy_parent_data = _create_dummy_parent_data(
        missing_parent_id, earliest_child, base_filters
    )

    dummy_children = [_build_span_response(child_span) for child_span in child_spans]

    return {"observation_span": dummy_parent_data, "children": dummy_children}


def _create_dummy_parent_data(missing_parent_id, reference_child, base_filters):
    """
    Create dummy parent span data structure.

    Args:
        missing_parent_id (str): ID of the missing parent span
        reference_child (ObservationSpan): Child span to inherit org data from
        base_filters (dict): Base query filters

    Returns:
        dict: Dummy parent span data
    """
    return {
        "id": missing_parent_id,
        "project": base_filters.get("project"),
        "project_version": base_filters.get("project_version"),
        "trace": base_filters.get("trace"),
        "parent_span_id": None,
        "name": f"[Missing Span] {missing_parent_id}",
        "observation_type": "unknown",
        "org_id": reference_child.org_id,
        "org_user_id": reference_child.org_user_id,
        "metadata": {"is_dummy": True, "reason": "Parent span not yet exported"},
    }


def _build_span_response(span):
    """
    Build span response with eval and annotation counts.

    Args:
        span (ObservationSpan): The observation span object

    Returns:
        dict: Span response with observation_span data and children
    """
    data = ObservationSpanSerializer(span).data

    if data["cost"] and data["cost"] > 0:
        data["cost"] = round(data["cost"], 6)

    data["total_evals_count"] = _get_evals_count(span.id)
    data["total_annotations_count"] = _get_annotations_count(span)

    if data["prompt_version"]:
        try:
            prompt_version = PromptVersion.objects.get(
                id=data["prompt_version"],
                original_template__organization_id=span.project.organization_id,
            )
            data["prompt_template_id"] = str(prompt_version.original_template.id)
            data["prompt_name"] = (
                str(prompt_version.original_template.name)
                + " - "
                + str(prompt_version.template_version)
            )

        except PromptVersion.DoesNotExist:
            data["prompt_version"] = None

    return {"observation_span": data, "children": fetch_children(span)}


def _get_evals_count(span_id):
    """
    Get evaluation count for a span.

    Args:
        span_id (str): The span ID

    Returns:
        int: Number of evaluations
    """
    count = EvalLogger.objects.filter(observation_span_id=span_id).count()
    return count if count is not None else 0


def _get_annotations_count(span):
    """
    Get annotation count for a span, keyed on both span id and tracer project id.

    Args:
        span (ObservationSpan): The observation span object

    Returns:
        int: Number of annotations
    """
    qs = Score.objects.filter(observation_span=span, deleted=False)
    project_id = getattr(span, "project_id", None)
    if project_id is not None:
        qs = qs.filter(
            Q(tracer_project_id=project_id) | Q(tracer_project_id__isnull=True)
        )
    count = qs.count()
    return count if count is not None else 0
