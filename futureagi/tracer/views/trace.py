import ast
import concurrent.futures
import contextlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from django.conf import settings
from django.contrib.postgres.aggregates import ArrayAgg
from django.core.cache import cache
from django.db import (
    DatabaseError,
    InterfaceError,
    OperationalError,
    models,
    transaction,
)
from django.db.models import (
    Avg,
    BooleanField,
    Case,
    Count,
    Exists,
    F,
    FloatField,
    IntegerField,
    JSONField,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce, JSONObject, Round
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet

from accounts.models.organization_membership import OrganizationMembership
from accounts.stream_access import (
    IncrementalStreamingHttpResponse,
    stream_while_member,
)
from model_hub.models.score import Score
from model_hub.utils.eval_list import derive_output_type
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.base_viewset import BaseModelViewSetMixin
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.serializer_fields import StringOrObjectField
from tracer.models.custom_eval_config import CustomEvalConfig, EvalOutputType
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project, ProjectSourceChoices
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.models.why import NOT_A_RESCORE_COPY as _NOT_A_RESCORE_COPY
from tracer.renderers import TraceDetailJSONRenderer
from tracer.selectors.trace_filter_reads import (
    CURSOR_REQUIRED_CODE,
    CURSOR_REQUIRED_MESSAGE,
    MAX_NUMBERED_PAGE_WORK_ROWS,
    PAGE_DEPTH_EXCEEDED_CODE,
    PAGE_DEPTH_EXCEEDED_MESSAGE,
    bounded_filter_floor_order,
    bounded_numbered_page_depth_exceeded,
    long_filtered_read_requires_cursor,
    numbered_page_depth_exceeded,
)
from tracer.serializers.filters import (
    ObserveGraphDataQuerySerializer,
    ObserveGraphDataResponseSerializer,
    PageDepthExceededErrorSerializer,
)
from tracer.serializers.topics_assignments import (
    TraceExportTopicQuerySerializer,
    TraceListTopicQuerySerializer,
    TraceObserveListTopicQuerySerializer,
    TraceVoiceCallListTopicQuerySerializer,
)
from tracer.serializers.trace import (
    MAX_ATTRIBUTE_KEY_BYTES,
    MAX_ATTRIBUTE_KEYS,
    TraceAgentGraphQuerySerializer,
    TraceAgentGraphResponseSerializer,
    TraceBookmarkQuerySerializer,
    TraceBookmarkResponseSerializer,
    TraceBookmarkUpdateSerializer,
    TraceDetailQuerySerializer,
    TraceDetailResponseSerializer,
    TraceEvalNamesQuerySerializer,
    TraceEvalNamesResponseSerializer,
    TraceGraphDataRequestSerializer,
    TraceIndexQuerySerializer,
    TraceListPaginatedResponseSerializer,
    TraceListTableRowSerializer,
    TraceNavigationResponseSerializer,
    TraceObserveIndexQuerySerializer,
    TraceObserveListResponseSerializer,
    TracePropertiesResponseSerializer,
    TracePrototypeListResponseSerializer,
    TraceSerializer,
    TraceVoiceCallDetailQuerySerializer,
    TraceVoiceCallDetailResponseSerializer,
    TraceVoiceCallListQuerySerializer,
    TraceVoiceCallListResponseSerializer,
    TraceVoiceCallRowSerializer,
    UserCodeExampleResponseSerializer,
    UsersQuerySerializer,
    UsersResponseSerializer,
)
from tracer.services.attachments.control_plane import ControlPlaneReader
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
    fetch_agent_graph_ch,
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
    list_cursor_boundary_fingerprint,
    pin_filter_seed_witness_slack,
    read_filter_seed_witness_slack,
    snapshot_cursor_supported,
)
from tracer.services.clickhouse.list_page_contract import list_page_exactness
from tracer.services.clickhouse.list_request_deadline import (
    bounded_list_postgres_reads,
    bounded_list_request,
)
from tracer.services.clickhouse.page_dedup import paginate_deduped
from tracer.services.clickhouse.query_builders.base import NIL_UUID, BaseQueryBuilder
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    TRACE_SIMULATION_EXCLUSION_FILTER,
    TRACE_SIMULATION_ONLY_FILTER,
    UnsupportedFilterShapeError,
)
from tracer.services.clickhouse.query_builders.trace_list import (
    choice_labels,
    per_choice_from_str_lists,
)
from tracer.services.clickhouse.query_builders.user_list import (
    UnsupportedBoundedUserListQuery,
)
from tracer.services.clickhouse.query_builders.voice_call_list import (
    VOICE_CALL_ROOT_FILTER,
    VOICE_CALL_SIMULATOR_EXCLUSION_FILTER,
    VOICE_CALL_SIMULATOR_ONLY_FILTER,
)
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.read_budget import (
    ReadDeadline,
    ReadDeadlineExceeded,
    is_clickhouse_api_read_unavailable_error,
    is_clickhouse_query_error,
    is_read_budget_error,
)
from tracer.services.clickhouse.skill_replay_errors import (
    SKILL_LIST_TOO_LARGE_MESSAGE,
    is_skill_replay_overflow,
)
from tracer.services.clickhouse.v2 import trajectory_hydration as _trajectory_hydration
from tracer.services.clickhouse.v2.query_builders.agent_graph import (
    AgentGraphQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_enabled
from tracer.services.clickhouse.v2.saved_tags_overlay import parse_ingested_tags
from tracer.services.clickhouse.v2.saved_tags_writer import (
    ENTITY_TRACE,
    MAX_TAGS,
    InvalidTagsError,
    SavedTagsError,
    clamp_redacted_tag_items,
    normalize_tag_items,
    trace_project_in_scope,
    write_saved_tags,
)
from tracer.services.clickhouse.v2.span_reader import merge_span_attributes
from tracer.services.clickhouse.v2.span_selectors import (
    bound_observe_list_value,
    flatten_span_attributes_into_entry,
    merge_content_rows,
    merged_row_span_attributes,
)
from tracer.services.clickhouse.v2.trace_detail_reads import (
    TRACE_DETAIL_DEADLINE_MS,
    TraceDetailNotFound,
    TraceDetailReadUnavailable,
    read_trace_detail,
)
from tracer.services.clickhouse.v2.trace_writer import mirror_traces_on_commit
from tracer.services.eval_tasks.entries import soft_delete_eval_results
from tracer.services.eval_tiles import (
    build_eval_rollup,
    count_column_metadata,
    select_latest_completed,
)
from tracer.services.exact_aggregation_cache import (
    refresh_failure_seconds,
    snapshot_cache_key,
)
from tracer.services.filter_attestation import (
    applied_filter_attestation,
    graph_execution_filters,
    graph_query_evidence,
)
from tracer.services.filter_principal_context import (
    FilterPrincipalContextError,
    bind_request_my_annotations_principal,
)
from tracer.services.observability_providers import ObservabilityService
from tracer.services.score_analytics import list_cell
from tracer.services.simulation_recordings import (
    RecordingLookupUnavailable,
    TraceEvidenceUnavailable,
    TracePageRecordingGate,
    served_alike_in_strict_mode,
    span_call_links,
    span_metadata_object,
    strict_mode_payload,
    strict_mode_value,
    trace_evidence_key,
    verdict_free_trace_keys,
)
from tracer.services.simulation_visibility import (
    SIMULATION_FILTER_EXCLUDE,
    SIMULATION_FILTER_INCLUDE,
    SIMULATION_FILTER_ONLY,
    resolve_simulation_filter,
)
from tracer.services.topics.observe_filter import (
    TOPIC_NOT_APPLIED_MESSAGE,
    TRACE_LIST_MAX_IDS,
    TopicTooLarge,
    apply_topic_filter,
    attach_topic_meta,
    chart_topic_filters,
    holds_topic,
    project_of_query,
    project_of_version,
    topic_not_applied,
)
from tracer.services.trace_source_navigation import classify_trace_source
from tracer.services.users_list_manager import USER_EXPORT_PAGE_SIZE, UsersListManager
from tracer.utils.annotations import (
    build_annotation_subqueries as _build_annotation_subqueries_impl,
)
from tracer.utils.attribute_accessor import span_raw_log
from tracer.utils.bounded_csv import (
    BOUNDED_EXPORT_PAGE_SIZE,
    bounded_page_csv_response,
)
from tracer.utils.create_otel_span import scrub_pii_in_trace_rows
from tracer.utils.filters import FilterEngine
from tracer.utils.helper import (
    eval_output_type_for_config,
    flatten_eval_score_into_entry,
    get_annotation_labels_by_project,
    get_annotation_labels_for_project,
    get_default_trace_config,
    get_project_eval_configs,
    update_column_config_based_on_eval_config,
    update_span_column_config_based_on_annotations,
)
from tracer.utils.otel import CallAttributes, ConversationAttributes
from tracer.utils.property_registry import validate_property_graph_namespace
from tracer.utils.request_authority import (
    CurrentTraceAuthorityMixin,
    read_data_post,
    write_access_under_lock,
)
from tracer.utils.request_authority import (
    project_queryset_for_request as _project_queryset_for_request,
)
from tracer.utils.request_authority import (
    project_workspace_scope_q as _project_workspace_scope_q,
)
from tracer.utils.sdk_urls import sdk_url_lines
from tracer.utils.skill_files_read import nonspan_attributes, stored_file_attributes
from tracer.utils.workspace_scope import request_project_queryset
from tracer.views.observation_span import _relation_id_key_error, get_observation_spans

logger = structlog.get_logger(__name__)

ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    500: ApiErrorResponseSerializer,
}

# Typed core columns owned by the list row serializers. Custom span-attribute
# projections must never overwrite these keys with raw attribute values of
# arbitrary JSON types, or generated response parsers reject the whole page.
_TRACE_ROW_CORE_KEYS = frozenset(TraceListTableRowSerializer._declared_fields)
_VOICE_CALL_ROW_CORE_KEYS = frozenset(TraceVoiceCallRowSerializer._declared_fields)

# Trajectory-store read errors a list or export view leaves to the global
# handler (accounts.authentication.custom_exception_handler): a 503, with
# Retry-After when retrying can help, never a 500.
_TRAJECTORY_READ_ERRORS = (
    _trajectory_hydration.TrajectoryHydrationUnavailable,
    _trajectory_hydration.TrajectoryContentUnavailable,
)

# Deterministic refusals: the same request is refused the same way every time,
# so these messages say what to change instead of asking for a retry. Status
# and code stay as they were, since clients may key on them.
TRACE_LIST_EXACT_TOTAL_UNAVAILABLE_MESSAGE = (
    "An exact total is not available for this request. Send cursor_mode=true "
    "to page through the traces, or leave out allow_sampled to accept a "
    "lower-bound total."
)
TRACE_DETAIL_SPAN_LIMIT_MESSAGE = (
    "This trace has more than 1,000 spans, which is more than trace details "
    "can open. Filter the span list by this trace ID to see its spans."
)

# All trace-list reads share a 9.5-second interactive ceiling.
# Every candidate and enrichment statement receives only the request's
# remaining time; concurrent finite page hydration therefore cannot extend the
# endpoint beyond that wall deadline.
TRACE_LIST_WALL_DEADLINE_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
# Upper bound on the bookmarked-trace id set bound into the list's IN/NOT IN
# predicate (most recently bookmarked first).
TRACE_BOOKMARK_FILTER_MAX_IDS = 5000
TRACE_LIST_CANDIDATE_DEADLINE_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
TRACE_LIST_ENRICHMENT_TIMEOUT_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
# The recording gate of a page of trace rows (the trace row list, the trace
# comparison) runs under one wall of its own: each ClickHouse statement is
# stopped by the server at what is left of it, no Postgres statement starts
# after it, and a page whose gate does not finish within it is unavailable.
TRACE_ROW_RECORDING_GATE_WALL_MS = TRACE_LIST_WALL_DEADLINE_MS
# A cursor page of the observe trace list stops acquiring rows here and
# publishes the rows found so far plus a resumable checkpoint. Numbered pages,
# the prototype list and voice lanes cannot resume, so they keep the candidate
# deadline above; hydration stays under the request wall.
TRACE_LIST_PAGE_WALL_MS = settings.TRACE_LIST_PAGE_WALL_MS
# Short dedicated wall for the trace row list's recording gate so a busy page
# fails closed fast instead of holding the full interactive analytics wall.
TRACE_LIST_RECORDING_GATE_WALL_MS = TRACE_LIST_PAGE_WALL_MS
# Short backoff after a failed trace-row-list recording gate so consecutive
# pages fail closed immediately instead of repeating the timed-out read.
TRACE_LIST_RECORDING_GATE_BACKOFF_SECONDS = 60
_TRACE_LIST_RECORDING_GATE_BACKOFF_NAMESPACE = "trace-list-recording-gate-backoff"
TRACE_LIST_RECORDING_WITHHELD_FIELD = "recordings_withheld"
TRACE_LIST_RECORDING_WITHHELD_HEADER = "X-FI-Recordings-Withheld"
# Cap how long page-zero trace list requests wait on the optional
# skill-links probe before returning the completed page without the hint.
TRACE_LIST_SKILL_PROBE_WAIT_MS = int(
    getattr(settings, "TRACE_LIST_SKILL_PROBE_WAIT_MS", 1_000)
)
# Page-local content/attribute hydration is exact but can still make ClickHouse
# read a wide part when a caller requests the serializer's 500-row maximum.
# High-volume qualification showed 100 identities remain below the locked
# 512 MiB per-query read ceiling while a single 500-identity replay can cross it
# on a continuation page. Split only the finite public page; every chunk is
# still required and the response fails closed if any chunk is unavailable.
TRACE_LIST_ENRICHMENT_CHUNK_SIZE = settings.TRACE_LIST_ENRICHMENT_CHUNK_SIZE
# Enrichments are page-local and individually bounded, but fanning every
# optional field out at once can exceed ClickHouse's admission limit on a busy
# tenant. Two workers retain overlap without turning one list request into a
# five-query concurrency spike.
TRACE_LIST_ENRICHMENT_MAX_WORKERS = settings.TRACE_LIST_ENRICHMENT_MAX_WORKERS
# The annotation relation is exact, but PostgreSQL score discovery must not
# materialize an unbounded project history into one request. 50k scored span
# identities is intentionally above the former 5,001-row regression while
# still placing a hard ceiling on Python memory and the subsequent CH IN set.
# Pages above this bound fail closed (503); they are never silently truncated.
TRACE_LIST_ANNOTATION_SCORE_SPAN_LIMIT = settings.TRACE_LIST_ANNOTATION_SCORE_SPAN_LIMIT
# WHICH KNOB BINDS. The selector merges its own _READ_SETTINGS (whose
# max_threads is FILTER_SELECTOR_MAX_THREADS, still 1) UNDER whatever the
# caller passes as read_settings, so on this path the dict below is what
# reaches ClickHouse - FILTER_SELECTOR_MAX_THREADS is a different spec and does
# not bind here. Verified server-side against system.query_log: every seed
# statement of a measured read reported Settings['max_threads'] = the value
# below. Two phases pin themselves lower regardless and are unaffected: root /
# population time discovery clamp to 1, and the density probe to 1.
#
# Two workers, not one. Measured on the same statements at both settings: a
# dense four-hour bounded-witness seed ran 3.8 s at one worker and 1.76 s at
# two, and the heavy statement of a frozen-END read went ~11.0 s to 5.27 s with
# byte-identical reads. One worker was leaving the interactive list read a
# factor of two slower for no safety the byte and memory caps below do not
# already provide.
TRACE_LIST_READ_SETTINGS = {
    "max_threads": 2,
    "max_block_size": settings.OBSERVABILITY_LIST_MAX_BLOCK_SIZE,
    "max_memory_usage": settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES,
    "max_bytes_to_read": settings.OBSERVABILITY_LIST_MAX_BYTES,
    "max_result_rows": settings.OBSERVABILITY_LIST_MAX_RESULT_ROWS,
    "read_overflow_mode": "throw",
    "result_overflow_mode": "throw",
    "timeout_overflow_mode": "throw",
}
_VOICE_CONTENT_MAX_QUERY_ATTEMPTS = settings.VOICE_CONTENT_MAX_QUERY_ATTEMPTS
VOICE_CALL_EXPORT_FIELDNAMES = (
    "ID",
    "Call ID",
    "Phone Number",
    "Call Type",
    "Status",
    "Started At",
    "Ended At",
    "Duration (s)",
    "Recording URL",
    "Stereo Recording URL",
    "Call Summary",
    "Overall Score",
    "Response Time (ms)",
    "Cost (cents)",
    "Ended Reason",
    "Transcript",
)
TRACE_NAVIGATION_CANDIDATE_LIMIT = settings.OBSERVABILITY_NAVIGATION_CANDIDATE_LIMIT
TRACE_NAVIGATION_SCAN_PAGE_SIZE = settings.OBSERVABILITY_NAVIGATION_SCAN_PAGE_SIZE
TRACE_NAVIGATION_MAX_QUERIES = settings.OBSERVABILITY_NAVIGATION_MAX_QUERIES
TRACE_NAVIGATION_WALL_DEADLINE_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
# The wall of the voice call detail's reads: the detail read and, where a span
# of the call has stored rows the detail does not serve, its recording
# evidence read. They share the trace detail's wall, which runs the same reads.
VOICE_CALL_DETAIL_DEADLINE_MS = TRACE_DETAIL_DEADLINE_MS
_CLICKHOUSE_ERROR_CODE_RE = re.compile(r"\bcode:\s*(\d+)\b", re.IGNORECASE)
_OPTIONAL_USER_ENRICHMENT_ERROR_CODES = frozenset({497})


class AnnotationScoreReadBoundExceeded(ReadDeadlineExceeded):
    """Exact annotation hydration cannot fit its bounded read contract."""


class VoiceContentHydrationIncomplete(RuntimeError):
    """Exact selected voice-root content could not be reconstructed."""


def _json_payload_bytes(rows) -> int:
    """The bytes the page payload counter charges for ``rows``."""
    return len(
        json.dumps(rows, default=str, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    )


# A trace row's trace, as the evidence read keys it: ``(project_id, trace_id)``.
TraceRowKey = tuple[str, str]


class TraceRowRecordingsUnavailable(RuntimeError):
    """The recording gate of a page of trace rows did not finish.

    A read failed or ran out of time, so no verdict was reached: the page is
    unavailable rather than served, or served in strict mode with a marker.
    """

    def __init__(
        self,
        message: str,
        *,
        clear_trace_keys: frozenset[TraceRowKey] = frozenset(),
    ) -> None:
        super().__init__(message)
        self.clear_trace_keys: frozenset[TraceRowKey] = clear_trace_keys


class _TraceRowRecordingGateBackedOff(TraceEvidenceUnavailable):
    """The trace-row-list recording gate skipped a read during failure backoff."""


def _trace_list_recording_gate_backoff_seconds() -> int:
    return min(TRACE_LIST_RECORDING_GATE_BACKOFF_SECONDS, refresh_failure_seconds())


def _recording_gate_backoff_keys(
    organization: Any, rows: Iterable[Mapping[str, Any]]
) -> tuple[str, ...]:
    org_id = str(getattr(organization, "id", organization) or "unknown")
    project_ids = sorted({str(row["project"]) for row in rows if row.get("project")})
    scopes: list[dict[str, str]] = (
        [
            {"organization_id": org_id, "project_id": project_id}
            for project_id in project_ids
        ]
        if project_ids
        else [{"organization_id": org_id}]
    )
    return tuple(
        snapshot_cache_key(_TRACE_LIST_RECORDING_GATE_BACKOFF_NAMESPACE, scope)
        for scope in scopes
    )


def _recording_gate_in_backoff(keys: Sequence[str]) -> bool:
    if not keys:
        return False
    try:
        return bool(cache.get_many(keys))
    except Exception:
        logger.warning("trace_row_recording_gate_backoff_unavailable", exc_info=True)
        return False


def _remember_recording_gate_failure(keys: Sequence[str]) -> None:
    if not keys:
        return
    timeout = _trace_list_recording_gate_backoff_seconds()
    if timeout <= 0:
        return
    try:
        cache.set_many(dict.fromkeys(keys, 1), timeout=timeout)
    except Exception:
        logger.warning("trace_row_recording_gate_backoff_unavailable", exc_info=True)


def _trace_row_key(project_id: Any, trace_id: Any) -> TraceRowKey | None:
    """A trace row's ``(project_id, trace_id)``; ``None`` where either is
    missing."""
    if not project_id or not trace_id:
        return None
    return (str(project_id), str(trace_id))


def _trace_evidence_execute(
    sql: str,
    params: dict[str, Any],
    statement_settings: dict[str, Any],
    timeout_ms: int,
) -> list[dict[str, Any]]:
    """Run one statement of the evidence read of a page of trace rows.

    As ``evidence_execute`` runs it: its own settings are sent as given,
    merged with none of the page's read settings, and the server stops it at
    ``timeout_ms`` (what is left of the page's wall), never later than one
    enrichment read of the page.
    """
    from tracer.services.simulation_recordings import evidence_execute

    return evidence_execute(
        sql,
        params,
        statement_settings,
        min(int(timeout_ms), int(TRACE_LIST_ENRICHMENT_TIMEOUT_MS)),
    )


class _TraceRowGate:
    """The recording gate of a page of trace rows read from the trace store,
    each row by its trace (``_trace_row_gate``).

    A row whose trace is withheld (``TracePageRecordingGate``) is served in
    strict mode, with no URL at all; so is a row with no trace key where the
    page's traces were read, as its trace has no verdict. Any other row is
    served as the gate serves it, by its own links.
    """

    def __init__(self, gate: TracePageRecordingGate, *, read: bool) -> None:
        self._gate = gate
        self._read = read

    def withholds_trace(self, trace_key: TraceRowKey | None) -> bool:
        """Whether the row of this trace is served in strict mode."""
        if trace_key is None:
            return self._read
        return self._gate.withholds_trace(trace_key)

    def attributes(self, span_attributes: Any, trace_key: TraceRowKey | None) -> Any:
        """A row's attributes as served, read before any preview cuts them.

        In strict mode where its trace is withheld: a copy of a recording
        under any key is left out with the recording, and no URL is left
        (``strict_mode_payload``). Otherwise as the gate serves them.
        """
        if not self.withholds_trace(trace_key):
            return self._gate.attributes(span_attributes, trace_key)
        if isinstance(span_attributes, dict):
            return strict_mode_payload(dict(span_attributes))
        return strict_mode_value(span_attributes)

    def payload(
        self, payload: dict, span_attributes: Any, trace_key: TraceRowKey | None
    ) -> dict:
        """``payload``, built from the row, as served: in strict mode where its
        trace is withheld (``strict_mode_payload``), otherwise as the gate
        serves it. Changes it in place."""
        if self.withholds_trace(trace_key):
            return strict_mode_payload(payload)
        return self._gate.payload(payload, span_attributes, trace_key)


def _resource_mark_flag(value: Any) -> bool:
    """Whether a row's ``has_resource_mark`` value is set.

    The store returns a number; a missing value, ``None`` or a non-numeric
    text reads as not set.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return False


def _trace_row_gate(
    request: Any,
    span_attributes: list[Any],
    span_metadata: list[Any],
    trace_keys: list[TraceRowKey | None],
    *,
    read_deadline: ReadDeadline,
    resource_marks: list[Any] | None = None,
    verdict_free_keys: Iterable[TraceRowKey] = (),
) -> _TraceRowGate:
    """The recording gate of a page of trace rows read from the trace store.

    ``span_attributes`` and ``span_metadata`` are each row's, and
    ``trace_keys`` each row's trace (``_trace_row_key``), in page order.
    ``resource_marks`` is each row's ``has_resource_mark`` flag, read with the
    row: whether a resource path of the span is a simulation mark or link key.
    Where a row names a call or a simulation mark, or has that flag set, or
    the organization has any simulation call or is unknown
    (``spans_may_link_a_call``), every
    trace of the page is decided by every physical row of it with the
    evidence read (``read_trace_evidence``), each statement sent with
    ``_trace_evidence_execute`` under what is left of ``read_deadline``;
    elsewhere each row is gated by its own links. The organization, the
    traces read and every lookup are kept in the request's memo
    (``request_recording_memo``), so the pages of one request ask and read
    each once, all on the request thread. ``verdict_free_keys`` are the
    traces every row of which strict mode leaves as it is: they are read
    only as ``read_page_trace_evidence`` says (none given: every trace is
    read). A read that fails, runs out of time or finds no row of a trace
    of the page raises ``TraceEvidenceUnavailable``: the page has no
    verdict.
    """
    from tracer.services.simulation_recordings import (
        read_page_trace_evidence,
        request_organization,
        request_recording_memo,
        spans_may_link_a_call,
    )

    organization = request_organization(request)
    memo = request_recording_memo(request)
    read = bool(span_attributes) and (
        any(_resource_mark_flag(flag) for flag in resource_marks or ())
        or spans_may_link_a_call(
            organization, list(zip(span_attributes, span_metadata, strict=True)), memo
        )
    )
    keys = list(dict.fromkeys(key for key in trace_keys if key is not None))
    evidence = (
        read_page_trace_evidence(
            list(zip(span_attributes, span_metadata, strict=True)),
            keys,
            verdict_free_keys,
            execute=_trace_evidence_execute,
            deadline=read_deadline,
            memo=memo,
        )
        if read and keys
        else None
    )
    gate = TracePageRecordingGate(
        organization,
        span_attributes,
        trace_keys,
        span_metadata=span_metadata,
        evidence=evidence,
        memo=memo,
    )
    return _TraceRowGate(gate, read=read)


def _trace_list_row_tags(row: dict) -> Any:
    """A trace list row's tags.

    With ``FI_SAVED_TAGS_ENABLED`` off, the value as read, as before saved
    tags. With it on, a list parsed from the JSON text ClickHouse returns
    (``parse_ingested_tags``): items keep their stored shape, an ingested list
    the tag endpoints would refuse is kept as ingested, and unreadable text
    gives no tags."""

    if not saved_tags_enabled():
        return row.get("trace_tags") or []
    return parse_ingested_tags(row.get("trace_tags"))


def _format_trace_list_created_at(value: datetime) -> str:
    """Serialize a ClickHouse datetime as canonical RFC 3339 UTC."""

    normalized = (
        value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    )
    return normalized.isoformat().replace("+00:00", "Z")


def _clickhouse_error_code(exc: Exception) -> int | None:
    """Extract only the numeric CH code; never expose the server message."""

    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    match = _CLICKHOUSE_ERROR_CODE_RE.search(str(exc))
    return int(match.group(1)) if match else None


def _is_optional_user_enrichment_failure(exc: Exception) -> bool:
    """Failures that may omit a label without invalidating the trace page.

    Query compiler/programming errors deliberately do not qualify.  Code 497
    covers the historical read-only privilege failure that affected this
    optional presentation field; bounded-resource and transport failures use
    the shared narrow classifiers.
    """

    return (
        is_read_budget_error(exc)
        or is_clickhouse_query_error(exc)
        or _clickhouse_error_code(exc) in _OPTIONAL_USER_ENRICHMENT_ERROR_CODES
    )


def _collect_trace_enrichment_futures(
    future_names: dict[concurrent.futures.Future, str],
    *,
    timeout_seconds: float,
) -> tuple[dict[str, Any], tuple[str, int | None] | None]:
    """Collect required enrichments while allowing only ``users`` to degrade.

    A socket-stalled optional user lookup may remain unfinished after the wall
    wait.  It is cancelled and omitted only when every required future is done.
    Any unfinished required phase, required exception, or user programming
    error still propagates to the endpoint's existing 503/error handling.
    """

    results: dict[str, Any] = {}
    user_degradation: tuple[str, int | None] | None = None

    def consume(future: concurrent.futures.Future) -> None:
        nonlocal user_degradation
        future_name = future_names[future]
        try:
            results[future_name] = future.result()
        except Exception as exc:
            if future_name != "users" or not _is_optional_user_enrichment_failure(exc):
                raise
            results[future_name] = None
            user_degradation = (type(exc).__name__, _clickhouse_error_code(exc))

    try:
        for future in concurrent.futures.as_completed(
            future_names, timeout=timeout_seconds
        ):
            consume(future)
    except concurrent.futures.TimeoutError:
        # Consume every completed future first so a required exception can never
        # be hidden merely because the optional users future also stalled.
        for future in future_names:
            if future.done() and future_names[future] not in results:
                consume(future)
        pending = [future for future in future_names if not future.done()]
        if any(future_names[future] != "users" for future in pending):
            raise
        for future in pending:
            future.cancel()
        if pending:
            results["users"] = None
            user_degradation = ("TimeoutError", None)

    return results, user_degradation


def _decode_trace_list_cursor_order(
    order: tuple[Any, ...], *, org_scope: bool
) -> str | tuple[str, str]:
    """Validate the opaque trace order and return its reader tiebreak token."""

    valid_single_project_order = (
        not org_scope
        and len(order) == 2
        and isinstance(order[0], datetime)
        and isinstance(order[1], str)
    )
    valid_org_order = (
        org_scope
        and len(order) == 3
        and isinstance(order[0], datetime)
        and isinstance(order[1], str)
        and isinstance(order[2], str)
    )
    if not (valid_single_project_order or valid_org_order):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    return (order[1], order[2]) if org_scope else order[1]


def _trace_list_cursor_order_for_row(
    row: dict[str, Any], *, org_scope: bool
) -> tuple[Any, ...]:
    """Freeze the exact public result order without exposing cursor internals."""

    base_order = (row.get("start_time"), str(row.get("trace_id", "")))
    if org_scope:
        return (*base_order, str(row.get("project_id", "")))
    return base_order


def _trace_list_cursor_order_for_partial_page(
    *,
    rows: list[dict[str, Any]],
    bounded_page: Any,
    cursor_state: Any,
    org_scope: bool,
) -> tuple[Any, ...]:
    """Return a public boundary for a progressed empty transport page."""

    # Guarded for a missing page exactly as the span list's is: this function
    # asked for rows before it asked the page anything until the floor was
    # added, and a caller without a bounded page must not start crashing on it.
    if bounded_page is not None and bounded_page.has_more and rows:
        return _trace_list_cursor_order_for_row(rows[-1], org_scope=org_scope)
    floor = (
        bounded_page.continuation_published_order_floor
        if bounded_page is not None
        else None
    )
    if floor is not None:
        return bounded_filter_floor_order(
            floor, lowest_components=2 if org_scope else 1
        )
    if rows:
        return _trace_list_cursor_order_for_row(rows[-1], org_scope=org_scope)
    if cursor_state is not None:
        return tuple(cursor_state.order)
    if bounded_page is None:
        raise ValueError("trace cursor page has no row and no checkpoint")
    # A checkpoint the reader could not name in result order: the pre-floor
    # expression of the scan position, reached only on a first page with no
    # rows and a keyset whose token is not the one this list publishes.
    checkpoint_time = (
        bounded_page.continuation_before_start_time
        or bounded_page.continuation_slice_end
    )
    if checkpoint_time is None:
        raise ValueError("partial trace page has no continuation checkpoint")
    token = bounded_page.continuation_before_id
    if org_scope:
        if isinstance(token, tuple) and len(token) == 2:
            return checkpoint_time, str(token[0]), str(token[1])
        return checkpoint_time, "\U0010ffff", "\U0010ffff"
    return checkpoint_time, str(token) if token is not None else "\U0010ffff"


class TraceNavigationReadUnavailable(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class TagItemsField(serializers.ListField):
    """Tag items, each a name string or a {name, color} object.

    drf-yasg drops a child's swagger_schema_fields, so the array schema is set
    here; the generated contract then accepts both item shapes, as the API does.

    With ``FI_SAVED_TAGS_ENABLED`` off the field extracts ``name`` from
    ``{name, ...}`` dicts and validates the result as a list of non-blank
    strings, matching the legacy Postgres-only storage shape.
    """

    child = StringOrObjectField()

    def to_internal_value(self, data: Any) -> list[Any]:
        if not saved_tags_enabled():
            if isinstance(data, list):
                data = [
                    item["name"]
                    if isinstance(item, dict) and isinstance(item.get("name"), str)
                    else item
                    for item in data
                ]
            legacy = serializers.ListField(
                child=serializers.CharField(), allow_empty=True
            )
            validated: list[Any] = legacy.run_validation(data)
            return validated
        return super().to_internal_value(data)

    class Meta:
        swagger_schema_fields = {
            "type": "array",
            "maxItems": MAX_TAGS,
            "items": {
                "type": "object",
                "x-string-or-object": True,
                "description": "A tag name, or a {name, color} object.",
            },
        }


def _trace_bookmark_filter_scope(bookmarked, project_ids, *, reused_id_probe=None):
    """Synthetic ``trace_id`` IN/NOT IN filter for the three-state flag.

    Mirrors ``TraceSessionView._build_bookmark_filter``: ``None`` -> no filter;
    ``True`` -> only the project's bookmarked ids (``[NIL_UUID]`` when there
    are none, so the predicate matches nothing); ``False`` -> NOT IN those
    ids. The id set is scoped to the request's projects and bounded.

    Returns ``(filter, truncated)``; ``truncated`` is True when more than
    ``TRACE_BOOKMARK_FILTER_MAX_IDS`` bookmarks were in scope and the id set
    was cut, so the caller can tell the client the result is partial.
    """
    if bookmarked is None:
        return None, False
    from tracer.models.trace import TraceOverlay

    proj_list = [str(p) for p in (project_ids or []) if p]
    pairs = list(
        TraceOverlay.objects.filter(
            project_id__in=proj_list, bookmarked=True, deleted=False
        )
        .order_by("-updated_at")
        .values_list("project_id", "trace_id")[: TRACE_BOOKMARK_FILTER_MAX_IDS + 1]
    )
    truncated = len(pairs) > TRACE_BOOKMARK_FILTER_MAX_IDS
    if truncated:
        logger.warning(
            "trace_bookmark_filter_truncated", limit=TRACE_BOOKMARK_FILTER_MAX_IDS
        )
        pairs = pairs[:TRACE_BOOKMARK_FILTER_MAX_IDS]
    projects_by_id: dict[str, set[str]] = {}
    for bookmark_project_id, trace_id in pairs:
        projects_by_id.setdefault(str(trace_id), set()).add(str(bookmark_project_id))
    if bookmarked:
        ids = list(projects_by_id)
    else:
        scope = set(proj_list)
        candidates = {
            trace_id: bookmark_projects
            for trace_id, bookmark_projects in projects_by_id.items()
            if not scope <= bookmark_projects
        }
        reused = set()
        if candidates and reused_id_probe is not None:
            try:
                reused = set(reused_id_probe(candidates))
            except Exception:
                logger.warning("trace_bookmark_reused_id_probe_failed", exc_info=True)
                reused = set()
        ids = [trace_id for trace_id in projects_by_id if trace_id not in reused]
        if pairs and not ids:
            return None, truncated
    if not bookmarked and not ids:
        return None, truncated
    return {
        "column_id": "trace_id",
        "filter_config": {
            "col_type": "NORMAL",
            "filter_type": "text",
            "filter_op": "in" if bookmarked else "not_in",
            "filter_value": (ids or [NIL_UUID]) if bookmarked else ids,
        },
    }, truncated


def _trace_bookmark_filter(bookmarked, project_ids):
    return _trace_bookmark_filter_scope(bookmarked, project_ids)[0]


def _bookmark_reused_id_probe(analytics, project_ids, filters, *, timeout_ms):
    """Probe for bookmarked trace ids that also exist in another scoped project."""
    scope = tuple(str(p) for p in project_ids if p)

    def probe(candidates):
        start_date, end_date = BaseQueryBuilder.parse_time_range(filters)
        params: dict[str, object] = {
            "bookmark_probe_project_ids": scope,
            "bookmark_probe_trace_ids": tuple(candidates),
        }
        where = [
            "project_id IN %(bookmark_probe_project_ids)s",
            "trace_id IN %(bookmark_probe_trace_ids)s",
        ]
        if start_date is not None and end_date is not None:
            params["bookmark_probe_start"] = start_date
            params["bookmark_probe_end"] = end_date
            where.append(
                "start_time >= %(bookmark_probe_start)s "
                "AND start_time < %(bookmark_probe_end)s"
            )
        query = (
            "SELECT DISTINCT toString(project_id) AS project_id, "
            "toString(trace_id) AS trace_id FROM spans WHERE " + " AND ".join(where)
        )
        result = analytics.execute_ch_query(query, params, timeout_ms=timeout_ms)
        return {
            str(row.get("trace_id"))
            for row in (result.data or [])
            if str(row.get("project_id"))
            not in candidates.get(str(row.get("trace_id")), ())
        }

    return probe


def _bookmarked_trace_keys(pairs):
    """Return the bookmarked ``(project_id, trace_id)`` subset of ``pairs``."""
    from tracer.models.trace import TraceOverlay

    pairs = {(str(p), str(t)) for p, t in pairs if _is_uuid(p) and _is_uuid(t)}
    if not pairs:
        return set()
    rows = TraceOverlay.objects.filter(
        project_id__in={p for p, _ in pairs},
        trace_id__in={t for _, t in pairs},
        bookmarked=True,
        deleted=False,
    ).values_list("project_id", "trace_id")
    return {(str(p), str(t)) for p, t in rows} & pairs


class TraceTagsUpdateSerializer(serializers.Serializer):
    # Each tag is a string or a {name, color} object, checked by
    # normalize_tag_items, the rule the span tags endpoint applies too.
    tags = TagItemsField(allow_empty=True)

    def validate_tags(self, value: list[Any]) -> list[str | dict[str, str]]:
        if not saved_tags_enabled():
            return value
        try:
            return normalize_tag_items(value)
        except InvalidTagsError as exc:
            raise serializers.ValidationError(str(exc)) from exc


def _sanitize_nonfinite_floats(value):
    """Recursively replace NaN/+-Infinity floats with ``None``.

    ClickHouse aggregates (``avgIf``, ``sumIf`` over NULLs) and arbitrary
    user-supplied metadata/span attributes can carry ``NaN``/``Infinity``
    floats through to the response. DRF's default ``json.dumps`` rejects
    them with ``Out of range float values are not JSON compliant`` and
    returns a 500, so scrub the payload once before serialization.
    """
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return None
    if isinstance(value, dict):
        return {k: _sanitize_nonfinite_floats(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_nonfinite_floats(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_nonfinite_floats(v) for v in value)
    return value


def _trace_attribute_value_token(value: Any) -> tuple[str, str]:
    """Return a stable exact token for heterogeneous custom-attribute values."""

    if isinstance(value, (dict, list)):
        return (
            "structured",
            json.dumps(
                value,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ),
        )
    if isinstance(value, bool):
        return ("bool", str(value).lower())
    return (type(value).__name__, str(value))


def _append_trace_attribute_value(values: list[Any], value: Any) -> None:
    """Append one value exactly once, including scalar/JSON type changes."""

    normalized = str(value).lower() if isinstance(value, bool) else value
    token = _trace_attribute_value_token(normalized)
    if all(_trace_attribute_value_token(existing) != token for existing in values):
        values.append(normalized)


def _iter_merged_trace_attribute_rows(
    replay_row: dict[str, Any],
) -> Iterable[dict[str, Any]]:
    """Yield legacy packed physical span attribute maps.

    New CH25 trace-list reads project only explicitly requested keys and do not
    use this packed shape: packing all physical rows into one ``groupArray``
    bypasses row limits while retaining unbounded server/client memory.  This
    helper remains for the historical expanded shape and focused compatibility
    mocks.  The tuple keeps typed maps aligned with ``attributes_extra``;
    merging them independently would incorrectly retain a typed value that the
    same span's extra JSON overrides.
    """

    packed_rows = replay_row.get("attribute_rows")
    if packed_rows is None:
        yield merge_span_attributes(
            replay_row.get("attrs_string"),
            replay_row.get("attrs_number"),
            replay_row.get("attrs_bool"),
            replay_row.get("attributes_extra", "{}"),
        )
        return

    for physical_row in packed_rows or ():
        if not isinstance(physical_row, (list, tuple)) or len(physical_row) != 4:
            raise ValueError("invalid packed trace attribute replay row")
        attributes_extra, attrs_string, attrs_number, attrs_bool = physical_row
        yield merge_span_attributes(
            attrs_string,
            attrs_number,
            attrs_bool,
            attributes_extra,
        )


def _decode_projected_trace_attribute_value(raw_value: Any) -> Any:
    """Decode one exact JSON scalar/object projected by the CH25 attr reader.

    The query emits JSON for every storage family so strings remain distinct
    from numbers/booleans and structured ``attributes_extra`` values retain
    their shape.  Invalid payloads are never treated as missing data: callers
    fail the read closed instead of publishing a silently incomplete column.
    """

    if not isinstance(raw_value, str):
        return raw_value
    if not raw_value:
        raise ValueError("empty projected trace attribute value")
    try:
        return json.loads(raw_value)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError("invalid projected trace attribute JSON") from exc


_SIMULATOR_CALL_EXECUTION_KEYS = (
    "fi.simulator.call_execution_id",
    "fi.simulator.callExecutionId",
    "call_execution_id",
    "callExecutionId",
)


def _first_string_value(*sources, keys):
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            value = source.get(key)
            if value not in (None, ""):
                return str(value)

        fi = source.get("fi")
        if isinstance(fi, dict):
            simulator = fi.get("simulator")
            if isinstance(simulator, dict):
                value = simulator.get("call_execution_id") or simulator.get(
                    "callExecutionId"
                )
                if value not in (None, ""):
                    return str(value)
    return None


def _is_uuid(value):
    try:
        UUID(str(value))
    except (TypeError, ValueError):
        return False
    return True


def _safe_float(value, default=0.0):
    try:
        parsed = float(value or 0)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return parsed


def _voice_content_unavailable_marker(row: Mapping[str, Any]) -> dict[str, list[str]]:
    """``{"content_unavailable": [...]}`` for a hydrated voice-detail row
    whose input or output is only the stored preview, else ``{}`` (inline
    rows and fully hydrated rows are unchanged)."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        CONTENT_UNAVAILABLE_KEY,
        content_unavailable_sides,
    )

    sides = content_unavailable_sides(row)
    return {CONTENT_UNAVAILABLE_KEY: sides} if sides else {}


# The span metadata as a dict, for the simulation call link it may hold, as
# the shared link resolver reads it.
_span_metadata_object = span_metadata_object


def _pivot_voice_detail_eval_rows(
    eval_rows: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    *,
    output_types: Mapping[str, str | None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Aggregate exact per-span eval rows into the voice-detail contract.

    ``read_trace_detail`` has already replayed the latest physical version of
    each eval row and removed tombstones.  This is intentionally a pure,
    bounded Python reduction over that candidate set; it must not issue a
    second trace-wide ClickHouse query after the reader's shared deadline.
    """

    grouped: dict[str, list[dict[str, Any]]] = {}
    for eval_row in eval_rows:
        config_id = str(eval_row.get("eval_config_id") or "")
        if config_id:
            grouped.setdefault(config_id, []).append(eval_row)

    pivoted: dict[str, dict[str, Any]] = {}
    for config_id, rows in grouped.items():
        completed: list[dict[str, Any]] = []
        errored = False
        status_counts = {"skipped": 0, "running": 0, "pending": 0}
        skipped_reason = None

        for eval_row in rows:
            row_status = str(eval_row.get("status") or "").lower()
            row_error = bool(eval_row.get("error")) or row_status == "errored"
            row_error = row_error or eval_row.get("output_str") == "ERROR"
            if row_error:
                errored = True
                continue
            if row_status in status_counts:
                status_counts[row_status] += 1
                if row_status == "skipped" and not skipped_reason:
                    skipped_reason = eval_row.get("skipped_reason")
                continue
            completed.append(eval_row)

        # Each span counts once, by its newest completed result, as on the
        # call list and the trace-detail rollup.
        by_span: dict[str, list[dict[str, Any]]] = {}
        for eval_row in completed:
            span_id = str(
                eval_row.get("span_id") or eval_row.get("observation_span_id") or ""
            )
            by_span.setdefault(span_id, []).append(eval_row)
        completed = [
            select_latest_completed(span_rows) for span_rows in by_span.values()
        ]

        # Completed rows have precedence over a partial error, matching the
        # list endpoint's completed > errored > lifecycle state contract.
        if completed:
            output_type = (output_types or {}).get(config_id) or ""
            kind = output_type.replace("/", "_").replace(" ", "_").upper()
            # Scalar output_str is also populated by numeric and Pass/Fail
            # evaluators. Only choice templates may use it as a choice label.
            choice_lists: list[list[Any]] = []
            for eval_row in completed:
                raw_choices = eval_row.get("output_str_list")
                if isinstance(raw_choices, str):
                    try:
                        raw_choices = json.loads(raw_choices)
                    except (json.JSONDecodeError, TypeError):
                        raw_choices = None
                if not raw_choices and kind in {"CHOICE", "CHOICES", "DETERMINISTIC"}:
                    scalar_choice = eval_row.get("output_str")
                    if (
                        isinstance(scalar_choice, str)
                        and scalar_choice.strip()
                        and scalar_choice != "ERROR"
                    ):
                        parsed_choice: Any = scalar_choice
                        if scalar_choice.lstrip().startswith(("{", "[")):
                            try:
                                parsed_choice = json.loads(scalar_choice)
                            except json.JSONDecodeError:
                                try:
                                    parsed_choice = ast.literal_eval(scalar_choice)
                                except (ValueError, SyntaxError):
                                    parsed_choice = scalar_choice
                        if isinstance(parsed_choice, dict):
                            parsed_choice = (
                                parsed_choice.get("choice")
                                or parsed_choice.get("label")
                                or parsed_choice.get("value")
                                or parsed_choice.get("choices")
                            )
                        raw_choices = (
                            parsed_choice
                            if isinstance(parsed_choice, list)
                            else [parsed_choice]
                        )
                if isinstance(raw_choices, (list, tuple)):
                    choice_lists.append(list(raw_choices))

            per_choice = per_choice_from_str_lists(choice_lists, output_type)
            if per_choice:
                pivoted[config_id] = {"per_choice": per_choice}
                continue

            float_values = [
                value
                for value in (row.get("output_float") for row in completed)
                if isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
            ]
            bool_values = []
            for row in completed:
                output_bool = row.get("output_bool")
                if output_bool is not None:
                    bool_values.append(bool(output_bool))
                    continue
                output_float = row.get("output_float")
                if (
                    isinstance(output_float, (int, float))
                    and not isinstance(output_float, bool)
                    and math.isfinite(output_float)
                ):
                    bool_values.append(output_float >= 0.5)
            pivoted[config_id] = {
                "avg_score": (
                    round(100.0 * sum(float_values) / len(float_values), 2)
                    if float_values
                    else None
                ),
                "pass_rate": (
                    round(100.0 * sum(bool_values) / len(bool_values), 2)
                    if bool_values
                    else None
                ),
                "count": len(completed),
            }
            continue

        if errored:
            pivoted[config_id] = {"error": True}
        elif status_counts["skipped"]:
            marker: dict[str, Any] = {"status": "skipped"}
            if skipped_reason:
                marker["skipped_reason"] = skipped_reason
            pivoted[config_id] = marker
        elif status_counts["running"]:
            pivoted[config_id] = {"status": "running"}
        elif status_counts["pending"]:
            pivoted[config_id] = {"status": "pending"}

    return pivoted


def _build_agent_graph_pg(project_id, filters, builder):
    """Build a small PostgreSQL-backed agent graph when ClickHouse is unavailable."""
    spans_qs = (
        ObservationSpan.no_workspace_objects.filter(
            project_id=project_id,
            deleted=False,
            trace__deleted=False,
            project__deleted=False,
            start_time__gte=builder.start_date,
            start_time__lt=builder.end_date,
        )
        .exclude(start_time__isnull=True)
        .order_by("-created_at")
    )

    span_rows = list(
        spans_qs.values(
            "id",
            "trace_id",
            "parent_span_id",
            "name",
            "observation_type",
            "latency_ms",
            "total_tokens",
            "cost",
            "status",
            "created_at",
            "start_time",
        )[:5000]
    )

    span_objects = []
    for row in span_rows:
        obj = {
            **row,
            "id": str(row["id"]),
            "trace_id": str(row["trace_id"]),
            "parent_span_id": str(row["parent_span_id"] or ""),
            "system_metrics": {
                "latency": row.get("latency_ms"),
                "latency_ms": row.get("latency_ms"),
                "total_tokens": row.get("total_tokens"),
                "tokens": row.get("total_tokens"),
                "cost": row.get("cost"),
                "status": row.get("status"),
                "name": row.get("name"),
                "span_name": row.get("name"),
            },
        }
        span_objects.append(obj)

    if filters:
        try:
            span_objects = FilterEngine(span_objects).apply_filters(filters)
        except Exception as exc:
            logger.warning(
                "Agent graph PG fallback could not apply filters",
                error=str(exc),
            )

    node_map = {}
    edge_map: dict[tuple[Any, Any, Any, Any], dict[str, Any]] = {}
    all_span_by_id = {str(row["id"]): row for row in span_rows}

    def node_id(name, node_type):
        return AgentGraphQueryBuilderV2._make_node_id(
            str(name or ""),
            str(node_type or "unknown"),
        )

    def ensure_node(name, node_type):
        nid = node_id(name, node_type)
        if nid not in node_map:
            node_map[nid] = {
                "id": nid,
                "name": str(name or ""),
                "type": str(node_type or "unknown"),
                "span_count": 0,
                "_latency_sum": 0.0,
                "_latency_count": 0,
                "total_tokens": 0,
                "total_cost": 0.0,
                "error_count": 0,
                "_trace_ids": set(),
            }
        return node_map[nid]

    for row in span_objects:
        node = ensure_node(row.get("name"), row.get("observation_type"))
        node["span_count"] += 1
        latency = row.get("latency_ms")
        if latency is not None:
            node["_latency_sum"] += _safe_float(latency)
            node["_latency_count"] += 1
        node["total_tokens"] += int(row.get("total_tokens") or 0)
        node["total_cost"] += _safe_float(row.get("cost"))
        node["error_count"] += 1 if row.get("status") == "ERROR" else 0
        node["_trace_ids"].add(str(row.get("trace_id")))

    for child in span_objects:
        parent_id = child.get("parent_span_id")
        if not parent_id:
            continue
        parent = all_span_by_id.get(str(parent_id))
        if not parent:
            continue

        source_name = parent.get("name")
        source_type = parent.get("observation_type")
        target_name = child.get("name")
        target_type = child.get("observation_type")
        ensure_node(source_name, source_type)
        ensure_node(target_name, target_type)
        key = (source_name, source_type, target_name, target_type)
        edge = edge_map.setdefault(
            key,
            {
                "source": node_id(source_name, source_type),
                "target": node_id(target_name, target_type),
                "transition_count": 0,
                "_latency_sum": 0.0,
                "_latency_count": 0,
                "total_tokens": 0,
                "total_cost": 0.0,
                "error_count": 0,
                "_trace_ids": set(),
            },
        )
        edge["transition_count"] += 1
        latency = child.get("latency_ms")
        if latency is not None:
            edge["_latency_sum"] += _safe_float(latency)
            edge["_latency_count"] += 1
        edge["total_tokens"] += int(child.get("total_tokens") or 0)
        edge["total_cost"] += _safe_float(child.get("cost"))
        edge["error_count"] += 1 if child.get("status") == "ERROR" else 0
        edge["_trace_ids"].add(str(child.get("trace_id")))

    nodes = []
    for node in node_map.values():
        latency_count = node.pop("_latency_count")
        latency_sum = node.pop("_latency_sum")
        trace_ids = node.pop("_trace_ids")
        node["avg_latency_ms"] = (
            round(latency_sum / latency_count, 2) if latency_count else 0
        )
        node["total_cost"] = round(node["total_cost"], 6)
        node["trace_count"] = len(trace_ids)
        nodes.append(node)

    edges = []
    for edge in edge_map.values():
        latency_count = edge.pop("_latency_count")
        latency_sum = edge.pop("_latency_sum")
        trace_ids = edge.pop("_trace_ids")
        edge["avg_latency_ms"] = (
            round(latency_sum / latency_count, 2) if latency_count else 0
        )
        edge["total_cost"] = round(edge["total_cost"], 6)
        edge["trace_count"] = len(trace_ids)
        edge["is_self_loop"] = edge["source"] == edge["target"]
        edges.append(edge)

    nodes.sort(key=lambda item: item["span_count"], reverse=True)
    edges.sort(key=lambda item: item["transition_count"], reverse=True)
    return {
        "nodes": nodes[: builder.max_nodes],
        "edges": edges[: builder.max_edges],
    }


def _backfill_span_call_times(processed_log: Any, row: Mapping[str, Any]) -> None:
    """Collector-routed calls carry no raw_log (OTLP); the root span's
    start/end times are the call start and duration."""
    if not processed_log.get("started_at"):
        _st = row.get("start_time")
        if _st:
            processed_log["started_at"] = (
                _st.isoformat() if hasattr(_st, "isoformat") else str(_st)
            )
    if processed_log.get("duration_seconds") is None:
        _st, _et = row.get("start_time"), row.get("end_time")
        if isinstance(_st, datetime) and isinstance(_et, datetime):
            # Exact whole seconds, matching the SQL intDiv on microseconds.
            processed_log["duration_seconds"] = max(
                0, (_et - _st) // timedelta(seconds=1)
            )


def _get_request_organization(request):
    organization = getattr(request, "organization", None)
    if organization is None:
        raise ValueError("A request organization is required.")
    return organization


def _collector_trace_project(request, trace_id: Any) -> Project | None:
    """The caller's project that holds ``trace_id`` in ClickHouse, for a trace
    with no Postgres row; ``None`` when no project the caller can write holds it
    or the id is not a UUID."""
    try:
        parsed = UUID(str(trace_id))
    except ValueError:
        return None
    projects = _project_queryset_for_request(request).using("default")
    project_id = trace_project_in_scope(
        str(parsed), projects.values_list("id", flat=True)
    )
    return projects.filter(id=project_id).first() if project_id else None


def _eval_catalog_projects(request):
    organization = getattr(request, "organization", None)
    workspace = getattr(request, "workspace", None)
    if organization is None:
        return Project.no_workspace_objects.none()
    if workspace is not None:
        if workspace.organization_id != organization.pk or not workspace.is_active:
            return Project.no_workspace_objects.none()
    elif not (
        OrganizationMembership.no_workspace_objects.using("default")
        .filter(
            Q(level__in=(Level.ADMIN, Level.OWNER))
            | Q(
                level__isnull=True,
                role__in=(OrganizationRoles.ADMIN, OrganizationRoles.OWNER),
            ),
            user=request.user,
            organization=organization,
            is_active=True,
            deleted=False,
        )
        .exists()
    ):
        return Project.no_workspace_objects.none()
    return _project_queryset_for_request(request)


_VOICE_ONLY_RECENT_WINDOW_DAYS = 30


def _has_voice_conversation_roots(
    project_id: str, *, read_deadline: ReadDeadline
) -> bool:
    """Detect the legacy voice-export modality with one bounded exact read."""

    result = V2AnalyticsQueryService().execute_ch_query(
        "SELECT 1 AS present FROM spans FINAL "
        "WHERE is_deleted = 0 AND project_id = %(project_id)s "
        "AND observation_type = 'conversation' AND parent_span_id = '' LIMIT 1",
        {"project_id": project_id},
        timeout_ms=read_deadline.remaining_ms(1_500),
        settings={
            "max_threads": 1,
            "max_memory_usage": 512 * 1024 * 1024,
            "max_bytes_to_read": 512 * 1024 * 1024,
            "max_result_rows": 1,
            "result_overflow_mode": "throw",
        },
    )
    return bool(result.data)


def _has_recent_voice_only_roots(
    project_id: str, *, read_deadline: ReadDeadline
) -> bool:
    """Detect whether an Observe project only has recent voice conversation roots.

    Bounded to the last 30 days (matching the Observe project list window). A
    mixed project with any recent non-conversation root span stays in standard
    Observe mode so Trace/Span lists, bulk export, bookmarks, and score
    analytics remain available.
    """
    service = V2AnalyticsQueryService()
    read_settings = {
        "max_threads": 1,
        "max_memory_usage": 512 * 1024 * 1024,
        "max_bytes_to_read": 512 * 1024 * 1024,
        "max_result_rows": 1,
        "read_overflow_mode": "throw",
        "result_overflow_mode": "throw",
        "timeout_overflow_mode": "throw",
    }
    non_voice = service.execute_ch_query(
        "SELECT 1 AS present FROM spans FINAL "
        "WHERE is_deleted = 0 AND project_id = %(project_id)s "
        f"AND start_time >= now() - INTERVAL {_VOICE_ONLY_RECENT_WINDOW_DAYS} DAY "
        "AND parent_span_id = '' AND observation_type != 'conversation' LIMIT 1",
        {"project_id": project_id},
        timeout_ms=read_deadline.remaining_ms(1_500),
        settings=read_settings,
    )
    if non_voice.data:
        return False
    voice = service.execute_ch_query(
        "SELECT 1 AS present FROM spans FINAL "
        "WHERE is_deleted = 0 AND project_id = %(project_id)s "
        f"AND start_time >= now() - INTERVAL {_VOICE_ONLY_RECENT_WINDOW_DAYS} DAY "
        "AND parent_span_id = '' AND observation_type = 'conversation' LIMIT 1",
        {"project_id": project_id},
        timeout_ms=read_deadline.remaining_ms(1_500),
        settings=read_settings,
    )
    return bool(voice.data)


def _has_configured_voice_agent(project: Project) -> bool:
    """Resolve the cheap project-level voice signal without classifying text agents."""

    if getattr(project, "source", None) != ProjectSourceChoices.SIMULATOR.value:
        return False

    # Import lazily: simulate models already depend on tracer's provider model.
    from simulate.models.agent_definition import AgentDefinition, AgentTypeChoices

    return AgentDefinition.objects.filter(
        deleted=False,
        agent_type=AgentTypeChoices.VOICE,
        observability_provider__deleted=False,
        observability_provider__project_id=project.id,
    ).exists()


def _voice_call_export_projection(
    rows: Iterable[Mapping[str, Any]] | None,
    *,
    attribute_keys: Iterable[str] = (),
    eval_names: Iterable[str] = (),
) -> tuple[list[dict[str, Any]], list[str]]:
    """Project a finite voice list page onto the historical CSV schema."""
    from simulate.utils.recording_visibility import names_attachment

    source_rows = list(rows or ())
    configured_eval_columns = {str(eval_name) for eval_name in eval_names if eval_name}
    page_eval_columns = {
        str(eval_data.get("name") or f"Eval_{config_id}")
        for row in source_rows
        for config_id, eval_data in (row.get("eval_outputs") or {}).items()
        if isinstance(eval_data, Mapping)
    }
    eval_columns = sorted(configured_eval_columns | page_eval_columns)
    eval_reason_columns = [f"{eval_name}_reason" for eval_name in eval_columns]
    reserved_columns = {
        *VOICE_CALL_EXPORT_FIELDNAMES,
        *eval_columns,
        *eval_reason_columns,
    }
    custom_columns = [
        key
        for key in dict.fromkeys(str(key) for key in attribute_keys if key)
        if key not in reserved_columns and not names_attachment(key)
    ]
    fieldnames = [*VOICE_CALL_EXPORT_FIELDNAMES]
    for eval_name in eval_columns:
        fieldnames.extend((eval_name, f"{eval_name}_reason"))
    fieldnames.extend(custom_columns)

    export_rows: list[dict[str, Any]] = []
    for result in source_rows:
        transcript = result.get("transcript")
        if isinstance(transcript, (list, tuple)):
            transcript_text = "\n".join(
                f"{entry.get('role', 'unknown')}: {entry.get('content', '')}"
                if isinstance(entry, Mapping)
                else str(entry)
                for entry in transcript
            )
        else:
            transcript_text = str(transcript) if transcript not in (None, "") else ""

        recording = result.get("recording")
        recording = recording if isinstance(recording, Mapping) else {}
        mono = recording.get("mono")
        mono = mono if isinstance(mono, Mapping) else {}
        recording_url = (
            result.get("recording_url")
            or mono.get("combined_url")
            or mono.get("combinedUrl")
            or ""
        )
        stereo_url = (
            result.get("stereo_recording_url")
            or recording.get("stereo_url")
            or recording.get("stereoUrl")
            or ""
        )

        row_data: dict[str, Any] = {
            "ID": result.get("id", ""),
            "Call ID": result.get("call_id", ""),
            "Phone Number": result.get("phone_number", ""),
            "Call Type": result.get("call_type", ""),
            "Status": result.get("status", ""),
            "Started At": result.get("started_at", ""),
            "Ended At": result.get("ended_at", ""),
            "Duration (s)": result.get("duration_seconds", ""),
            "Recording URL": recording_url,
            "Stereo Recording URL": stereo_url,
            "Call Summary": result.get("call_summary", ""),
            "Overall Score": result.get("overall_score", ""),
            "Response Time (ms)": result.get("response_time_ms", ""),
            "Cost (cents)": result.get("cost_cents", ""),
            "Ended Reason": result.get("ended_reason", ""),
            "Transcript": transcript_text,
        }
        row_data.update(dict.fromkeys([*eval_columns, *eval_reason_columns], ""))
        for config_id, eval_data in (result.get("eval_outputs") or {}).items():
            if not isinstance(eval_data, Mapping):
                continue
            eval_name = str(eval_data.get("name") or f"Eval_{config_id}")
            output = eval_data.get("output", "")
            reason = eval_data.get("reason", "")
            counts = eval_data.get("counts")
            if isinstance(counts, Mapping):
                # Count tiles export as the call list shows them.
                row_data[eval_name] = json.dumps(counts)
            else:
                row_data[eval_name] = "" if output is None else str(output)
            row_data[f"{eval_name}_reason"] = "" if reason is None else str(reason)
        for attribute_key in custom_columns:
            row_data[attribute_key] = result.get(attribute_key, "")
        export_rows.append(row_data)

    return export_rows, fieldnames


def _has_verified_organization_wide_access(request) -> bool:
    """Whether a request without a workspace may still read every workspace."""
    organization = _get_request_organization(request)
    check = getattr(getattr(request, "user", None), "has_global_workspace_access", None)
    return callable(check) and check(organization) is True


def _project_version_queryset_for_request(request):
    project_version_manager = getattr(
        ProjectVersion, "no_workspace_objects", ProjectVersion.objects
    )
    workspace = getattr(request, "workspace", None)
    if not workspace and not _has_verified_organization_wide_access(request):
        # Without a workspace the scope below is organization-wide. Grant
        # that only to a caller whose role reaches every workspace.
        return project_version_manager.none()
    return project_version_manager.filter(
        _project_workspace_scope_q(request),
        deleted=False,
        project__deleted=False,
    )


def _trace_session_queryset_for_request(request):
    trace_session_manager = getattr(
        TraceSession, "no_workspace_objects", TraceSession.objects
    )
    return trace_session_manager.filter(
        _project_workspace_scope_q(request),
        deleted=False,
        project__deleted=False,
    )


@primary_required
def _soft_delete_trace_tree(traces, *, session_aliases=None):
    """Soft-delete Postgres traces and their dependent spans, evals, and scores.

    Callers must enter ``cooperative_pg_response_writer()`` before acquiring any
    row locks so score retirement can advance PG response revisions without
    lock-order inversion.

    ``session_aliases`` is ``read_session_aliases`` of the traces' sessions, a
    ClickHouse read, for a caller that has entered that writer or holds the
    project already; without it they are read here, before the project is
    locked.
    """
    from tracer.services.analysis_retention import (
        merged_ids,
        read_session_aliases,
        retire_analysis_sources,
        retire_session_copies,
    )
    from tracer.services.trace_delete import (
        retire_merged_copies_later,
        retire_trace_scores,
    )

    traces = [trace for trace in traces if trace]
    trace_ids = [trace.id for trace in traces]
    if not trace_ids:
        return []
    if session_aliases is None:
        session_aliases = read_session_aliases(
            {trace.session_id for trace in traces if trace.session_id}
        )

    with transaction.atomic(using="default"):
        project_ids = sorted({trace.project_id for trace in traces})
        # Match analysis materialization's project-first fence. NO KEY UPDATE
        # still permits concurrent FK checks; lock all projects in one order.
        org_of = dict(
            Project._base_manager.using("default")
            .select_for_update(no_key=True)
            .filter(pk__in=project_ids)
            .order_by("pk")
            .values_list("pk", "organization_id")
        )
        for project_id in project_ids:
            selected = [trace for trace in traces if trace.project_id == project_id]
            # Retirement tombstones Instant tasks under their write lock BEFORE
            # the eval sweep: an applying reconcile finishes and is swept, or a
            # buffered reconcile can no longer lock a live task. The project
            # generation alone does not fence that final task-locked write.
            retire_analysis_sources(
                project_id=project_id, trace_ids=[trace.id for trace in selected]
            )
            # The sessions they were in may live on: only what was read of a
            # session as a whole goes, never what was read of its other traces.
            session_ids, unchecked = merged_ids(
                {trace.session_id for trace in selected if trace.session_id},
                session_aliases,
            )
            retire_session_copies(project_id=project_id, session_ids=session_ids)
            retire_merged_copies_later(project_id, unchecked)

        now = timezone.now()
        # CH25: queue ClickHouse tombstones for the traces' mirrored spans on commit.
        from tracer.models.eval_task import EvalTask
        from tracer.services.clickhouse.v2 import span_writer

        for project_id in project_ids:
            project_trace_ids = [
                trace.id for trace in traces if trace.project_id == project_id
            ]
            project_org_id = org_of.get(project_id)
            project_span_ids = list(
                ObservationSpan.no_workspace_objects.filter(
                    trace_id__in=project_trace_ids, project_id=project_id
                ).values_list("id", flat=True)
            )
            ObservationSpan.no_workspace_objects.filter(
                trace_id__in=project_trace_ids, project_id=project_id
            ).update(deleted=True, deleted_at=now)
            span_writer.retire_trace_spans_on_commit(project_id, project_trace_ids)
            if project_org_id is not None:
                retire_trace_scores(
                    project_id,
                    project_org_id,
                    project_trace_ids,
                    span_ids=ObservationSpan._base_manager.filter(
                        project_id=project_id, trace_id__in=project_trace_ids
                    ).values("id"),
                    match_unstamped=True,
                )

            # Deleted ones too: an Ask run that read these traces has just been
            # ended (retire_analysis_sources), and its results go with them.
            task_ids = [
                str(task_id)
                for task_id in EvalTask._base_manager.filter(
                    project_id=project_id
                ).values_list("id", flat=True)
            ]
            eval_scope = Q(eval_task_id__in=task_ids) | Q(
                custom_eval_config__project_id=project_id
            )
            if project_span_ids:
                eval_scope |= Q(
                    eval_task_id__isnull=True,
                    custom_eval_config__isnull=True,
                    observation_span_id__in=project_span_ids,
                )
            soft_delete_eval_results(
                EvalLogger.no_workspace_objects.filter(
                    trace_id__in=project_trace_ids
                ).filter(eval_scope)
            )
            try:
                from tracer.models.trace_annotation import TraceAnnotation

                # Annotation cleanup is best effort, but a DB error must not poison
                # the enclosing source-retirement transaction.
                with transaction.atomic(using="default"):
                    label_scope = Q(annotation_label__project_id=project_id)
                    if project_org_id is not None:
                        label_scope |= Q(
                            annotation_label__project__isnull=True,
                            annotation_label__organization_id=project_org_id,
                        )
                    TraceAnnotation.no_workspace_objects.filter(
                        label_scope & Q(trace_id__in=project_trace_ids)
                    ).update(deleted=True, deleted_at=now)
            except Exception:
                logger.warning(
                    "trace_annotation_soft_delete_failed",
                    trace_ids=project_trace_ids,
                )

        Trace.no_workspace_objects.filter(id__in=trace_ids).update(
            deleted=True, deleted_at=now
        )
        from tracer.services.attachments.retention import tombstone_deleted_traces

        # Tombstone the traces' attachment occurrences; the erase drain removes bytes.
        tombstone_deleted_traces(traces)
    return [str(trace_id) for trace_id in trace_ids]


def _simulation_context_for_voice_call(
    *,
    organization_id,
    run_scope_q: Q,
    span_attributes=None,
    eval_attributes=None,
    raw_log=None,
    metadata=None,
    processed_log=None,
):
    """Return canonical simulator context for a voice trace, if one exists."""

    call_execution_id = _first_string_value(
        span_attributes,
        eval_attributes,
        raw_log,
        metadata,
        processed_log,
        keys=_SIMULATOR_CALL_EXECUTION_KEYS,
    )

    call = None
    if call_execution_id:
        if not _is_uuid(call_execution_id):
            logger.warning(
                "voice_call_invalid_simulator_call_execution_id",
                call_execution_id=call_execution_id,
            )
        else:
            try:
                from simulate.models.test_execution import CallExecution

                call = (
                    CallExecution.objects.select_related("test_execution", "scenario")
                    .filter(
                        run_scope_q,
                        id=call_execution_id,
                        test_execution__run_test__organization_id=organization_id,
                        test_execution__run_test__deleted=False,
                        test_execution__deleted=False,
                    )
                    .first()
                )
            except Exception:
                logger.warning(
                    "voice_call_simulation_context_lookup_failed",
                    call_execution_id=call_execution_id,
                )

    if call is None:
        provider_call_id = None
        if isinstance(processed_log, dict):
            provider_call_id = processed_log.get("call_id")
        if provider_call_id is None and isinstance(raw_log, dict):
            provider_call_id = raw_log.get("id") or raw_log.get("call_id")

        if provider_call_id:
            try:
                from simulate.models.test_execution import CallExecution

                call = (
                    CallExecution.objects.select_related("test_execution", "scenario")
                    .filter(
                        Q(customer_call_id=provider_call_id)
                        | Q(service_provider_call_id=provider_call_id),
                        run_scope_q,
                        test_execution__run_test__organization_id=organization_id,
                        test_execution__run_test__deleted=False,
                        test_execution__deleted=False,
                    )
                    .order_by("-created_at")
                    .first()
                )
            except Exception:
                logger.warning(
                    "voice_call_simulation_context_lookup_failed",
                    provider_call_id=str(provider_call_id),
                )

    if call is None:
        return {}

    scenario_graph = {}
    scenario_graph_id = None
    if call.scenario_id:
        try:
            from simulate.models.scenario_graph import ScenarioGraph

            graph = (
                ScenarioGraph.objects.filter(
                    scenario_id=call.scenario_id, is_active=True
                )
                .order_by("-created_at")
                .first()
            )
            if graph:
                scenario_graph_id = str(graph.id)
                scenario_graph = (
                    graph.graph_config.get("graph_data", {})
                    if isinstance(graph.graph_config, dict)
                    else {}
                )
        except Exception:
            logger.warning(
                "voice_call_scenario_graph_lookup_failed",
                call_execution_id=str(call.id),
                scenario_id=str(call.scenario_id),
            )

    return {
        "call_execution_id": str(call.id),
        "test_execution_id": str(call.test_execution_id),
        "scenario_id": str(call.scenario_id) if call.scenario_id else None,
        "scenario_name": call.scenario.name if call.scenario_id else None,
        "scenario_graph_id": scenario_graph_id,
        "scenario_graph": scenario_graph,
    }


def _annotation_score_span_ids(
    annotation_label_ids,
    project_id,
    *,
    max_span_ids=TRACE_LIST_ANNOTATION_SCORE_SPAN_LIMIT,
):
    """Return a bounded scored-span identity set for one tracer project.

    A public trace page must never enumerate every span in its candidate traces
    just to discover which ones have annotations: one trace can legitimately
    contain millions (or more) unannotated spans.  ``Score`` is authoritative
    for annotations and carries the indexed, denormalized tracer project id, so
    discover only observation-span ids that can contribute to the requested
    label columns.  The subsequent ClickHouse lookup intersects this finite set
    with the page's trace ids and time window.

    ``Score.project_id`` is deliberately not used here; that FK belongs to the
    model-hub project id space.  ``tracer_project_id`` is the observability
    tenancy boundary and is populated/backfilled by the direct-write rollout.

    The ``LIMIT + 1`` sentinel is fail-closed: exceeding the explicit bound
    raises before ClickHouse is contacted. It never publishes a partial
    annotation map and never materializes the project's full score history.
    A missing project scope with requested labels is also rejected; a trace id
    is customer-controlled and cannot serve as an organization tenant key.
    """
    if not annotation_label_ids:
        return ()
    if not project_id:
        raise AnnotationScoreReadBoundExceeded(
            "annotation score hydration requires an explicit tracer project"
        )
    finite_limit = max(int(max_span_ids), 1)
    rows = tuple(
        str(span_id)
        for span_id in Score.no_workspace_objects.filter(
            tracer_project_id=project_id,
            label_id__in=annotation_label_ids,
            trace_id__isnull=True,
            observation_span_id__isnull=False,
            deleted=False,
        )
        .order_by()
        .values_list("observation_span_id", flat=True)
        .distinct()[: finite_limit + 1]
        if span_id
    )
    if len(rows) > finite_limit:
        raise AnnotationScoreReadBoundExceeded(
            "annotation score span identity limit exceeded"
        )
    return rows


def _annotation_score_span_ids_by_project(
    annotation_label_ids_by_project,
    trace_identities,
    *,
    max_span_ids=TRACE_LIST_ANNOTATION_SCORE_SPAN_LIMIT,
):
    """Discover a finite, tenant-qualified scored-span set for an org page.

    The page's ``(project_id, trace_id)`` identities are the authorization and
    candidate boundary.  PostgreSQL can identify legacy span-linked scores by
    tracer project but cannot join the direct-write ClickHouse span table, so
    this reads only those candidate projects and lets one pair-scoped CH replay
    intersect the finite score ids with the exact page trace identities.
    """
    candidate_project_ids = tuple(
        dict.fromkeys(
            str(candidate_project_id)
            for candidate_project_id, candidate_trace_id in trace_identities or ()
            if candidate_project_id and candidate_trace_id
        )
    )
    labels_by_project = {
        str(candidate_project_id): tuple(
            dict.fromkeys(str(label_id) for label_id in label_ids if label_id)
        )
        for candidate_project_id, label_ids in (
            annotation_label_ids_by_project or {}
        ).items()
        if str(candidate_project_id) in candidate_project_ids
    }
    label_ids = tuple(
        dict.fromkeys(
            label_id
            for candidate_project_id in candidate_project_ids
            for label_id in labels_by_project.get(candidate_project_id, ())
        )
    )
    if not candidate_project_ids or not label_ids:
        return {}

    finite_limit = max(int(max_span_ids), 1)
    rows = tuple(
        (str(row_project_id), str(span_id))
        for row_project_id, span_id in Score.no_workspace_objects.filter(
            tracer_project_id__in=candidate_project_ids,
            label_id__in=label_ids,
            trace_id__isnull=True,
            observation_span_id__isnull=False,
            deleted=False,
        )
        .order_by()
        .values_list("tracer_project_id", "observation_span_id")
        .distinct()[: finite_limit + 1]
        if row_project_id and span_id
    )
    if len(rows) > finite_limit:
        raise AnnotationScoreReadBoundExceeded(
            "annotation score span identity limit exceeded"
        )

    rows_by_project: dict[str, list[str]] = {}
    for row_project_id, span_id in rows:
        # The tenant predicate already constrains this, but keep an explicit
        # in-process guard so malformed/mocked rows cannot widen the page.
        if row_project_id not in labels_by_project:
            raise AnnotationScoreReadBoundExceeded(
                "annotation score replay escaped candidate project scope"
            )
        rows_by_project.setdefault(row_project_id, []).append(span_id)
    return {
        row_project_id: tuple(dict.fromkeys(span_ids))
        for row_project_id, span_ids in rows_by_project.items()
    }


def _build_annotation_map_from_scores(
    trace_ids,
    annotation_label_ids,
    label_types,
    span_trace_map=None,
    analytics=None,
    project_id=None,
    start_date=None,
    end_date=None,
    trace_identities=None,
    annotation_label_ids_by_project=None,
):
    """Fetch annotation values from PG Score table and build annotation_map.

    Always reads from PG to guarantee read-after-write consistency —
    annotations are written to PG first and CDC replication to ClickHouse
    may lag, causing newly created annotations to be invisible.

    ``project_id``/``start_date``/``end_date`` scope the span->trace CH
    lookup when this builds the map itself (span_trace_map not supplied).
    Direct-write callers supply their V2 analytics service; the fallback is
    also explicitly V2 so routing flags can never select the legacy cluster.

    Returns:
        Dict mapping trace_id -> label_id -> structured annotation data
        matching the format produced by build_annotation_subqueries (PG ORM path).
    """
    org_scoped = trace_identities is not None
    effective_label_ids = tuple(
        dict.fromkeys(
            [
                *(annotation_label_ids or ()),
                *(
                    label_id
                    for label_ids in (annotation_label_ids_by_project or {}).values()
                    for label_id in label_ids
                ),
            ]
        )
    )
    if not trace_ids or not effective_label_ids:
        return {}
    if span_trace_map is None:
        if org_scoped:
            scored_span_ids_by_project = _annotation_score_span_ids_by_project(
                annotation_label_ids_by_project,
                trace_identities,
            )
            scored_span_identities = tuple(
                (candidate_project_id, span_id)
                for candidate_project_id, span_ids in scored_span_ids_by_project.items()
                for span_id in span_ids
            )
            if scored_span_identities:
                analytics = analytics or V2AnalyticsQueryService()
                span_trace_map = analytics.get_span_trace_map(
                    trace_ids,
                    trace_identities=trace_identities,
                    scored_span_identities=scored_span_identities,
                )
            else:
                span_trace_map = {}
        else:
            scored_span_ids = _annotation_score_span_ids(
                annotation_label_ids, project_id
            )
            if scored_span_ids:
                analytics = analytics or V2AnalyticsQueryService()
                span_trace_map = analytics.get_span_trace_map(
                    trace_ids,
                    project_id=project_id,
                    start_date=start_date,
                    end_date=end_date,
                    scored_span_ids=scored_span_ids,
                )
            else:
                # Direct trace-linked Score rows still need to be returned, but a
                # project with no span-linked scores requires no ClickHouse query.
                span_trace_map = {}
    annotation_read_kwargs = {"project_id": project_id}
    if org_scoped:
        annotation_read_kwargs.update(
            trace_identities=trace_identities,
            annotation_label_ids_by_project=annotation_label_ids_by_project,
        )
    return _build_annotation_map_from_scores_pg(
        trace_ids,
        effective_label_ids if org_scoped else annotation_label_ids,
        label_types,
        span_trace_map,
        **annotation_read_kwargs,
    )


def _annotator_column_key(annotator_id):
    """Under which key of a label's ``annotators`` a score stands: its giver, or
    "None" for one that names nobody (an end user), as the column that
    ``update_span_column_config_based_on_annotations`` makes for those reads it."""
    return str(None if annotator_id == NIL_UUID else annotator_id)


def _add_annotation(trace_entry, lid, ltype, stored, uid, user_name):
    """Adds the answer in one stored score to its trace's entry. It is read as
    the Annotation scores page reads it (``list_cell``); a stored value that
    holds no answer adds nothing, as it is not counted there either."""
    answer = list_cell(stored, ltype)
    if answer is None:
        return
    person = {"user_id": uid, "user_name": user_name}

    if ltype in ("numeric", "star"):
        entry = trace_entry.setdefault(
            lid, {"score": None, "count": 0, "_sum": 0.0, "annotators": {}}
        )
        # The average with its fraction, and of how many answers it is one.
        entry["_sum"] += answer
        entry["count"] += 1
        entry["score"] = entry["_sum"] / entry["count"]
        anno = entry["annotators"].setdefault(
            uid, {**person, "_sum": 0.0, "_count": 0, "score": None}
        )
        anno["_sum"] += answer
        anno["_count"] += 1
        anno["score"] = anno["_sum"] / anno["_count"]

    elif ltype == "thumbs_up_down":
        entry = trace_entry.setdefault(
            lid, {"thumbs_up": 0, "thumbs_down": 0, "annotators": {}}
        )
        entry["thumbs_up" if answer else "thumbs_down"] += 1
        anno = entry["annotators"].setdefault(
            uid, {**person, "_up": 0, "_down": 0, "score": None}
        )
        anno["_up" if answer else "_down"] += 1
        anno["score"] = anno["_up"] / (anno["_up"] + anno["_down"]) * 100.0

    elif ltype == "categorical":
        entry = trace_entry.setdefault(lid, {"annotators": {}})
        for choice in answer:
            entry[choice] = entry.get(choice, 0) + 1
        anno = entry["annotators"].setdefault(uid, {**person, "value": []})
        anno["value"] = list({*anno["value"], *answer})

    elif ltype == "text":
        entry = trace_entry.setdefault(lid, {"score": answer, "annotators": {}})
        # Keep latest text as the aggregate display (text doesn't average)
        entry["score"] = answer
        entry["annotators"][uid] = {**person, "value": answer}

    else:
        trace_entry.setdefault(lid, {"score": answer, "annotators": {}})


def _build_annotation_map_from_scores_ch(trace_ids, annotation_label_ids, label_types):
    """ClickHouse implementation of annotation map builder."""
    import json

    from accounts.models.user import User

    analytics = AnalyticsQueryService()

    sql = """
    SELECT
        toString(trace_id) AS trace_id,
        toString(label_id) AS label_id,
        value,
        toString(annotator_id) AS annotator_id
    FROM model_hub_score FINAL
    WHERE trace_id IN %(trace_ids)s
      AND label_id IN %(label_ids)s
      AND _peerdb_is_deleted = 0
    """
    params = {
        "trace_ids": tuple(str(t) for t in trace_ids),
        "label_ids": tuple(str(lid) for lid in annotation_label_ids),
    }
    result = analytics.execute_ch_query(sql, params)

    # Collect unique annotator IDs for name resolution
    annotator_ids = set()
    for row in result.data:
        aid = row.get("annotator_id")
        if aid and aid != "00000000-0000-0000-0000-000000000000":
            annotator_ids.add(aid)

    # Batch lookup annotator names from PG
    user_name_map = {}
    if annotator_ids:
        users = User.objects.filter(id__in=list(annotator_ids)).values(
            "id", "name", "email"
        )
        for u in users:
            uid = str(u["id"])
            user_name_map[uid] = u["name"] or u["email"] or "Unknown"

    annotation_map: dict[str, dict[str, dict[str, Any]]] = {}
    for row in result.data:
        tid = row["trace_id"]
        lid = row["label_id"]
        uid = _annotator_column_key(row.get("annotator_id"))
        user_name = user_name_map.get(uid, "Unknown")
        ltype = label_types.get(lid, "").lower()
        annotation_map.setdefault(tid, {})

        # Parse the value JSON string from CH
        raw_val = row.get("value", "{}")
        if isinstance(raw_val, str):
            try:
                val = json.loads(raw_val)
            except (json.JSONDecodeError, TypeError):
                val = {}
        else:
            val = raw_val if isinstance(raw_val, dict) else {}
        _add_annotation(annotation_map[tid], lid, ltype, val, uid, user_name)

    # Strip internal accumulators before returning — same rationale as
    # the PG path.
    for trace_entry in annotation_map.values():
        for label_entry in trace_entry.values():
            label_entry.pop("_sum", None)
            label_entry.pop("_count", None)
            for anno in label_entry.get("annotators", {}).values():
                anno.pop("_sum", None)
                anno.pop("_count", None)
                anno.pop("_up", None)
                anno.pop("_down", None)

    return annotation_map


def _build_annotation_map_from_scores_pg(
    trace_ids,
    annotation_label_ids,
    label_types,
    span_trace_map=None,
    *,
    project_id=None,
    trace_identities=None,
    annotation_label_ids_by_project=None,
):
    """PG fallback implementation of annotation map builder.

    Per-queue scoring means a single (trace, label, annotator) can now
    have multiple Score rows — one per queue review context. The trace
    list aggregate must average across *every* contribution, not collapse
    them by annotator. We accumulate counts/sums while iterating and
    average per-annotator within their queues as well so the per-annotator
    breakdown stays meaningful (one number per annotator, averaging their
    queues).
    """
    from django.db.models import Q

    span_trace_map = span_trace_map or {}
    org_scoped = trace_identities is not None
    candidate_trace_identities = tuple(
        dict.fromkeys(
            (str(candidate_project_id), str(candidate_trace_id))
            for candidate_project_id, candidate_trace_id in trace_identities or ()
            if candidate_project_id and candidate_trace_id
        )
    )
    candidate_trace_identity_set = set(candidate_trace_identities)
    span_ids = list(span_trace_map.keys())
    annotation_map: dict[Any, dict[str, dict[str, Any]]] = {}
    # Trace- or span-linked scores by column id (no dropped-table JOIN).
    if org_scoped:
        trace_ids_by_project: dict[str, list[str]] = {}
        span_ids_by_project: dict[str, list[str]] = {}
        for candidate_project_id, candidate_trace_id in candidate_trace_identities:
            trace_ids_by_project.setdefault(candidate_project_id, []).append(
                candidate_trace_id
            )
        for candidate_project_id, candidate_span_id in span_ids:
            span_ids_by_project.setdefault(str(candidate_project_id), []).append(
                str(candidate_span_id)
            )

        # Keep SQL topology O(candidate projects), not O(candidate spans).
        # A page may map tens of thousands of legacy scored spans; emitting one
        # OR node per identity can overflow PostgreSQL's parser/parameter stack.
        # Project-qualified IN predicates preserve composite tenant identity
        # while keeping the expression tree finite and shallow.
        entity_scope = Q(pk__in=[])
        for candidate_project_id in trace_ids_by_project:
            allowed_project_labels = tuple(
                dict.fromkeys(
                    str(label_id)
                    for label_id in (annotation_label_ids_by_project or {}).get(
                        candidate_project_id, ()
                    )
                    if label_id
                )
            )
            if not allowed_project_labels:
                continue
            candidate_project_trace_ids = tuple(
                dict.fromkeys(trace_ids_by_project[candidate_project_id])
            )
            if candidate_project_trace_ids:
                entity_scope |= Q(
                    tracer_project_id=candidate_project_id,
                    trace_id__in=candidate_project_trace_ids,
                    label_id__in=allowed_project_labels,
                )
            candidate_project_span_ids = tuple(
                dict.fromkeys(span_ids_by_project.get(candidate_project_id, ()))
            )
            if candidate_project_span_ids:
                entity_scope |= Q(
                    tracer_project_id=candidate_project_id,
                    observation_span_id__in=candidate_project_span_ids,
                    label_id__in=allowed_project_labels,
                )
    else:
        entity_scope = Q(trace_id__in=trace_ids)
        if span_ids:
            entity_scope |= Q(observation_span_id__in=span_ids)
    score_filters = {
        "label_id__in": annotation_label_ids,
        "deleted": False,
    }
    if project_id:
        score_filters["tracer_project_id"] = project_id
    elif org_scoped:
        score_filters["tracer_project_id__in"] = tuple(
            dict.fromkeys(
                candidate_project_id
                for candidate_project_id, _ in candidate_trace_identities
            )
        )
    scores = list(
        Score.no_workspace_objects.filter(
            entity_scope,
            **score_filters,
        ).select_related("annotator")[: TRACE_LIST_ANNOTATION_SCORE_SPAN_LIMIT + 1]
    )
    if len(scores) > TRACE_LIST_ANNOTATION_SCORE_SPAN_LIMIT:
        raise AnnotationScoreReadBoundExceeded("annotation score row limit exceeded")

    for s in scores:
        score_project_id = str(getattr(s, "tracer_project_id", None) or "")
        if org_scoped:
            tid = (
                (score_project_id, str(s.trace_id))
                if s.trace_id
                else span_trace_map.get((score_project_id, str(s.observation_span_id)))
            )
            if tid not in candidate_trace_identity_set:
                continue
            allowed_labels = {
                str(label_id)
                for label_id in (annotation_label_ids_by_project or {}).get(
                    score_project_id, ()
                )
            }
            if str(s.label_id) not in allowed_labels:
                continue
        else:
            tid = (
                str(s.trace_id)
                if s.trace_id
                else span_trace_map.get(str(s.observation_span_id))
            )
        if not tid or tid == "None":
            continue
        lid = str(s.label_id)
        user_name = (
            (s.annotator.name or s.annotator.email or "Unknown")
            if s.annotator
            else "Unknown"
        )
        ltype = label_types.get(lid, "").lower()
        _add_annotation(
            annotation_map.setdefault(tid, {}),
            lid,
            ltype,
            s.value,  # JSONField
            _annotator_column_key(s.annotator_id),
            user_name,
        )

    # Strip internal aggregation accumulators so the JSON payload stays
    # clean. The frontend only needs `score`, per-annotator scores, and
    # the categorical/thumbs counts.
    for trace_entry in annotation_map.values():
        for label_entry in trace_entry.values():
            label_entry.pop("_sum", None)
            label_entry.pop("_count", None)
            for anno in label_entry.get("annotators", {}).values():
                anno.pop("_sum", None)
                anno.pop("_count", None)
                anno.pop("_up", None)
                anno.pop("_down", None)

    return annotation_map


# The content of a serialized trace row that may hold attachment references.
_TRACE_ROW_CONTENT_FIELDS = ("input", "output", "metadata")


def _serve_trace_rows_without_attachments(rows) -> None:
    """Serialized trace rows, as a list or an update serves them, with no
    attachment reference in their content (``without_attachment_references``).
    The trace detail alone serves them, once the recording gate has passed
    the whole trace. Changes the rows in place."""
    from simulate.utils.recording_visibility import without_attachment_references

    for row in rows or ():
        if not isinstance(row, dict):
            continue
        for field in _TRACE_ROW_CONTENT_FIELDS:
            if field in row:
                row[field] = without_attachment_references(row[field])


# The content of a served span entry that may hold attachment references.
_SPAN_ENTRY_CONTENT_FIELDS = ("input", "output", "metadata", "span_events")


def _serve_span_tree_without_attachments(nodes) -> None:
    """Span entries, ``{"observation_span": ..., "children": [...]}`` at any
    depth, with no attachment reference in their content
    (``without_attachment_references``). The descendants of a root span are
    built from the rows read for them, not by the span serializer, so every
    entry is filtered here. Walked with an explicit stack; changes the
    entries in place."""
    from simulate.utils.recording_visibility import without_attachment_references

    stack = list(nodes or ())
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        span = node.get("observation_span")
        if isinstance(span, dict):
            for field in _SPAN_ENTRY_CONTENT_FIELDS:
                if field in span:
                    span[field] = without_attachment_references(span[field])
        children = node.get("children")
        if isinstance(children, list):
            stack.extend(children)


class TraceView(CurrentTraceAuthorityMixin, BaseModelViewSetMixin, ModelViewSet):
    workspace_independent_actions = frozenset({"get_properties"})
    # Re-authorizes every attachment for the viewer's live application session.
    # With FI_ATTACHMENTS_ENABLED off it does no I/O and changes no response.
    attachment_reader = ControlPlaneReader()

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()
    serializer_class = TraceSerializer

    def _save_trace(self, serializer):
        row = dict(serializer.validated_data)
        if "project" not in row:
            row["project"] = serializer.instance.project
        try:
            scrub_pii_in_trace_rows([row])
            trace = serializer.save(**row)
        except (OperationalError, InterfaceError):
            raise
        except Exception as exc:  # noqa: BLE001 - request boundary, logs the class only
            logger.error("trace_write_failed", error_type=type(exc).__name__)
            raise APIException("The trace could not be stored.") from None
        mirror_traces_on_commit([trace.id])

    def perform_create(self, serializer):
        self._save_trace(serializer)

    def perform_update(self, serializer):
        self._save_trace(serializer)

    @staticmethod
    def _to_finite_number(value):
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(parsed):
            return None
        return parsed

    @staticmethod
    def _round_metric(value):
        """Round a numeric metric to an integer for display.

        Returns None for non-numeric or non-finite values.  This ensures
        the API response matches the ClickHouse filter expressions so
        that filtering and display always agree.
        """
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(parsed):
            return None
        return int(round(parsed))

    def _extract_voice_turn_and_talk_metrics(self, attrs: dict, raw_log: dict):
        """Extract normalized per-call voice metrics for UI consumption."""
        attrs = attrs or {}
        raw_log = raw_log or {}
        call_attrs = attrs.get("call") if isinstance(attrs.get("call"), dict) else {}
        perf = (raw_log.get("artifact") or {}).get("performanceMetrics") or {}
        structured = (raw_log.get("analysis") or {}).get("structuredData") or {}

        turn_count = self._round_metric(attrs.get("call.total_turns"))

        talk_ratio_candidates = [
            attrs.get("call.talk_ratio"),
            attrs.get("call.talkRatio"),
            attrs.get("talkRatio"),
            call_attrs.get("talk_ratio"),
            call_attrs.get("talkRatio"),
            perf.get("talkRatio"),
            structured.get("talkRatio"),
            structured.get("talk_ratio"),
            attrs.get("avg_talk_ratio"),
            (
                (attrs.get("metrics_data") or {}).get("talk_ratio")
                if isinstance(attrs.get("metrics_data"), dict)
                else None
            ),
        ]

        talk_ratio = None
        for candidate in talk_ratio_candidates:
            parsed = self._to_finite_number(candidate)
            if parsed is not None and parsed >= 0:
                talk_ratio = parsed
                break

        if talk_ratio is None:
            agent_percentage_candidates = [
                attrs.get("call.agent_talk_percentage"),
                attrs.get("call.agentTalkPercentage"),
                attrs.get("agentTalkPercentage"),
                call_attrs.get("agent_talk_percentage"),
                call_attrs.get("agentTalkPercentage"),
                structured.get("agentTalkPercentage"),
            ]
            for candidate in agent_percentage_candidates:
                parsed = self._to_finite_number(candidate)
                if parsed is None or parsed < 0 or parsed > 100:
                    continue
                if parsed >= 100:
                    talk_ratio = None
                else:
                    talk_ratio = parsed / (100 - parsed)
                break

        agent_talk_percentage = None
        bot_talk_pct = None
        user_talk_pct = None
        if talk_ratio is not None:
            denominator = talk_ratio + 1
            if denominator > 0:
                raw_bot_pct = (talk_ratio / denominator) * 100
                agent_talk_percentage = round(raw_bot_pct, 2)
                # Integer split rendered by the FE (no client-side rounding).
                bot_talk_pct = round(raw_bot_pct)
                user_talk_pct = 100 - bot_talk_pct

        return {
            "turn_count": turn_count,
            "talk_ratio": talk_ratio,
            "agent_talk_percentage": agent_talk_percentage,
            "bot_talk_pct": bot_talk_pct,
            "user_talk_pct": user_talk_pct,
        }

    def get_queryset(self):
        trace_id = self.kwargs.get("pk")

        # Traces of the live projects the caller can read now.
        scope = _project_workspace_scope_q(self.request)
        query_Set = super().get_queryset().filter(scope)

        # Keep browse reads routed, but load mutation targets from the writer.
        if getattr(self, "action", None) in {"update", "partial_update", "destroy"}:
            query_Set = query_Set.using("default")

        if trace_id:
            return query_Set.filter(id=trace_id)

        project_id = self.request.query_params.get("project_id")
        project_version_id = self.request.query_params.get("project_version_id")
        trace_ids = self.request.query_params.get("trace_ids")

        if project_id:
            query_Set = query_Set.filter(project_id=project_id)

        if project_version_id:
            query_Set = query_Set.filter(project_version_id=project_version_id)

        if trace_ids:
            trace_ids = trace_ids.split(",")
            query_Set = (
                query_Set.filter(id__in=trace_ids) if len(trace_ids) > 0 else query_Set
            )

        return query_Set

    def perform_destroy(self, instance):
        from tracer.services.analysis_retention import read_session_aliases
        from tracer.services.derived_metrics.pg_response_hooks import (
            cooperative_pg_response_writer,
        )

        # A ClickHouse read, so before the writer: every other one waits for it.
        session_aliases = read_session_aliases(
            [instance.session_id] if instance.session_id else []
        )
        with cooperative_pg_response_writer():
            _soft_delete_trace_tree([instance], session_aliases=session_aliases)

    def get_renderers(self):
        renderers = super().get_renderers()
        if getattr(self, "action", None) != "retrieve":
            return renderers
        # The same negotiation list. The trace-detail span tree can nest past
        # the recursion limit, which the stock JSON encoder cannot render.
        return [
            TraceDetailJSONRenderer() if type(renderer) is JSONRenderer else renderer
            for renderer in renderers
        ]

    @validated_request(
        query_serializer=TraceDetailQuerySerializer,
        responses={
            200: TraceDetailResponseSerializer,
            **ERROR_RESPONSES,
            404: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    def retrieve(self, request, *args, **kwargs):
        """
        Retrieve a trace by its ID.

        Query params:
        - project_id (optional) — the project the trace was opened from.
        - test_execution_id or call_execution_id (optional) — a run the caller
          can read; the hidden simulation project of that run's agent is read
          in place of the caller's projects.
        """
        from tracer.services.clickhouse.v2.trace_detail_reads import (
            TraceDetailReadUnavailable,
        )

        query = getattr(request, "validated_query_data", {})
        try:
            raw_trace_id = kwargs.get("pk")
            trace_id = raw_trace_id
            if isinstance(raw_trace_id, str):
                candidate = raw_trace_id.strip()
                if len(candidate) == 32 and all(
                    ch in "0123456789abcdefABCDEF" for ch in candidate
                ):
                    try:
                        trace_id = str(UUID(hex=candidate))
                    except ValueError:
                        trace_id = candidate
            from tracer.services.clickhouse.v2.query_builders.trace_detail import (
                TraceDetailHandlerV2,
            )

            handler = TraceDetailHandlerV2(
                view=self,
                request=request,
                pk=trace_id,
                analytics=V2AnalyticsQueryService(),
                project_id=query.get("project_id"),
                test_execution_id=query.get("test_execution_id"),
                call_execution_id=query.get("call_execution_id"),
                cluster_id=query.get("cluster_id"),
            )
            result = handler.fetch()
            from tracer.services.attachments.view_enrichment import enrich_trace_detail

            enrich_trace_detail(
                request=request,
                result=result,
                reader=self.attachment_reader,
            )
            return self._gm.success_response(result)
        except Trace.DoesNotExist as exc:
            recorded_result = _resolve_recorded_experiment_trace(request, trace_id)
            if recorded_result is not None:
                return self._gm.success_response(recorded_result)
            hint = exc.args[0] if exc.args else None
            logger.info(
                "trace_detail_not_found",
                trace_id=str(kwargs.get("pk") or ""),
                outcome="not_found",
                scope=(
                    hint if hint in ("scope_empty", "scope_searched") else "unspecified"
                ),
                project_pinned=bool(query.get("project_id")),
                run_scoped=bool(
                    query.get("test_execution_id") or query.get("call_execution_id")
                ),
            )
            return self._gm.not_found(
                f"error retrieving trace {get_error_message('ERROR_GETTING_TRACE')}"
            )
        except TraceDetailReadUnavailable as exc:
            recorded_result = _resolve_recorded_experiment_trace(request, trace_id)
            if recorded_result is not None:
                return self._gm.success_response(recorded_result)
            logger.warning(
                "trace_detail_bounded_read_incomplete",
                trace_id=str(kwargs.get("pk") or ""),
                outcome="unavailable",
                error_code=exc.code,
            )
            if exc.code == "project_scope_too_large":
                # A fixed scope limit never clears on retry, so do not signal
                # a transient outage; tell the caller how to narrow the read.
                return self._gm.custom_error_response(
                    status.HTTP_400_BAD_REQUEST,
                    "Too many readable projects to search for this trace. "
                    "Pass project_id to look it up.",
                    code="project_scope_too_large",
                )
            if exc.code == "span_limit_exceeded":
                # The span cap is fixed, so a retry can never open this trace.
                # Status and code stay as they were for clients keyed on them.
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    TRACE_DETAIL_SPAN_LIMIT_MESSAGE,
                    code="service_unavailable",
                )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace details are temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except RecordingLookupUnavailable as exc:
            # The recording verdict of the trace was not reached: the trace is
            # unavailable, not served without it.
            logger.warning(
                "trace_detail_recordings_unavailable",
                trace_id=str(kwargs.get("pk") or ""),
                outcome="unavailable",
                error_type=type(exc.__cause__ or exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace details are temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as exc:
            logger.exception(
                "trace_detail_request_failed",
                trace_id=str(kwargs.get("pk") or ""),
                outcome="server_error",
                error_type=type(exc).__name__,
            )
            return self._gm.internal_server_error_response(
                "Trace details could not be loaded"
            )

    # Keys to strip from the list response (heavy / detail-only fields).
    _VOICE_CALL_HEAVY_KEYS = frozenset(
        {
            "transcript",
            "messages",
            "recording",
            "stereo_recording_url",
            "call_metadata",
            "analysis_data",
            "evaluation_data",
            "error_message",
            "observation_span",
            "call_logs",
            "raw_log",
        }
    )

    @staticmethod
    def _build_recording_dict(attrs):
        """Build a recording dict from span attributes. Shared by list & detail."""

        def _get(key):
            return attrs.get(key)

        return {
            "mono": {
                "combined_url": _get(
                    f"{ConversationAttributes.CONVERSATION_RECORDING}.{ConversationAttributes.MONO_COMBINED}"
                ),
                "customer_url": _get(
                    f"{ConversationAttributes.CONVERSATION_RECORDING}.{ConversationAttributes.MONO_CUSTOMER}"
                ),
                "assistant_url": _get(
                    f"{ConversationAttributes.CONVERSATION_RECORDING}.{ConversationAttributes.MONO_ASSISTANT}"
                ),
            },
            "stereo_url": _get(
                f"{ConversationAttributes.CONVERSATION_RECORDING}.{ConversationAttributes.STEREO}"
            ),
        }

    @staticmethod
    def _recording_available(recording):
        """True when the recording dict carries any playable URL. Collector pulls
        drop raw_log so process_raw_logs can't infer this; derive it from the
        recovered URLs (mirrors transcript_available)."""
        rec = recording or {}
        mono = rec.get("mono") or {}
        return bool(
            rec.get("stereo_url")
            or mono.get("combined_url")
            or mono.get("customer_url")
            or mono.get("assistant_url")
        )

    def populate_call_logs_result(
        self, qs, eval_configs, annotation_labels=None, *, detail_mode=False
    ):
        results = []
        # Materialize qs so we can do a single bulk-fetch for the agent-eval
        # output_str fallback below (otherwise we'd N×M query inside the loop —
        # one lookup per (trace × choices/score config) pair).
        qs = list(qs)

        # Pre-fetch EvalLogger.output_str for traces × configs whose template
        # output type is "choices" or "score". Agent-evaluator writes the result
        # as a Python dict literal in output_str (e.g. "{'score': 0.0,
        # 'choice': 'never'}") when output_float/output_str_list are empty.
        # Keyed by (trace_id, config_id); only the most recent row per pair.
        _str_lookup_configs = [
            c
            for c in eval_configs
            if (
                (getattr(getattr(c, "eval_template", None), "config", None) or {}).get(
                    "output"
                )
            )
            in (EvalOutputType.CHOICES.value, EvalOutputType.SCORE.value)
        ]
        output_str_map: dict[tuple, EvalLogger] = {}
        if _str_lookup_configs and qs:
            trace_ids_for_lookup = [t.id for t in qs]
            for log in (
                EvalLogger.objects.filter(
                    trace_id__in=trace_ids_for_lookup,
                    custom_eval_config_id__in=[c.id for c in _str_lookup_configs],
                    deleted=False,
                )
                .order_by("trace_id", "custom_eval_config_id", "-created_at")
                .only("trace_id", "custom_eval_config_id", "output_str")
            ):
                key = (log.trace_id, log.custom_eval_config_id)
                if key not in output_str_map:  # first hit = most recent
                    output_str_map[key] = log

        for trace in qs:
            attrs = getattr(trace, "span_attributes", None) or {}
            metadata = getattr(trace, "metadata", None) or {}

            # Extract values from span_attributes (flattened keys)
            def attr(key: str):
                return attrs.get(key)  # noqa: B023

            recording = self._build_recording_dict(attrs)

            # Raw provider payload if present (collector ships it as JSON string)
            raw_log = span_raw_log(attrs)
            provider = trace.provider or "vapi"

            processed_log = ObservabilityService.process_raw_logs(
                raw_log, provider, span_attributes=attrs
            )
            voice_metrics = self._extract_voice_turn_and_talk_metrics(attrs, raw_log)

            # Observation spans are served by the detail endpoint — skip
            # serialization here (~2.8 MB per row).
            observation_span: list[dict[str, Any]] = []

            # Use the stored call.duration from eval_attributes as the single
            # source of truth so the API response always matches the metric.
            stored_duration = attrs.get(CallAttributes.DURATION)
            if stored_duration is not None:
                stored_duration = int(stored_duration)

            # TODO: Verification via testing pending
            result = {
                **processed_log,
                "id": str(trace.id),
                "trace_id": str(trace.id),
                "call_metadata": metadata,
                "recording": recording,
                "recording_available": self._recording_available(recording),
                "observation_span": observation_span,
                "turn_count": voice_metrics.get("turn_count"),
                "talk_ratio": voice_metrics.get("talk_ratio"),
                "agent_talk_percentage": voice_metrics.get("agent_talk_percentage"),
                "bot_talk_pct": voice_metrics.get("bot_talk_pct"),
                "user_talk_pct": voice_metrics.get("user_talk_pct"),
                "avg_agent_latency_ms": self._round_metric(
                    attr("avg_agent_latency_ms")
                ),
                "user_wpm": self._round_metric(attr(CallAttributes.USER_WPM)),
                "bot_wpm": self._round_metric(attr(CallAttributes.BOT_WPM)),
                "user_interruption_count": self._round_metric(
                    attr("user_interruption_count")
                ),
                "ai_interruption_count": self._round_metric(
                    attr("ai_interruption_count")
                ),
            }
            if stored_duration is not None:
                result["duration_seconds"] = stored_duration

            # Add metrics per eval config
            metrics = {}
            for config in eval_configs:
                data = getattr(trace, f"metric_{config.id}", None)
                metric_type = getattr(trace, f"metric_type_{config.id}", None)
                reason = getattr(trace, f"metric_reason_{config.id}", None)
                error = getattr(trace, f"error_{config.id}", False)
                metric_name = getattr(config, "name", None) or (
                    getattr(config, "eval_template", None).name
                    if getattr(config, "eval_template", None)
                    else None
                )

                metric_entry = {
                    "name": metric_name,
                    "output_type": metric_type,
                    "reason": reason,
                    "error": error,
                }

                if isinstance(data, list):
                    # str_list type returns a direct array of choices
                    metric_entry["output"] = data
                elif isinstance(data, dict) and "score" in data.keys():
                    score_val = data.get("score")
                    if metric_type == EvalOutputType.PASS_FAIL:
                        metric_entry["output"] = "Pass" if score_val > 0 else "Fail"
                    else:
                        metric_entry["output"] = (
                            round(score_val, 2)
                            if isinstance(score_val, int | float)
                            else score_val
                        )
                elif isinstance(data, dict) and data:
                    per_choice = []
                    for choice_key, val in data.items():
                        score_val = val.get("score") if isinstance(val, dict) else None
                        choice_score = (
                            round(score_val, 2)
                            if isinstance(score_val, int | float)
                            else score_val
                        )
                        if choice_score > 0:
                            per_choice.append(choice_key)
                    metric_entry["output"] = per_choice

                # New agent-evaluator path: when the legacy fields are empty,
                # read the chosen bucket (or numeric score) from
                # EvalLogger.output_str — stored as a Python dict literal like
                # "{'score': 0.0, 'choice': 'never'}". Uses the bulk-fetched
                # map built before the trace loop (no per-row query).
                if metric_entry.get("output") in (None, [], ""):
                    tpl = getattr(config, "eval_template", None)
                    tpl_output = (
                        (getattr(tpl, "config", None) or {}).get("output")
                        if tpl is not None
                        else None
                    )
                    log = output_str_map.get((trace.id, config.id))
                    if (
                        log
                        and log.output_str
                        and tpl_output
                        in (
                            EvalOutputType.CHOICES.value,
                            EvalOutputType.SCORE.value,
                        )
                    ):
                        try:
                            import ast as _ast_mod

                            parsed = _ast_mod.literal_eval(log.output_str)
                        except (ValueError, SyntaxError):
                            parsed = None
                        if isinstance(parsed, dict):
                            if tpl_output == EvalOutputType.CHOICES.value:
                                choice = parsed.get("choice")
                                if choice:
                                    metric_entry["output"] = [choice]
                                    metric_entry["output_type"] = (
                                        EvalOutputType.CHOICES.value
                                    )
                                    # Mirror as top-level `score` so the
                                    # drawer's `e?.score ?? e?.output ?? e?.value`
                                    # lookup hits a string and renders verbatim
                                    # — avoids a frontend renderer change.
                                    metric_entry["score"] = choice
                            elif tpl_output == EvalOutputType.SCORE.value:
                                score_val = parsed.get("score")
                                if isinstance(score_val, (int, float)):
                                    # output_str's score is 0–1; backend convention
                                    # for score evals is 0–100 (consistent with the
                                    # output_float * 100 branch above).
                                    metric_entry["output"] = round(
                                        float(score_val) * 100, 2
                                    )
                                    metric_entry["output_type"] = (
                                        EvalOutputType.SCORE.value
                                    )

                metrics[str(config.id)] = metric_entry
            if metrics:
                result["eval_outputs"] = metrics

            # Add annotation outputs — flatten onto the row for frontend grid compatibility
            if annotation_labels:
                annotation_outputs = {}
                for label in annotation_labels:
                    avg_value = getattr(trace, f"annotation_{label.id}", None)
                    if avg_value is not None:
                        result[str(label.id)] = avg_value
                        annotation_outputs[str(label.id)] = avg_value
                if annotation_outputs:
                    result["annotation_outputs"] = annotation_outputs

            # In list mode, strip heavy fields to keep the response lightweight.
            if not detail_mode:
                for key in self._VOICE_CALL_HEAVY_KEYS:
                    result.pop(key, None)

            results.append(result)

        return results

    @staticmethod
    def _build_annotation_subqueries(base_query, annotation_labels, organization):
        """
        Annotate *base_query* with aggregated annotation subqueries for every
        label in *annotation_labels*.

        Delegates to ``tracer.utils.annotations.build_annotation_subqueries``.
        """
        return _build_annotation_subqueries_impl(
            base_query, annotation_labels, organization
        )

    def get_eval_configs(self, project_id, base_query):
        eval_configs = CustomEvalConfig.objects.filter(
            _NOT_A_RESCORE_COPY,
            id__in=EvalLogger.objects.filter(
                trace_id__in=Trace.objects.filter(project_id=project_id).values("id")
            )
            .values("custom_eval_config_id")
            .distinct(),
            deleted=False,
        ).select_related("eval_template")

        for config in eval_configs:
            metric_subquery = (
                EvalLogger.objects.filter(
                    trace_id=OuterRef("id"),
                    custom_eval_config_id=config.id,
                    error=False,
                )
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
                )
                .values("float_score", "bool_score")[:1]
            )

            str_list_subquery = EvalLogger.objects.filter(
                trace_id=OuterRef("id"),
                custom_eval_config_id=config.id,
                output_str_list__isnull=False,
                error=False,
            ).values("output_str_list")[:1]

            base_query = base_query.annotate(
                **{
                    f"metric_{config.id}": Case(
                        When(
                            Exists(
                                EvalLogger.objects.filter(
                                    trace_id=OuterRef("id"),
                                    custom_eval_config_id=config.id,
                                    output_float__isnull=False,
                                )
                            ),
                            then=JSONObject(
                                score=Subquery(metric_subquery.values("float_score"))
                            ),
                        ),
                        When(
                            Exists(
                                EvalLogger.objects.filter(
                                    trace_id=OuterRef("id"),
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
                                    trace_id=OuterRef("id"),
                                    custom_eval_config_id=config.id,
                                    output_str_list__isnull=False,
                                )
                            ),
                            then=Subquery(str_list_subquery),
                        ),
                        default=None,
                        output_field=JSONField(),
                    ),
                    f"metric_type_{config.id}": Case(
                        When(
                            Exists(
                                EvalLogger.objects.filter(
                                    trace_id=OuterRef("id"),
                                    custom_eval_config_id=config.id,
                                    output_float__isnull=False,
                                )
                            ),
                            then=Value(EvalOutputType.SCORE),
                        ),
                        When(
                            Exists(
                                EvalLogger.objects.filter(
                                    trace_id=OuterRef("id"),
                                    custom_eval_config_id=config.id,
                                    output_bool__isnull=False,
                                )
                            ),
                            then=Value(EvalOutputType.PASS_FAIL),
                        ),
                        When(
                            Exists(
                                EvalLogger.objects.filter(
                                    trace_id=OuterRef("id"),
                                    custom_eval_config_id=config.id,
                                    output_str_list__isnull=False,
                                )
                            ),
                            then=Value(EvalOutputType.CHOICES),
                        ),
                        default=None,
                        output_field=JSONField(),
                    ),
                    f"metric_reason_{config.id}": Subquery(
                        metric_subquery.values("eval_explanation")
                    ),
                    f"error_{config.id}": Case(
                        When(
                            ~Exists(
                                EvalLogger.objects.filter(
                                    trace_id=OuterRef("id"),
                                    custom_eval_config_id=config.id,
                                    error=False,
                                )
                            )
                            & Exists(
                                EvalLogger.objects.filter(
                                    trace_id=OuterRef("id"),
                                    custom_eval_config_id=config.id,
                                    error=True,
                                )
                            ),
                            then=Value(True),
                        ),
                        default=Value(False),
                        output_field=BooleanField(),
                    ),
                }
            )
        return eval_configs, base_query

    @validated_request(request_serializer=TraceTagsUpdateSerializer)
    @action(detail=True, methods=["patch"], url_path="tags")
    def update_tags(self, request, *args, **kwargs):
        """Update tags for a trace."""
        # The docstring above is the published API description; keep it as is.
        # With FI_SAVED_TAGS_ENABLED off (the default) this is the Postgres-only
        # edit of a trace with a Postgres row. With it on, a trace that exists
        # only in ClickHouse can be tagged too. The PII-scrubbed tags are saved
        # to the Postgres row first, when there is one, and then to the
        # saved-tags table. A failed saved-tags write answers 500 and leaves the
        # Postgres edit in place.
        if not saved_tags_enabled():
            return self._update_tags_postgres_only(request, **kwargs)
        try:
            trace_id = kwargs.get("pk")
            tags = request.validated_data["tags"]
            trace = (
                self.get_queryset()
                .using("default")
                .select_related("project")
                .filter(id=trace_id)
                .first()
            )
            project = (
                trace.project
                if trace is not None
                else _collector_trace_project(request, trace_id)
            )
            if project is None:
                return self._gm.bad_request("Trace not found")
            entity_id = str(trace.id) if trace is not None else str(UUID(str(trace_id)))
            row: dict[str, Any] = {"project": project, "tags": tags}
            scrub_pii_in_trace_rows([row])
            tags = clamp_redacted_tag_items(row["tags"])
            if trace is not None:
                trace.tags = tags
                trace.save(update_fields=["tags", "updated_at"])
                mirror_traces_on_commit([trace.id])
            write_saved_tags(
                project_id=project.id,
                entity_type=ENTITY_TRACE,
                entity_id=entity_id,
                tags=tags,
                organization_id=project.organization_id,
                workspace_id=project.workspace_id,
                updated_by=getattr(request.user, "id", None),
            )
            return self._gm.success_response({"id": entity_id, "tags": tags})
        except SavedTagsError:
            logger.exception("Error saving trace tags")
            return self._gm.internal_server_error_response("Error updating tags")
        except (OperationalError, InterfaceError):
            raise
        except Exception as e:  # noqa: BLE001 - request boundary, logs the class only
            logger.error("trace_tags_update_failed", error_type=type(e).__name__)
            return self._gm.bad_request("Error updating tags")

    def _update_tags_postgres_only(self, request, **kwargs):
        """The trace tags edit while ``FI_SAVED_TAGS_ENABLED`` is off: the
        Postgres row and its ClickHouse copy, which the trace list reads tags
        from, with no saved-tags read or write."""
        try:
            trace_id = kwargs.get("pk")
            traces = self.get_queryset().using("default").select_related("project")
            trace = traces.get(id=trace_id)
            row = {"project": trace.project, "tags": request.validated_data["tags"]}
            scrub_pii_in_trace_rows([row])
            trace.tags = row["tags"]
            trace.save(update_fields=["tags", "updated_at"])
            mirror_traces_on_commit([trace.id])
            return self._gm.success_response({"id": str(trace.id), "tags": trace.tags})
        except Trace.DoesNotExist:
            return self._gm.bad_request("Trace not found")
        except (OperationalError, InterfaceError):
            raise
        except Exception as e:  # noqa: BLE001 - request boundary, logs the class only
            logger.error("trace_tags_update_failed", error_type=type(e).__name__)
            return self._gm.bad_request("Error updating tags")

    @validated_request(
        query_serializer=TraceBookmarkQuerySerializer,
        request_serializer=TraceBookmarkUpdateSerializer,
        responses={
            200: TraceBookmarkResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=True, methods=["patch"], url_path="bookmark")
    def bookmark(self, request, *args, **kwargs):
        """Star or unstar a trace for the whole project (PG overlay only)."""
        from django.db import transaction

        from tracer.models.trace import TraceOverlay
        from tracer.services.trace_tags import _read_trace_rows

        try:
            trace_id = str(UUID(str(kwargs.get("pk"))))
        except (TypeError, ValueError):
            return self._gm.not_found("Trace not found")
        project_id = str(request.validated_query_data["project_id"])
        bookmarked = request.validated_data["bookmarked"]
        if not _project_queryset_for_request(request).filter(id=project_id).exists():
            return self._gm.not_found("Trace not found")
        exists = self.get_queryset().filter(id=trace_id, project_id=project_id).exists()
        if not exists:
            try:
                exists = bool(
                    _read_trace_rows(
                        V2AnalyticsQueryService(),
                        trace_id=trace_id,
                        project_ids=[project_id],
                        projection="project_id",
                    )
                )
            except Exception as exc:
                if not is_clickhouse_api_read_unavailable_error(exc):
                    raise
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
        if not exists:
            return self._gm.not_found("Trace not found")
        with transaction.atomic():
            overlay, _ = TraceOverlay._base_manager.select_for_update().get_or_create(
                project_id=project_id,
                trace_id=trace_id,
                defaults={"bookmarked": bookmarked},
            )
            overlay.bookmarked = bookmarked
            overlay.deleted = False
            overlay.deleted_at = None
            overlay.save(
                update_fields=["bookmarked", "deleted", "deleted_at", "updated_at"]
            )
        return self._gm.success_response(
            {"id": trace_id, "project_id": project_id, "bookmarked": bookmarked}
        )

    @validated_request(responses={200: TracePropertiesResponseSerializer})
    @action(detail=False, methods=["get"], pagination_class=None)
    def get_properties(self, request, *args, **kwargs):
        """
        Fetch all properties for graphing.
        """
        try:
            properties = [
                "Count",
                "Percentile Empty",
                "Average",
                "Sum",
                "Standard Deviation",
                "P50",
                "P75",
                "P95",
            ]

            return self._gm.success_response(properties)

        except Exception as exc:
            logger.exception("trace_properties_failed", error_type=type(exc).__name__)
            return self._gm.bad_request("Trace properties could not be loaded")

    @validated_request(
        query_serializer=TraceEvalNamesQuerySerializer,
        responses={
            200: TraceEvalNamesResponseSerializer,
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    def get_eval_names(self, request, *args, **kwargs):
        """List matching evaluation options for an observe project."""
        project_id = None
        try:
            query = request.validated_query_data
            project_id = query["project_id"]
            project = _eval_catalog_projects(request).filter(id=project_id).first()

            if not project or project.trace_type != "observe":
                return self._gm.bad_request(
                    "Project id is required and project should be of type observe"
                )

            name = query.get("name")

            # ClickHouse dispatch: resolve which eval config IDs have data
            # Eval results live on CH25, while their physical table name is an
            # independent rollout choice. The V2 service keeps the CH25
            # connection and resolves the authoritative configured eval table.
            analytics = V2AnalyticsQueryService()
            # CH-only path. Legacy PG fallback removed: EvalLogger lives in
            # CH now and the PG `tracer_evallogger` table is destined for
            # deletion. If CH errors, propagate so the operator sees it.
            #
            # Resolve this project's configs from PG (project FK), then ask CH
            # which have EVER produced eval data via the candidate-id fast path.
            # window_days=None on purpose: the eval-name/metric picker must not
            # depend on 30-day recency — a historically-run eval must stay
            # listable. The custom_eval_config_id IN (…) scope hits the eval
            # table's leading sort key, so unbounded-in-time stays memory-safe
            # (no OOM) unlike the old trace-join discovery.
            project_configs = CustomEvalConfig.objects.filter(
                _NOT_A_RESCORE_COPY, project_id=project_id, deleted=False
            )
            if eval_id := query.get("eval_id"):
                project_configs = project_configs.filter(pk=eval_id)
            if eval_ref := query.get("eval_ref"):
                project_configs = project_configs.filter(
                    Q(pk=eval_ref) | Q(eval_template_id=eval_ref)
                )
            project_config_ids = [
                str(cid) for cid in project_configs.values_list("id", flat=True)
            ]
            eval_config_ids = (
                analytics.get_eval_config_ids_with_data_ch(
                    str(project_id),
                    candidate_config_ids=project_config_ids,
                    window_days=None,
                )
                if project_config_ids
                else []
            )

            # Config lookup always from PG (small config table)
            configs = (
                project_configs.filter(
                    id__in=eval_config_ids,
                    eval_template__config__output__in=EvalOutputType.values,
                )
                .select_related("eval_template")
                .values(
                    "name",
                    "id",
                    output_type=F("eval_template__config__output"),
                    choices=F("eval_template__choices"),
                )
                .distinct()
            )
            if name:
                configs = configs.filter(name__icontains=name)
            return self._gm.success_response(list(configs))

        except Exception as exc:
            if is_clickhouse_api_read_unavailable_error(exc):
                logger.warning(
                    "evaluation_name_picker_query_unavailable",
                    project_id=str(project_id or ""),
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Evaluation names are temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            logger.exception(
                "evaluation_name_picker_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Evaluation names could not be loaded",
                code="server_error",
            )

    @bounded_list_request(
        wall_ms=TRACE_LIST_WALL_DEADLINE_MS,
        resource="prototype_traces",
        unavailable_message="Trace data is temporarily unavailable. Please retry.",
    )
    @validated_request(
        read_post=True,
        query_serializer=TraceListTopicQuerySerializer,
        responses={
            200: TracePrototypeListResponseSerializer,
            400: ApiErrorResponseSerializer,
            422: PageDepthExceededErrorSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get", "post"])
    def list_traces(self, request, *args, **kwargs):
        """
        List traces filtered by project ID and project version ID with optimized queries.
        """
        try:
            topic_meta = apply_topic_filter(
                request, project_of_version, TRACE_LIST_MAX_IDS
            )
            query_params = request.validated_query_data
            project_version_id = str(query_params["project_version_id"])
            # Tenant gate via PG (org/workspace-scoped ProjectVersion).
            project_version = (
                _project_version_queryset_for_request(request)
                .filter(id=project_version_id)
                .first()
            )
            if not project_version:
                return self._gm.bad_request("Project version not found")

            # CH-only path post-migration. D-027: the previous PG fallback
            # body (Trace.objects.filter + 6 ObservationSpan Subquery
            # annotations for node_type / trace_name / span_attributes /
            # start_time / status + per-config EvalLogger metric pivot +
            # build_annotation_subqueries + 4-stage filter combinator +
            # Python pivot) was deleted. CH path lives in
            # _list_traces_clickhouse via the direct-write CH25 builder. Bind
            # the matching V2 service explicitly: routing configuration must
            # never send authoritative telemetry reads to the legacy cluster.
            analytics = V2AnalyticsQueryService()
            trace_page = self._list_traces_clickhouse(
                request,
                project_version_id,
                analytics,
                query_params,
                read_deadline=kwargs.get("read_deadline"),
            )
            return attach_topic_meta(trace_page, topic_meta)

        except UnsupportedFilterShapeError:
            return self._gm.bad_request("Trace filter configuration is invalid")
        except _TRAJECTORY_READ_ERRORS:
            raise  # 503 (Retry-After when retryable) from the global handler
        except Exception as exc:
            if is_skill_replay_overflow(exc):
                # A SKILL filter over more load keys than one exact replay
                # admits: a fixed size refusal, so retrying cannot help.
                logger.warning(
                    "trace_list_skill_replay_too_large",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    SKILL_LIST_TOO_LARGE_MESSAGE,
                    code="runtime_read_too_large",
                )
            if is_clickhouse_api_read_unavailable_error(exc):
                logger.warning(
                    "trace_list_query_unavailable",
                    project_version_id=str(
                        getattr(request, "validated_query_data", {}).get(
                            "project_version_id", ""
                        )
                    ),
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            logger.exception(
                "trace_list_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Trace data could not be loaded",
                code="server_error",
            )

    @read_data_post
    @bounded_graph_action_request(resource="trace_graph")
    @validated_request(
        query_serializer=ObserveGraphDataQuerySerializer,
        request_serializer=TraceGraphDataRequestSerializer,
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
            workspace_id = getattr(getattr(request, "workspace", None), "id", None)
            if workspace_id is None:
                # Exact graph snapshots are kept per workspace. A read with no
                # workspace is answered on this request and schedules none.
                refresh = False
            project_id = str(body["project_id"])
            with graph_action_postgres_budget(deadline):
                project = (
                    _project_queryset_for_request(self.request)
                    .filter(id=project_id)
                    .first()
                )

            if not project_id or not project or project.trace_type != "observe":
                return finish(
                    self._gm.bad_request(
                        "Project id is required and project should be of type observe"
                    )
                )
            # The metric helpers schedule an exact refresh only under an
            # organization, so a read with no workspace hands them none.
            snapshot_organization_id = None
            if workspace_id is not None and getattr(project, "organization_id", None):
                snapshot_organization_id = str(project.organization_id)

            # Get parameters
            filters = bind_request_my_annotations_principal(
                request,
                body["filters"],
            )
            filters = graph_execution_filters(filters)
            # A list opened from a topic holds the topic's traces: so does the
            # chart over it. Only ``topic`` names one, never a filter.
            if holds_topic(filters):
                return finish(self._gm.bad_request("Filter column is not valid"))
            if body.get("topic"):
                with graph_action_postgres_budget(deadline):
                    filters += chart_topic_filters(request, project_id, body["topic"])
            observe_type = body.get("observe_type", "trace")
            evidence_filters = filters
            if observe_type == "voice":
                # A voice call is a trace whose canonical root is a
                # conversation span. Apply the voice list's own private root
                # leaf so the chart counts the list's population.
                filters = [*filters, VOICE_CALL_ROOT_FILTER]
                voice_sim_filter = resolve_simulation_filter(
                    body.get("simulation_filter"),
                    remove_simulation_calls=body.get("remove_simulation_calls"),
                    default=SIMULATION_FILTER_INCLUDE,
                )
                if voice_sim_filter == SIMULATION_FILTER_EXCLUDE:
                    filters.append(VOICE_CALL_SIMULATOR_EXCLUSION_FILTER)
                elif voice_sim_filter == SIMULATION_FILTER_ONLY:
                    filters.append(VOICE_CALL_SIMULATOR_ONLY_FILTER)
            else:
                trace_sim_filter = resolve_simulation_filter(
                    body.get("simulation_filter"),
                    default=SIMULATION_FILTER_EXCLUDE,
                )
                if trace_sim_filter == SIMULATION_FILTER_EXCLUDE:
                    filters = [*filters, TRACE_SIMULATION_EXCLUSION_FILTER]
                elif trace_sim_filter == SIMULATION_FILTER_ONLY:
                    filters = [*filters, TRACE_SIMULATION_ONLY_FILTER]
            interval = body["interval"]
            req_data_config = body["req_data_config"]
            try:
                validate_property_graph_namespace(
                    req_data_config.get("property_id"),
                    expected_definition_source="traces",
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
                    UUID(str(metric_id or ""))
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
            # (root_span_qs / all_span_qs Subquery annotations over Trace
            # + per-config metric pivot + Score subqueries for annotations
            # + 4-stage filter combinator + dispatch into
            # get_eval_graph_data / get_annotation_graph_data /
            # get_system_metric_data with PG trace_ids_queryset) was
            # deleted. CH path lives in the three fetch_*_graph_ch helpers.
            # If neither TIME_SERIES (SYSTEM_METRIC) / EVAL_METRICS (EVAL)
            # / ANNOTATION_GRAPH (ANNOTATION) is routed to CH, that's a
            # config error — surface it as a 400.
            # Graph telemetry is direct-write CH25 data. Bind explicitly to the
            # pooled V2 client; the legacy CH connection and PostgreSQL span /
            # trace models are never a fallback for this endpoint.
            analytics = V2AnalyticsQueryService()
            try:
                if body.get("split_by") == "skill_version":
                    from tracer.services.clickhouse.skill_graph import (
                        fetch_skill_version_graph,
                    )

                    graph = fetch_skill_version_graph(
                        analytics=analytics,
                        project_id=project_id,
                        filters=filters,
                        interval=interval,
                        metric_id=metric_id,
                        refresh=refresh,
                        organization_id=str(project.organization_id),
                        workspace_id=str(workspace_id) if workspace_id else None,
                        timeout_ms=graph_action_remaining_ms(deadline),
                    )
                elif metric_type == "SYSTEM_METRIC":
                    graph = fetch_system_metric_graph_ch(
                        analytics=analytics,
                        project_id=project_id,
                        filters=filters,
                        interval=interval,
                        metric_id=metric_id,
                        observe_type="trace",
                        refresh=refresh,
                        organization_id=snapshot_organization_id,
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
                        observe_type="trace",
                        refresh=refresh,
                        organization_id=snapshot_organization_id,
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
                        observe_type="trace",
                        refresh=refresh,
                        organization_id=snapshot_organization_id,
                        workspace_id=str(workspace_id) if workspace_id else None,
                        timeout_ms=graph_action_remaining_ms(deadline),
                    )
                graph.update(
                    graph_query_evidence(
                        project_id=project_id,
                        observe_type=observe_type,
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
                    "trace_graph_query_unavailable",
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
                "trace_graph_action_deadline_exceeded",
                project_id=str(
                    getattr(request, "validated_data", {}).get("project_id", "")
                ),
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Graph data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except TopicTooLarge as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, exc.message, code=exc.code
            )
        except AnnotationLabelNotAvailableError:
            return self._gm.bad_request(
                "Annotation label is not available for this project"
            )
        except UnsupportedFilterShapeError:
            return self._gm.bad_request("Graph filter configuration is invalid")
        except FilterPrincipalContextError as exc:
            return self._gm.bad_request(str(exc))
        except _TRAJECTORY_READ_ERRORS:
            raise  # 503 (Retry-After when retryable) from the global handler
        except Exception as exc:
            logger.exception(
                "trace_graph_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Graph data could not be loaded",
                code="server_error",
            )

    @action(detail=False, methods=["post"])
    def bulk_create(self, request, *args, **kwargs):
        try:
            traces_data = self.request.data.get("traces", [])
            # One scoped queryset of each kind serves every trace of the request.
            projects = _project_queryset_for_request(request)
            versions = _project_version_queryset_for_request(request)
            sessions = _trace_session_queryset_for_request(request)
            for trace in traces_data:
                project = projects.filter(id=trace.get("project")).first()
                if not project:
                    raise ValueError("Project not found")

                project_version = None
                project_version_id = trace.get("project_version")
                if project_version_id:
                    project_version = versions.filter(id=project_version_id).first()
                    if not project_version or project_version.project_id != project.id:
                        raise ValueError("Project version not found")

                session = None
                session_id = trace.get("session")
                if session_id:
                    session = sessions.filter(id=session_id).first()
                    if not session or session.project_id != project.id:
                        raise ValueError("Session not found")

                trace["project"] = project
                trace["project_version"] = project_version
                trace["session"] = session
                # A ``<relation>_id`` key may name the caller's own row; it is
                # looked up in the request organization and the trace's project.
                relation_error = _relation_id_key_error(
                    Trace,
                    trace,
                    {
                        "project": project,
                        "project_version": project_version,
                        "session": session,
                    },
                    {
                        "project_version": versions.filter(project=project),
                        "session": sessions.filter(project=project),
                    },
                )
                if relation_error:
                    raise ValueError(relation_error)
            scrub_pii_in_trace_rows(traces_data)
            traces = [Trace(**trace) for trace in traces_data]
            with transaction.atomic(using="default"):
                # Write access is read again under the caller's membership
                # rows, so the traces commit only while the caller can write.
                if not write_access_under_lock(request):
                    return self._gm.forbidden_response(
                        "Workspace access is not permitted"
                    )
                added_traces = Trace.objects.bulk_create(traces)
                mirror_traces_on_commit([trace.id for trace in added_traces])
            traceIds = [trace.id for trace in added_traces]

            return self._gm.success_response({"Trace IDs": traceIds})
        except (OperationalError, InterfaceError):
            raise
        except Exception as e:  # noqa: BLE001 - request boundary, logs the class only
            logger.error("bulk_trace_create_failed", error_type=type(e).__name__)
            return self._gm.bad_request(
                f"Error creating bulk traces: {get_error_message('ERROR_CREATING_TRACES')}"
            )

    @read_data_post
    @action(detail=False, methods=["post"])
    def compare_traces(self, request, *args, **kwargs):
        """
        Compare traces across project versions with optimized queries.
        """
        # CH25-TODO: this endpoint has no CH dispatch. It does:
        #   1. Trace.objects + per-trace ObservationSpan Subquery to
        #      derive node_type / avg_latency / avg_cost (the per-trace
        #      part could be lifted to reader.per_trace_aggregate / the
        #      per-trace rollup, but it's an ORM subquery, not a Python
        #      walk).
        #   2. EvalLogger pivot via .annotate(Round/Avg/Case/JSONObject)
        #      that produces per-config float/bool/str_list rows — pure
        #      PG EvalLogger reads.
        #   3. get_observation_spans() helper
        #      (observation_span.py:get_observation_spans), which is
        #      documented KEEP-PG: it walks the orphaned-span tree and
        #      constructs dummy parents, a schema-coupled pattern that
        #      CHSpanReader doesn't expose.
        # Migrating cleanly needs (a) a CH cross-version comparison
        # reader (eval pivots across project_versions in one query) and
        # (b) the orphaned-span tree builder lifted to CH. Until both
        # exist, or compare_traces is retired in favor of the per-trace
        # CH retrieve path, this stays PG.
        try:
            project_version_ids = self.request.data.get("project_version_ids", [])
            index = self.request.data.get("index", 0)

            if not project_version_ids:
                return self._gm.success_response(
                    {"trace_comparison": {}, "total_traces": 0, "index": 0}
                )

            # First verify all project versions are visible in this workspace.
            existing_versions = _project_version_queryset_for_request(request).filter(
                id__in=project_version_ids
            )
            existing_ids = {str(v.id) for v in existing_versions}
            requested_ids = [
                str(project_version_id) for project_version_id in project_version_ids
            ]
            if len(existing_ids) != len(requested_ids):
                missing_ids = set(requested_ids) - existing_ids
                return self._gm.success_response(
                    {
                        "trace_comparison": {},
                        "total_traces": 0,
                        "index": 0,
                        "message": f"Some project versions not found: {', '.join(missing_ids)}",
                    }
                )
            project_version_ids = requested_ids

            # Get all traces for the project versions in a single query
            traces = (
                Trace.objects.filter(project_version_id__in=project_version_ids)
                .select_related("project_version")
                .annotate(
                    node_type=Subquery(
                        ObservationSpan.objects.filter(
                            trace_id=OuterRef("id"), parent_span_id__isnull=True
                        ).values("observation_type")[:1]
                    ),
                    avg_latency=Subquery(
                        ObservationSpan.objects.filter(
                            trace_id=OuterRef("id"), parent_span_id__isnull=True
                        ).values("latency_ms")[:1]
                    ),
                    avg_cost=Subquery(
                        ObservationSpan.objects.filter(trace_id=OuterRef("id"))
                        .exclude(total_tokens__isnull=True)
                        .values("trace_id")
                        .annotate(avg=Avg("total_tokens"))
                        .values("avg")[:1]
                    ),
                )
            )

            # Group traces by input
            input_grouped_traces: dict[str, dict[str, Any]] = {}
            for trace in traces:
                if str(trace.input) not in input_grouped_traces:
                    input_grouped_traces[str(trace.input)] = {}
                input_grouped_traces[str(trace.input)][
                    str(trace.project_version_id)
                ] = trace

            # Get eval metrics in a single query
            eval_metrics = (
                EvalLogger.objects.filter(
                    trace_id__in=Trace.objects.filter(
                        project_version_id__in=project_version_ids
                    ).values("id")
                )
                .values(
                    "trace_id",
                    "custom_eval_config_id",
                    "custom_eval_config__name",
                    "custom_eval_config__eval_template__choices",
                    "custom_eval_config__eval_template__config",
                )
                .annotate(
                    avg_float_score=Round(Avg("output_float") * 100, 2),
                    bool_pass_rate=Round(
                        Avg(
                            Case(
                                When(output_bool=True, then=100),
                                When(output_bool=False, then=0),
                                default=None,
                                output_field=models.FloatField(),
                            )
                        ),
                        2,
                    ),
                    str_list_values=ArrayAgg("output_str_list", distinct=True),
                    str_list_score=JSONObject(
                        **{
                            f"{value}": JSONObject(
                                score=Round(
                                    Avg(
                                        Case(
                                            When(
                                                output_str_list__contains=[value],
                                                then=100,
                                            ),
                                            default=0,
                                            output_field=FloatField(),
                                        )
                                    ),
                                    2,
                                )
                            )
                            for value in {
                                element
                                for sublist in EvalLogger.objects.filter(
                                    trace_id__in=Trace.objects.filter(
                                        project_version_id__in=project_version_ids
                                    ).values("id"),
                                    output_str_list__isnull=False,
                                )
                                .values_list("output_str_list", flat=True)
                                .distinct()
                                for element in sublist
                            }
                        }
                    ),
                    total_evaluations=models.Count("id"),
                    error_count=models.Count(
                        Case(
                            When(Q(output_str="ERROR") | Q(error=True), then=1),
                            output_field=models.IntegerField(),
                        )
                    ),
                )
            )

            total_eval_configs = {}
            # Convert eval metrics to nested dictionary
            eval_metrics_by_trace: dict[Any, Any] = {}
            for metric in eval_metrics:
                trace_id = str(metric["trace_id"])
                if trace_id not in eval_metrics_by_trace:
                    eval_metrics_by_trace[trace_id] = {}

                choices = (
                    metric["custom_eval_config__eval_template__choices"]
                    if metric["custom_eval_config__eval_template__choices"]
                    else None
                )
                eval_template_output_type = (
                    metric["custom_eval_config__eval_template__config"].get(
                        "output", "score"
                    )
                    if metric["custom_eval_config__eval_template__config"]
                    else "score"
                )

                if (
                    choices
                    and eval_template_output_type == EvalOutputType.CHOICES.value
                ):
                    for choice in choices:
                        if choice in metric["str_list_score"]:
                            score = metric["str_list_score"][choice]["score"]
                            eval_metrics_by_trace[trace_id][
                                str(metric["custom_eval_config_id"]) + "**" + choice
                            ] = {
                                "score": score,
                                "name": metric["custom_eval_config__name"]
                                + " - "
                                + choice,
                            }
                            if (
                                str(metric["custom_eval_config_id"]) + "**" + choice
                                not in total_eval_configs
                            ):
                                total_eval_configs[
                                    str(metric["custom_eval_config_id"]) + "**" + choice
                                ] = metric["custom_eval_config__name"] + " - " + choice
                else:
                    score = (
                        metric["avg_float_score"]
                        if metric["avg_float_score"] is not None
                        else metric["bool_pass_rate"]
                    )
                    eval_metrics_by_trace[trace_id][
                        str(metric["custom_eval_config_id"])
                    ] = {"score": score, "name": metric["custom_eval_config__name"]}
                    if str(metric["custom_eval_config_id"]) not in total_eval_configs:
                        total_eval_configs[str(metric["custom_eval_config_id"])] = (
                            metric["custom_eval_config__name"]
                        )

            # Create trace comparisons
            trace_comparisons = []
            for _input_value, traces_by_version in input_grouped_traces.items():
                # Only include inputs that have traces for all requested project versions
                if all(
                    str(version_id) in traces_by_version
                    for version_id in project_version_ids
                ):
                    comparison_obj = {}
                    for project_version_id in project_version_ids:
                        trace = traces_by_version[str(project_version_id)]
                        trace_data = TraceSerializer(trace).data

                        # Add project version name
                        trace_data["project_version_name"] = trace.project_version.name

                        # Add eval metrics
                        trace_data["evals_metrics"] = eval_metrics_by_trace.get(
                            str(trace.id), {}
                        )

                        # Add system metrics
                        trace_data["system_metrics"] = {
                            "avg_latency_ms": trace.avg_latency or 0,
                            "avg_cost": trace.avg_cost or 0,
                        }

                        # Add node type
                        trace_data["node_type"] = trace.node_type or "chain"

                        # Add observation spans
                        trace_data["observation_spans"] = get_observation_spans(
                            {
                                "project_id": trace_data["project"],
                                "project_version_id": trace_data["project_version"],
                                "trace_id": trace_data["id"],
                            }
                        )

                        comparison_obj[str(project_version_id)] = trace_data

                    trace_comparisons.append(comparison_obj)

            if len(trace_comparisons) <= index:
                index = 0

            comparison = {} if len(trace_comparisons) == 0 else trace_comparisons[index]
            # Each trace of the comparison served is served as the trace row
            # list serves a row: in strict mode, with no URL at all, where its
            # trace is linked, by any span of it, to a simulation call whose
            # run keeps no recordings, its spans and eval metrics included.
            self._withhold_trace_rows(request, list(comparison.values()))
            # A comparison is a generic read, as the trace row list is: its
            # trace headers and every span entry under them are served with
            # no attachment reference.
            compared_rows = list(comparison.values())
            _serve_trace_rows_without_attachments(compared_rows)
            for row in compared_rows:
                _serve_span_tree_without_attachments(row.get("observation_spans"))

            response = {
                "trace_comparison": comparison,
                "total_traces": len(trace_comparisons),
                "index": index,
                "total_eval_configs": total_eval_configs,
            }

            return self._gm.success_response(response)

        except TraceRowRecordingsUnavailable:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace comparison is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as e:
            logger.exception(f"Error in comparing the traces: {str(e)}")

            return self._gm.bad_request(
                f"Error comparing traces: {get_error_message('ERROR_COMPARING_TRACES')}"
            )

    @validated_request(
        read_post=True,
        query_serializer=TraceIndexQuerySerializer,
        responses={200: TraceNavigationResponseSerializer},
    )
    @action(detail=False, methods=["get", "post"])
    def get_trace_id_by_index(self, request, *args, **kwargs):
        """
        Get the previous and next trace id by index using efficient database queries.
        """
        # CH25-TODO: PG-only prev/next navigation for experiment traces
        # (project_version-scoped). Needs the same eval/annotation
        # filter pivot the CH TraceListQueryBuilder produces plus a
        # "by-start_time prev/next" step.
        #
        # Wave-3 partial coverage (commit 93c5c415f): the reader exposes
        # `prev_next_trace_by_start_time(*, project_id, trace_id,
        # project_version_id=None)` which does an unfiltered walk and
        # returns (prev_trace_id, next_trace_id) — the correct return
        # shape. It does NOT accept the eval/annotation/span-attribute
        # filters this endpoint applies (FilterEngine pivots +
        # _build_annotation_subqueries) before walking. The frontend
        # always sends `filters` (verified in
        # components/traceDetailDrawer/trace-detail-drawer.jsx) so a
        # drop-in swap would silently change the navigation set under
        # any non-empty filter. Staying PG-only.
        #
        # Reader-gap proposal:
        #   prev_next_trace_by_start_time_with_filters(*, project_id,
        #       trace_id, project_version_id=None, filters=None)
        #       -> tuple[Optional[str], Optional[str]]
        # where `filters` accepts the TraceListQueryBuilder filter
        # shape (system metrics + eval pivots + annotation joins + span
        # attributes). On filters=None / [] it would degrade to the
        # existing `prev_next_trace_by_start_time`.
        try:
            query = request.validated_query_data
            trace_id = str(query["trace_id"])
            project_version_id = str(query["project_version_id"])
            project_version = (
                _project_version_queryset_for_request(request)
                .filter(id=project_version_id)
                .first()
            )
            if not project_version:
                raise Exception("Project version not found")  # noqa: B904

            # Base query with annotations
            base_query = Trace.objects.filter(
                project=project_version.project,
                project_version=project_version,
            ).annotate(
                node_type=Subquery(
                    ObservationSpan.objects.filter(trace_id=OuterRef("id")).values(
                        "observation_type"
                    )[:1]
                ),
                trace_id=F("id"),
                trace_name=Subquery(
                    ObservationSpan.objects.filter(
                        trace_id=OuterRef("id"), parent_span_id__isnull=True
                    ).values("name")[:1]
                ),
                # Fetch span_attributes from root span (fallback to eval_attributes for old data)
                span_attributes=Subquery(
                    ObservationSpan.objects.filter(
                        trace_id=OuterRef("id"), parent_span_id__isnull=True
                    )
                    .annotate(_attrs=Coalesce("span_attributes", "eval_attributes"))
                    .values("_attrs")[:1]
                ),
                start_time=Coalesce(
                    Subquery(
                        ObservationSpan.objects.filter(
                            trace_id=OuterRef("id"), parent_span_id__isnull=True
                        )
                        .order_by("start_time")
                        .values("start_time")[:1]
                    ),
                    "created_at",
                ),
            )

            # Get all eval configs from the project version
            eval_configs = CustomEvalConfig.objects.filter(
                _NOT_A_RESCORE_COPY,
                id__in=EvalLogger.objects.filter(
                    trace_id__in=Trace.objects.filter(
                        project_version_id=project_version_id
                    ).values("id")
                )
                .values("custom_eval_config_id")
                .distinct(),
                deleted=False,
            ).select_related("eval_template")

            # Add annotations for each eval metric dynamically
            for config in eval_configs:
                choices = (
                    config.eval_template.choices
                    if config.eval_template.choices
                    else None
                )

                metric_subquery = (
                    EvalLogger.objects.filter(
                        trace_id=OuterRef("id"), custom_eval_config_id=config.id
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
                                        trace_id=OuterRef("id"),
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
                                        trace_id=OuterRef("id"),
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
                                        trace_id=OuterRef("id"),
                                        custom_eval_config_id=config.id,
                                        output_str_list__isnull=False,
                                    )
                                ),
                                then=Subquery(metric_subquery.values("str_list_score")),
                            ),
                            default=JSONObject(
                                score=Value(0.0, output_field=FloatField())
                            ),
                            output_field=JSONField(),
                        )
                    }
                )
            # Add Root Span Annotations
            annotation_labels = get_annotation_labels_for_project(
                project_version.project.id
            )
            # The organization authentication resolved, not the legacy
            # User.organization FK; without one, no annotation is joined.
            base_query = self._build_annotation_subqueries(
                base_query, annotation_labels, getattr(request, "organization", None)
            )

            # Apply filters from request
            filters = query["filters"]
            if filters:
                system_filter_conditions = (
                    FilterEngine.get_filter_conditions_for_system_metrics(filters)
                )
                if system_filter_conditions:
                    base_query = base_query.filter(system_filter_conditions)

                # Separate annotation filters from eval filters
                def _get_col_type(f):
                    fc = f.get("filter_config", {})
                    return fc.get("col_type", f.get("col_type", ""))

                annotation_col_types = {"ANNOTATION"}
                annotation_column_ids = {"my_annotations", "annotator"}
                non_annotation_filters = [
                    f
                    for f in filters
                    if _get_col_type(f) not in annotation_col_types
                    and f.get("column_id") not in annotation_column_ids
                ]

                eval_filter_conditions = (
                    FilterEngine.get_filter_conditions_for_non_system_metrics(
                        non_annotation_filters
                    )
                )
                if eval_filter_conditions:
                    base_query = base_query.filter(eval_filter_conditions)

                # Apply annotation filters (score, annotator, my_annotations)
                annotation_filter_conditions, extra_annotations = (
                    FilterEngine.get_filter_conditions_for_voice_call_annotations(
                        filters, user_id=request.user.id
                    )
                )
                if extra_annotations:
                    base_query = base_query.annotate(**extra_annotations)
                if annotation_filter_conditions:
                    base_query = base_query.filter(annotation_filter_conditions)

                # Get span attribute filters
                span_attribute_conditions = (
                    FilterEngine.get_filter_conditions_for_span_attributes(filters)
                )
                if span_attribute_conditions:
                    base_query = base_query.filter(span_attribute_conditions)

            base_query = base_query.order_by("-start_time", "-id")

            current_trace = base_query.filter(id=trace_id).values("start_time").first()
            if not current_trace:
                raise Exception("Trace not found in the list")

            previous_trace = None
            next_trace = None

            if current_trace["start_time"] is not None:
                previous_trace = (
                    base_query.filter(start_time__lt=current_trace["start_time"])
                    .order_by("-start_time")
                    .values_list("id", flat=True)
                    .first()
                )

                next_trace = (
                    base_query.filter(start_time__gt=current_trace["start_time"])
                    .order_by("start_time")
                    .values_list("id", flat=True)
                    .first()
                )

            response = {
                "next_trace_id": str(previous_trace) if previous_trace else None,
                "previous_trace_id": str(next_trace) if next_trace else None,
            }

            return self._gm.success_response(response)

        except Exception as exc:
            logger.exception("trace_navigation_failed", error_type=type(exc).__name__)
            return self._gm.bad_request("Trace navigation could not be loaded")

    @bounded_list_request(
        wall_ms=TRACE_LIST_WALL_DEADLINE_MS,
        resource="observe_traces",
        unavailable_message="Trace data is temporarily unavailable. Please retry.",
    )
    @validated_request(
        read_post=True,
        query_serializer=TraceObserveListTopicQuerySerializer,
        responses={
            200: TraceObserveListResponseSerializer,
            **ERROR_RESPONSES,
            422: PageDepthExceededErrorSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get", "post"], pagination_class=None)
    def list_traces_of_session(self, request, *args, **kwargs):
        """
        List traces filtered by project ID with optimized queries.
        """
        try:
            topic_meta = apply_topic_filter(
                request, project_of_query, TRACE_LIST_MAX_IDS
            )
            export = kwargs.get("export", False) if kwargs else False
            # CH-only path doesn't honor export=True (no unbounded-walk
            # surface in TraceListQueryBuilder yet). Fail loud rather
            # than serve a silently truncated CSV. Tracked as a
            # follow-up: move the export to a Temporal job that streams
            # unbounded rows from CH.
            if export:
                return self._gm.bad_request(
                    "Non-voice trace export beyond the first page is not "
                    "supported by the CH-only path post-migration. The "
                    "legacy PG export skipped pagination; the CH path "
                    "always paginates. Follow-up: a Temporal-driven "
                    "unbounded-walk export against CH."
                )

            validated_data = dict(request.validated_query_data)
            if kwargs.get("bounded_export"):
                validated_data.update(
                    page_number=0,
                    page_size=BOUNDED_EXPORT_PAGE_SIZE,
                    cursor_mode=False,
                )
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

            # Org-scoped mode: when no project_id is supplied the caller wants
            # traces from every project in the org (e.g. the cross-project
            # user detail page at /dashboard/users/:userId).
            org_scope = not project_id
            if org_scope:
                org_project_ids = list(
                    _project_queryset_for_request(request)
                    .filter(
                        trace_type__in=("observe", "experiment"),
                    )
                    .values_list("id", flat=True)
                )
                # No visible observe/experiment project is an exact empty
                # scope. An empty list would fall back to the single-project
                # predicate and bind ``project_id=None`` in ClickHouse.
                if not org_project_ids:
                    return attach_topic_meta(
                        self._gm.success_response(
                            {
                                "metadata": {"total_rows": 0},
                                "table": [],
                                "config": get_default_trace_config(),
                            }
                        ),
                        topic_meta,
                    )
            else:
                project = (
                    _project_queryset_for_request(request).filter(id=project_id).first()
                )
                if not project or project.trace_type not in ("observe", "experiment"):
                    return self._gm.bad_request(
                        "Project should be of type observe or experiment"
                    )
                org_project_ids = None

            # CH-only path post-migration. D-027: the previous PG fallback
            # body (Trace.objects + _root_span_qs / _all_span_qs /
            # _end_user_span_qs Subquery annotations + per-config EvalLogger
            # metric pivot + build_annotation_subqueries + 4-stage filter
            # combinator + Python pivot) was deleted. CH path lives in
            # _list_traces_of_session_clickhouse via the direct-write CH25
            # builder. Routing flags are intentionally not consulted for this
            # authoritative telemetry path. (NOTE: the legacy PG path supported
            # export=True by skipping pagination; the CH path always
            # paginates. Export of traces-of-session beyond the first page
            # is unsupported post-migration — feature parity tracked as a
            # follow-up if needed.)
            analytics = V2AnalyticsQueryService()
            trace_page = self._list_traces_of_session_clickhouse(
                request,
                project_id,
                validated_data,
                analytics,
                org_project_ids=org_project_ids,
                org=org,
                read_deadline=kwargs.get("read_deadline"),
                bounded_export=bool(kwargs.get("bounded_export")),
            )
            return attach_topic_meta(trace_page, topic_meta)

        except ListCursorError as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, str(exc), code=exc.code
            )
        except UnsupportedFilterShapeError:
            return self._gm.bad_request("Trace filter configuration is invalid")
        except FilterPrincipalContextError as exc:
            return self._gm.bad_request(str(exc))
        except _TRAJECTORY_READ_ERRORS:
            raise  # 503 (Retry-After when retryable) from the global handler
        except Exception as exc:
            if is_skill_replay_overflow(exc):
                # A SKILL filter over more load keys than one exact replay
                # admits: a fixed size refusal, so retrying cannot help.
                logger.warning(
                    "observe_trace_list_skill_replay_too_large",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    SKILL_LIST_TOO_LARGE_MESSAGE,
                    code="runtime_read_too_large",
                )
            if is_clickhouse_api_read_unavailable_error(exc):
                logger.warning(
                    "observe_trace_list_query_unavailable",
                    project_id=str(
                        getattr(request, "validated_query_data", {}).get(
                            "project_id", ""
                        )
                    ),
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            logger.exception(
                "observe_trace_list_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Trace data could not be loaded",
                code="server_error",
            )

    @bounded_list_request(
        wall_ms=TRACE_LIST_WALL_DEADLINE_MS,
        resource="voice_calls",
        unavailable_message=(
            "Voice call data is temporarily unavailable. Please retry."
        ),
    )
    @validated_request(
        read_post=True,
        query_serializer=TraceVoiceCallListTopicQuerySerializer,
        responses={
            200: TraceVoiceCallListResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            422: PageDepthExceededErrorSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get", "post"], pagination_class=None)
    def list_voice_calls(self, request, *args, **kwargs):
        """
        List voice/conversation traces for a project in an optimized way and
        return a response similar to the provided call object schema.

        Query params:
        - project_id (required)
        - page (1-based, optional, default 1)
        - page_size (optional, default 30)
        - topic (optional): ``<lens>:<topic id>`` narrows the list to the
          topic's calls, as on the trace list, and names it back in
          ``metadata.topic_filter``
        """
        project_id = ""
        try:
            # A topic narrows the calls to its own (its newest calls' ids).
            topic_meta = apply_topic_filter(request, project_of_query)
            validated_data = getattr(request, "validated_query_data", None)
            if not validated_data:
                # Direct unit calls unwrap ``validated_request``. Keep those
                # calls validated by the same serializer without double-validating
                # normal HTTP requests.
                serializer = TraceVoiceCallListQuerySerializer(
                    data=request.query_params
                )
                if not serializer.is_valid():
                    return self._gm.bad_request(serializer.errors)
                validated_data = serializer.validated_data
            validated_data = dict(validated_data)
            bounded_export = bool(kwargs.get("bounded_export"))
            if bounded_export:
                # A synchronous CSV is one explicitly classified page. Opting
                # into a bounded partial lets the terminal CSV marker disclose
                # an unfinished selector instead of walking the retained set.
                validated_data.update(
                    page=1,
                    page_size=BOUNDED_EXPORT_PAGE_SIZE,
                    cursor_mode=False,
                    allow_sampled=True,
                )
            validated_data["filters"] = bind_request_my_annotations_principal(
                request,
                validated_data.get("filters", []),
            )
            project_id = str(validated_data["project_id"])
            remove_simulation_calls = validated_data.get(
                "remove_simulation_calls", False
            )

            # Validate project exists within the explicit request scope
            project = (
                request_project_queryset(
                    request, organization=getattr(request, "organization", None)
                )
                .filter(id=project_id)
                .first()
            )
            if project is None:
                raise Project.DoesNotExist

            # CH-only path post-migration. D-027: the previous PG fallback
            # body (Trace.objects + has_conversation_root Exists +
            # span_attributes Subquery from root_span_qs + per-config
            # EvalLogger metric pivot via self.get_eval_configs +
            # build_annotation_subqueries + 5-stage filter combinator +
            # ExtendedPageNumberPagination + populate_call_logs_result on
            # the PG queryset) was deleted. CH path lives in
            # _list_voice_calls_clickhouse via VoiceCallListQueryBuilder.
            # Per-query routing gate was removed in the CH25 close-out — CH
            # is the single source of truth; CH failures propagate.
            analytics = V2AnalyticsQueryService()
            calls = self._list_voice_calls_clickhouse(
                request,
                project_id,
                validated_data,
                remove_simulation_calls,
                analytics,
                include_export_fields=bounded_export,
                read_deadline=kwargs.get("read_deadline"),
            )
            return attach_topic_meta(calls, topic_meta)

        except ListCursorError as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, str(exc), code=exc.code
            )
        except NotFound:
            raise
        except Project.DoesNotExist:
            return self._gm.bad_request("Project not found")
        except UnsupportedFilterShapeError:
            return self._gm.bad_request("Voice call filter configuration is invalid")
        except FilterPrincipalContextError as exc:
            return self._gm.bad_request(str(exc))
        except _TRAJECTORY_READ_ERRORS:
            raise  # 503 (Retry-After when retryable) from the global handler
        except Exception as exc:
            if is_skill_replay_overflow(exc):
                # The same fixed size refusal as on the trace lists.
                logger.warning(
                    "voice_call_list_skill_replay_too_large",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    SKILL_LIST_TOO_LARGE_MESSAGE,
                    code="runtime_read_too_large",
                )
            if is_read_budget_error(exc) or is_clickhouse_query_error(exc):
                logger.warning(
                    "voice_call_list_query_unavailable",
                    project_id=str(project_id),
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Voice call data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            logger.exception(
                "voice_call_list_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Voice call data could not be loaded",
                code="server_error",
            )

    # ------------------------------------------------------------------
    # Voice call detail — returns heavy fields for a single call
    # ------------------------------------------------------------------

    # Observation type → system metric key mapping for latency aggregation
    _SPAN_TYPE_TO_METRIC = {
        "stt": "transcriber",
        "llm": "model",
        "tts": "voice",
    }

    def _compute_voice_system_metrics(self, spans) -> dict:
        """Aggregate child span latencies into system metrics by observation type."""
        metrics: dict[str, int] = {}
        for span in spans:
            metric_key = self._SPAN_TYPE_TO_METRIC.get(span.observation_type)
            if metric_key and span.latency_ms:
                metrics[metric_key] = metrics.get(metric_key, 0) + span.latency_ms
        if not metrics:
            return {}
        return {"system_metrics": metrics}

    def _compute_voice_system_metrics_from_ch(self, child_rows: list) -> dict:
        """Aggregate child span latencies from ClickHouse rows."""
        metrics: dict[str, int] = {}
        for child in child_rows:
            metric_key = self._SPAN_TYPE_TO_METRIC.get(child.get("observation_type"))
            latency = child.get("latency_ms")
            if metric_key and latency:
                metrics[metric_key] = metrics.get(metric_key, 0) + latency
        if not metrics:
            return {}
        return {"system_metrics": metrics}

    @validated_request(
        query_serializer=TraceVoiceCallDetailQuerySerializer,
        responses={
            200: TraceVoiceCallDetailResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            409: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
        strict_response_validation=True,
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    def voice_call_detail(self, request, *args, **kwargs):
        """
        Return the heavy / detail-only fields for a single voice call.

        Query params:
        - trace_id or legacy traceId (required) — UUID of the voice call trace.
        - project_id (optional) — the project the call was opened from.
        - test_execution_id or call_execution_id (optional) — a run the caller
          can read; the hidden simulation project of that run's agent is read
          in place of the caller's projects.
        """
        trace_id = ""
        try:
            trace_id = str(request.validated_query_data["trace_id"])

            # Scope the ClickHouse identity read up front.  The exact reader
            # resolves latest span versions/tombstones inside only these
            # authorized projects, so a colliding public trace id cannot select
            # another tenant via an arbitrary LIMIT 1.  A project_id pins the
            # read to the project the call was opened from; outside the
            # caller's scope it resolves like a missing trace. A run the caller
            # can read replaces the caller's projects with the hidden project
            # of that run's agent.
            pinned_project_id = request.validated_query_data.get("project_id")
            test_execution_id = request.validated_query_data.get("test_execution_id")
            call_execution_id = request.validated_query_data.get("call_execution_id")
            run_scope = None
            run_denied = False
            if test_execution_id is not None or call_execution_id is not None:
                from tracer.services.simulation_project import (
                    run_read_denied,
                    run_scope_project_ids,
                    simulation_scope_for_run,
                )

                run_scope = simulation_scope_for_run(
                    request,
                    test_execution_id=test_execution_id,
                    call_execution_id=call_execution_id,
                )
                run_denied = run_scope is None and run_read_denied(
                    request,
                    test_execution_id=test_execution_id,
                    call_execution_id=call_execution_id,
                )
            if run_denied:
                # A run the caller may not read finds nothing; it never falls
                # back to the caller's own projects.
                return self._gm.not_found("trace_id not found")
            if run_scope is not None:
                project_ids = run_scope_project_ids(run_scope, pinned_project_id)
            else:
                project_scope = _project_queryset_for_request(request)
                if pinned_project_id:
                    project_scope = project_scope.filter(id=pinned_project_id)
                project_ids = [
                    str(project_id)
                    for project_id in project_scope.values_list(
                        "id", flat=True
                    ).order_by("id")[:4097]
                ]
            eval_configs_by_project: dict[str, list[CustomEvalConfig]] = {}

            def resolve_eval_config_ids(selected_project_id: str) -> list[str]:
                eval_configs, eval_config_ids = get_project_eval_configs(
                    selected_project_id
                )
                eval_configs_by_project[str(selected_project_id)] = eval_configs
                return eval_config_ids

            analytics = V2AnalyticsQueryService()
            read_deadline = ReadDeadline.start(VOICE_CALL_DETAIL_DEADLINE_MS)
            analytics = V2AnalyticsQueryService()
            detail = read_trace_detail(
                analytics=analytics,
                project_ids=project_ids,
                trace_id=str(trace_id),
                eval_config_ids_resolver=resolve_eval_config_ids,
                # Voice detail renders call/provider fields and eval outputs;
                # it never consumes annotation rows.  Avoid coupling this
                # endpoint to the legacy score table (and spending an extra
                # query) when annotations cannot affect the response.
                include_annotations=False,
                deadline_ms=VOICE_CALL_DETAIL_DEADLINE_MS,
            )
            eval_configs = eval_configs_by_project.get(str(detail.project_id), [])
            return self._voice_call_detail_clickhouse(
                request,
                trace_id,
                detail,
                eval_configs,
                read_deadline=read_deadline,
                analytics=analytics,
            )
        except TraceDetailNotFound:
            return self._gm.not_found("trace_id not found")
        except TraceDetailReadUnavailable as e:
            logger.warning(
                "voice_call_detail_bounded_read_incomplete",
                trace_id=trace_id,
                error_code=e.code,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Voice call details are temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except RecordingLookupUnavailable as exc:
            # The recording verdict of the call was not reached: the detail is
            # unavailable, not served without it, as the span detail answers.
            logger.warning(
                "voice_call_detail_recordings_unavailable",
                trace_id=trace_id,
                error_type=type(exc.__cause__ or exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Voice call details are temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as e:
            logger.exception(
                "voice_call_detail_error",
                error_type=type(e).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Voice call details could not be loaded",
                code="server_error",
            )

    def _voice_call_detail_clickhouse(
        self,
        request,
        trace_id,
        detail,
        eval_configs,
        *,
        read_deadline=None,
        analytics=None,
    ):
        """Return heavy voice-call detail fields from ClickHouse.

        ``read_deadline`` is the wall the detail read started, and
        ``analytics`` the service it read with. The recording evidence read
        and its candidate probe run under what is left of that wall, the
        probe through that service; where no wall is given, one of their own
        starts only where a statement (the probe or the read) is sent, and
        where no service is given, the probe gets one of its own only where
        the trace has a stored row the detail does not serve."""
        # Eval navigation must prove its evaluated span in the exact snapshot
        # rendered below, on every load/retry. An earlier readiness read cannot
        # authorize a changed tree, and this payload omits some root ancestry.
        query = getattr(request, "validated_query_data", {})
        expected_span_id = query.get("expected_span_id")
        if expected_span_id is not None:
            source = classify_trace_source(
                detail,
                project_id=str(query["project_id"]),
                trace_id=str(trace_id),
                span_id=expected_span_id,
            )
            if source.status != "ready" or source.kind != "voice_call":
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT,
                    "The evaluated source changed. Revalidate before opening it.",
                    code="source_reference_changed",
                )
        project_id = detail.project_id
        root_rows = [
            span
            for span in detail.spans
            if span.get("parent_span_id") in (None, "")
            and str(span.get("observation_type") or "").lower() == "conversation"
        ]
        if not root_rows:
            return self._gm.not_found("No conversation root span found in CH")

        # ``read_trace_detail`` returns exact rows ordered by physical start
        # identity. Voice traces normally have one conversation root; choosing
        # by time/id keeps malformed multi-root data deterministic.
        row = min(
            root_rows,
            key=lambda span: (span.get("start_time"), str(span.get("id") or "")),
        )
        child_rows = [
            span
            for span in detail.spans
            if span.get("parent_span_id") not in (None, "")
        ]

        # Parse attributes_extra to get raw_log
        span_attrs_raw = row.get("span_attributes", "{}")
        try:
            span_attrs = (
                json.loads(span_attrs_raw)
                if isinstance(span_attrs_raw, str)
                else (span_attrs_raw or {})
            )
        except (json.JSONDecodeError, TypeError):
            span_attrs = {}
        if not isinstance(span_attrs, dict):
            span_attrs = {}
        # Union typed Maps: voice spans keep call.* scalars in attrs_string/number while
        # input/output.value overflow into attributes_extra; reading it alone drops call.* metrics.
        for k, v in (row.get("attrs_string") or {}).items():
            span_attrs.setdefault(k, v)
        for k, v in (row.get("attrs_number") or {}).items():
            span_attrs.setdefault(k, v)
        for k, v in (row.get("attrs_bool") or {}).items():
            span_attrs.setdefault(k, bool(v))
        span_attrs = stored_file_attributes(span_attrs, ch_numbers=True)
        # gen_ai.system lives in attrs_string, so resolve after the union.
        provider = ObservabilityService.resolve_voice_provider(
            row.get("provider"), span_attrs
        )
        # eval_attributes is not a top-level column on the CH `spans` table,
        # but the adapter merges it into `attributes_extra` under the key
        # "eval_attributes". Extract it so simulation_context can resolve
        # fi.simulator.call_execution_id and similar keys.
        eval_attrs = span_attrs.get("eval_attributes", {}) or {}

        root_span_id = str(row.get("span_id", row.get("id", "")))
        raw_log = span_raw_log(span_attrs, span_id=root_span_id)
        metadata = nonspan_attributes(row.get("metadata_json"))

        processed_log = ObservabilityService.process_raw_logs(
            raw_log, provider, span_attributes=span_attrs
        )
        # Collector-routed pulls carry no raw_log (OTLP); span start/end times
        # are the call start/duration.
        if not raw_log:
            _backfill_span_call_times(processed_log, row)
        from simulate.views.scoping import run_test_workspace_filter

        organization_id = getattr(_get_request_organization(request), "id", None)
        simulation_context = _simulation_context_for_voice_call(
            organization_id=organization_id,
            run_scope_q=run_test_workspace_filter(request, "test_execution__run_test"),
            span_attributes=span_attrs,
            eval_attributes=eval_attrs,
            raw_log=raw_log,
            metadata=metadata,
            processed_log=processed_log,
        )
        voice_metrics = self._extract_voice_turn_and_talk_metrics(span_attrs, raw_log)

        attr_str = row.get("attrs_string") or {}
        recording = self._build_recording_dict(attr_str)

        # Build observation_span array — root span first
        observation_span = [
            {
                "id": root_span_id,
                "trace_id": str(trace_id),
                "name": "conversation",
                "observation_type": "conversation",
                "status": row.get("status"),
                "start_time": (
                    str(row.get("start_time", "")) if row.get("start_time") else None
                ),
                "end_time": (
                    str(row.get("end_time", "")) if row.get("end_time") else None
                ),
                "latency_ms": row.get("latency_ms"),
                "provider": provider,
                "span_attributes": span_attrs,
                "metadata": metadata,
                # A side whose full content could not be read is only the
                # stored preview: its promoted attribute is absent from
                # span_attributes, and the UI marks it (inline: no key).
                **_voice_content_unavailable_marker(row),
            }
        ]

        for child in child_rows:
            child_attrs_raw = child.get("span_attributes", "{}")
            try:
                child_span_attrs = (
                    json.loads(child_attrs_raw)
                    if isinstance(child_attrs_raw, str)
                    else (child_attrs_raw or {})
                )
            except (json.JSONDecodeError, TypeError):
                child_span_attrs = {}

            child_attr_str = child.get("attrs_string") or {}
            child_attr_num = child.get("attrs_number") or {}
            child_attr_bool = child.get("attrs_bool") or {}
            for k, v in child_attr_str.items():
                child_span_attrs.setdefault(k, v)
            for k, v in child_attr_num.items():
                child_span_attrs.setdefault(k, v)
            for k, v in child_attr_bool.items():
                child_span_attrs.setdefault(k, v)
            child_span_attrs = stored_file_attributes(child_span_attrs, ch_numbers=True)

            observation_span.append(
                {
                    "id": str(child.get("id", "")),
                    "trace_id": str(trace_id),
                    "name": child.get("name", ""),
                    "observation_type": child.get("observation_type", ""),
                    "status": child.get("status"),
                    "status_message": child.get("status_message"),
                    "start_time": (
                        str(child.get("start_time", ""))
                        if child.get("start_time")
                        else None
                    ),
                    "end_time": (
                        str(child.get("end_time", ""))
                        if child.get("end_time")
                        else None
                    ),
                    "latency_ms": child.get("latency_ms"),
                    "model": child.get("model"),
                    "provider": child.get("provider"),
                    "prompt_tokens": child.get("prompt_tokens"),
                    "completion_tokens": child.get("completion_tokens"),
                    "total_tokens": child.get("total_tokens"),
                    "cost": child.get("cost"),
                    "input": child.get("input", ""),
                    "output": child.get("output", ""),
                    "parent_span_id": (
                        str(child.get("parent_span_id", ""))
                        if child.get("parent_span_id")
                        else None
                    ),
                    "span_attributes": child_span_attrs,
                    "metadata": nonspan_attributes(child.get("metadata_json")),
                    "tags": child.get("tags") or [],
                    # input/output above are the stored preview for a side
                    # listed here, never the full content.
                    **_voice_content_unavailable_marker(child),
                }
            )

        # Collector-routed pulls drop raw_log (OTLP); recover the transcript from
        # attrs_string (stored as a JSON string, not in attributes_extra).
        if not processed_log.get("transcript"):
            stored = attr_str.get("fi.conversation.transcript") or span_attrs.get(
                "fi.conversation.transcript"
            )
            if isinstance(stored, str):
                try:
                    stored = json.loads(stored)
                except (json.JSONDecodeError, TypeError):
                    stored = None
            if isinstance(stored, list) and stored:
                processed_log["transcript"] = stored
                processed_log["transcript_available"] = True
                if not processed_log.get("message_count"):
                    processed_log["message_count"] = len(stored)

        eval_outputs = {}
        rollup_config_lookup = {}
        for config in eval_configs:
            config_id = str(config.id)
            template = getattr(config, "eval_template", None)
            template_config = getattr(template, "config", {}) or {}
            rollup_config_lookup[config_id] = {
                "name": getattr(config, "name", None)
                or (getattr(template, "name", None) if template else None)
                or config_id,
                "output_type": derive_output_type(template) if template else None,
                "template_type": getattr(template, "template_type", None)
                if template
                else None,
                "choices": list(getattr(template, "choices", None) or [])
                if template
                else [],
                "choices_map": dict(template_config.get("choices_map", {}) or {}),
            }
        trace_evals = _pivot_voice_detail_eval_rows(
            detail.evals,
            output_types={
                config_id: info["output_type"]
                for config_id, info in rollup_config_lookup.items()
            },
        )
        if detail.eval_unavailable:
            eval_rollup = {
                "scope": "trace",
                "evals": [],
                "error": True,
            }
        else:
            eval_rollup = build_eval_rollup(
                detail.evals,
                rollup_config_lookup,
                root_span_id,
            ).get(
                root_span_id,
                {"scope": "trace", "evals": []},
            )

        for config in eval_configs:
            config_id = str(config.id)
            metric_name = getattr(config, "name", None) or (
                getattr(config, "eval_template", None).name
                if getattr(config, "eval_template", None)
                else None
            )
            eval_template_config = (
                config.eval_template.config
                if getattr(config, "eval_template", None)
                else {}
            ) or {}
            output_type = eval_template_config.get("output", "score")

            if config_id not in trace_evals:
                eval_outputs[config_id] = {
                    "name": metric_name,
                    "output_type": output_type,
                    "output": None,
                    "reason": None,
                    "error": None,
                }
                continue

            scores = trace_evals[config_id]
            metric_entry = {"name": metric_name, "output_type": output_type}
            # All rows errored — surface the error state to the frontend.
            if isinstance(scores, dict) and scores.get("error"):
                metric_entry["error"] = True
                eval_outputs[config_id] = metric_entry
                continue
            # Non-terminal / skipped eval — surface the lifecycle status so the
            # detail drawer renders a loading / pending / skipped state.
            if isinstance(scores, dict) and isinstance(scores.get("status"), str):
                metric_entry["status"] = scores["status"]
                if scores.get("skipped_reason"):
                    metric_entry["skipped_reason"] = scores["skipped_reason"]
                eval_outputs[config_id] = metric_entry
                continue
            if isinstance(scores, dict):
                if scores.get("per_choice"):
                    metric_entry["output"] = choice_labels(scores["per_choice"])
                elif "str_list" in scores and scores["str_list"]:
                    metric_entry["output"] = scores["str_list"]
                elif "avg_score" in scores or "pass_rate" in scores:
                    score_val = (
                        scores.get("pass_rate")
                        if output_type == EvalOutputType.PASS_FAIL.value
                        else scores.get("avg_score")
                    )
                    if output_type == "Pass/Fail":
                        if score_val == 100:
                            metric_entry["output"] = "Pass"
                        elif score_val == 0:
                            metric_entry["output"] = "Fail"
                        else:
                            # Mixed per-span results must not be collapsed to
                            # Pass merely because one span passed.
                            metric_entry["output"] = score_val
                    else:
                        # The bounded reducer uses the list endpoint's
                        # pre-scaled 0..100 score contract.
                        metric_entry["output"] = score_val
                else:
                    metric_entry["output"] = None
            else:
                metric_entry["output"] = scores
            eval_outputs[config_id] = metric_entry

        # Duration from span attributes
        attrs_num = row.get("attrs_number") or {}
        stored_duration = attrs_num.get(CallAttributes.DURATION)

        # See PG path for rationale — do not set customer_latency_metrics /
        # customer_cost_breakdown; they flow in via the list merge or fall
        # back to raw_log provider metrics on the frontend.
        result = {
            **processed_log,
            **simulation_context,
            "id": str(trace_id),
            "trace_id": str(trace_id),
            "project_id": str(project_id),
            "provider_call_id": processed_log.get("call_id"),
            "recording": recording,
            "recording_available": self._recording_available(recording),
            "call_metadata": metadata,
            "observation_span": observation_span,
            "eval_rollup": eval_rollup,
            "eval_outputs": eval_outputs,
            "turn_count": voice_metrics.get("turn_count"),
            "talk_ratio": voice_metrics.get("talk_ratio"),
            "agent_talk_percentage": voice_metrics.get("agent_talk_percentage"),
            "bot_talk_pct": voice_metrics.get("bot_talk_pct"),
            "user_talk_pct": voice_metrics.get("user_talk_pct"),
            "avg_agent_latency_ms": self._round_metric(
                span_attrs.get("avg_agent_latency_ms")
            ),
            "user_wpm": self._round_metric(span_attrs.get(CallAttributes.USER_WPM)),
            "bot_wpm": self._round_metric(span_attrs.get(CallAttributes.BOT_WPM)),
            "user_interruption_count": self._round_metric(
                span_attrs.get("user_interruption_count")
            ),
            "ai_interruption_count": self._round_metric(
                span_attrs.get("ai_interruption_count")
            ),
        }
        if stored_duration is not None:
            result["duration_seconds"] = int(stored_duration)

        # A call linked to a simulation call whose run keeps no recordings is
        # served without them: ``recording`` keeps its shape with no URL, and
        # neither the provider fields nor any span of the call carry one. The
        # link is the call's own link or provider call id, a span attribute
        # of any of its spans, or the call found for the context above; every
        # one of them belongs to this one call. The metadata of the trace's
        # Postgres trace row may link the call too, as the trace detail reads
        # it. A withheld call is served with no URL at all, whether or not the
        # organization is known and the links resolve, as the trace detail
        # serves a withheld trace.
        from simulate.utils.recording_visibility import withhold_every_url
        from tracer.services import simulation_recordings
        from tracer.services.clickhouse.v2.query_builders.trace_detail import (
            _names_a_provider_call_id,
        )
        from tracer.services.simulation_recordings import (
            PageRecordingGate,
            request_organization,
            span_call_links,
            trace_row_metadata,
        )

        # Every link and the provider call id are read by the resolver every
        # surface shares (``span_call_links``) and matched as the lists match
        # them: any call of the organization they name, deleted ones
        # included, so a link the context lookup above did not find is still
        # gated, and the linked calls' own recording URLs are left out too.
        own_call_ids, provider_call_id = span_call_links(
            span_attrs,
            metadata=metadata,
            eval_attributes=eval_attrs,
            raw_log=raw_log,
            processed_log=processed_log,
        )
        gate_attributes = [
            span_attrs,
            *(span.get("span_attributes") for span in observation_span),
        ]
        gate_metadata = [metadata, *(span.get("metadata") for span in observation_span)]
        # The simulation mark and run references a span holds only in its
        # resource attributes, as the trace detail reads them (never served).
        resource_marks = getattr(detail, "resource_json_by_span", None) or {}
        gate_resources = [
            resource_marks.get(str(row.get("id"))),
            *(resource_marks.get(str(span.get("id"))) for span in observation_span),
        ]
        # A span of the trace that is not one of the rows above (another
        # parentless span) is read too, as one more row with its attributes,
        # metadata and resource marks: the trace detail reads every span of
        # the trace.
        gate_ids = {str(row.get("id")), *(str(s.get("id")) for s in observation_span)}
        for other in detail.spans:
            other_id = str(other.get("id"))
            if other_id in gate_ids:
                continue
            gate_ids.add(other_id)
            gate_attributes.append(
                merge_span_attributes(
                    other.get("attrs_string"),
                    other.get("attrs_number"),
                    other.get("attrs_bool"),
                    other.get("span_attributes"),
                )
            )
            gate_metadata.append(nonspan_attributes(other.get("metadata_json")))
            gate_resources.append(resource_marks.get(other_id))
        # Marks held for a span the read served no row of, as one more row
        # with no attributes.
        for span_id, marks in resource_marks.items():
            if str(span_id) not in gate_ids:
                gate_attributes.append({})
                gate_metadata.append(None)
                gate_resources.append(marks)
        trace_metadata = trace_row_metadata(trace_id, project_id)
        if trace_metadata is not None:
            # One more row with no attributes, as the trace detail adds it.
            gate_attributes.append({})
            gate_metadata.append(trace_metadata)
            gate_resources.append(None)
        # A deleted or superseded stored row of the trace is not served, yet
        # the recording verdict of the trace detail and the lists reads every
        # stored row: read their evidence, not their content, as the trace
        # detail does, where the rows served, the organization or one probe
        # of every stored row start the read (the same gate as the trace
        # detail and the span detail, ``read_detail_trace_evidence``). Where
        # no wall is given, one starts only where a statement, the probe or
        # the read, is sent. A read or a probe that fails leaves the detail
        # unavailable. A detail read that does not say whether every stored
        # row was served is treated as one that left some unserved.
        organization = request_organization(request)
        unserved_rows = not hasattr(detail, "has_unserved_span_rows") or bool(
            detail.has_unserved_span_rows
        )
        if analytics is None and unserved_rows:
            analytics = V2AnalyticsQueryService()
        trace_evidence = simulation_recordings.read_detail_trace_evidence(
            organization,
            list(zip(gate_attributes, gate_metadata, gate_resources, strict=True)),
            project_id,
            trace_id,
            unserved_rows=unserved_rows,
            deadline=(
                read_deadline
                if read_deadline is not None
                else lambda: ReadDeadline.start(VOICE_CALL_DETAIL_DEADLINE_MS)
            ),
            analytics=analytics,
            memo=simulation_recordings.request_recording_memo(request),
        )
        evidence_strict = trace_evidence.strict
        span_evidence = trace_evidence.elements
        recording_gate = PageRecordingGate(
            organization,
            gate_attributes,
            extra_call_ids=(
                *own_call_ids,
                simulation_context.get("call_execution_id"),
            ),
            provider_call_ids=(provider_call_id,),
            span_metadata=gate_metadata,
            span_resources=gate_resources,
            span_evidence=span_evidence,
        )
        # Without an organization a provider id matches no call, so serve the
        # detail in strict mode just as the trace detail does; so is a trace
        # the evidence read serves in strict mode, and, where the
        # organization is unknown, a trace with any evidence.
        strict_mode = evidence_strict or (
            organization is None
            and (
                bool(span_evidence)
                or (
                    provider_call_id is not None and bool(str(provider_call_id).strip())
                )
                or _names_a_provider_call_id(gate_attributes, gate_metadata)
            )
        )
        if recording_gate.withholds_any or strict_mode:
            recording_gate.withhold_all(result, span_attrs)
            withhold_every_url(result)
            # A withheld call is served with no attachment statuses and no
            # attachment recording either.
            result.pop("recording_attachment", None)
        else:
            from tracer.services.attachments.view_enrichment import enrich_voice_detail

            enrich_voice_detail(
                request=request, result=result, reader=self.attachment_reader
            )
        return self._gm.success_response(result)

    def _get_trace_id_by_index_observe_clickhouse(
        self, request, trace_id, project_id, filters, analytics
    ):
        """Return exact adjacent ids from the same bounded list order."""
        from tracer.selectors.trace_filter_reads import read_bounded_filter_neighbors
        from tracer.services.clickhouse.v2.query_builders.trace_list import (
            TraceListQueryBuilderV2,
        )

        builder = TraceListQueryBuilderV2(
            project_id=str(project_id),
            page_number=0,
            page_size=TRACE_NAVIGATION_CANDIDATE_LIMIT,
            eval_count_mode=True,
            filters=list(filters or []),
            bounded_internal_scan=True,
            bounded_identity_only=True,
            bounded_bulk_scan=True,
            # Navigation consumes only membership and canonical root order.
            # Omitting physical filter witnesses raises the exact classifier's
            # safe batch from 20 to 100 without changing filter membership.
            bounded_include_filter_witnesses=False,
        )
        error_code = builder.bounded_filter_degraded_error_code()
        if error_code or not builder.supports_bounded_filter_scan():
            raise TraceNavigationReadUnavailable(
                error_code or "unsupported_filter_shape"
            )
        neighbors = read_bounded_filter_neighbors(
            builder=builder,
            analytics=analytics,
            filters=list(filters or []),
            key_field="trace_id",
            target_id=str(trace_id),
            scan_limit=TRACE_NAVIGATION_CANDIDATE_LIMIT,
            page_size=TRACE_NAVIGATION_SCAN_PAGE_SIZE,
            deadline_ms=TRACE_NAVIGATION_WALL_DEADLINE_MS,
            max_query_count=TRACE_NAVIGATION_MAX_QUERIES,
        )
        if not neighbors.complete or neighbors.current is None:
            code = neighbors.error_code or "read_incomplete"
            if code == "target_not_found":
                code = "trace_not_in_list"
            raise TraceNavigationReadUnavailable(code)

        newer_trace = str(neighbors.newer.get("trace_id")) if neighbors.newer else None
        older_trace = str(neighbors.older.get("trace_id")) if neighbors.older else None

        response = {
            "next_trace_id": str(older_trace) if older_trace else None,
            "previous_trace_id": str(newer_trace) if newer_trace else None,
        }
        return self._gm.success_response(response)

    @validated_request(
        read_post=True,
        query_serializer=TraceObserveIndexQuerySerializer,
        responses={200: TraceNavigationResponseSerializer},
    )
    @action(detail=False, methods=["get", "post"])
    def get_trace_id_by_index_observe(self, request, *args, **kwargs):
        """
        Get the previous and next trace id by index.
        """
        try:
            query = request.validated_query_data
            trace_id = str(query["trace_id"])
            project_id = str(query["project_id"])

            project = (
                _project_queryset_for_request(request).filter(id=project_id).first()
            )
            if not project or project.trace_type != "observe":
                raise Exception("Project should be of type observe")

            filters = query["filters"]

            # CH-only path post-migration. D-027: the previous PG fallback
            # body (Trace.objects + 4 ObservationSpan Subquery annotations
            # for node_type / trace_name / user_id / span_attributes +
            # per-config EvalLogger metric pivot + build_annotation_subqueries
            # + 4-stage filter combinator + by-start_time prev/next pick)
            # was deleted. CH path lives in
            # _get_trace_id_by_index_observe_clickhouse and uses the spans
            # table directly with cursor-style start_time comparisons.
            analytics = V2AnalyticsQueryService()
            return self._get_trace_id_by_index_observe_clickhouse(
                request, trace_id, project_id, filters, analytics
            )

        except TraceNavigationReadUnavailable as exc:
            # A completed bounded read that does not contain the requested
            # trace is an exact not-found result, not an availability failure.
            # Keep genuine incomplete/budget outcomes retryable below.
            if exc.code == "trace_not_in_list":
                return self._gm.bad_request("Trace not found")
            logger.warning(
                "trace_navigation_bounded_read_incomplete",
                project_id=str(request.validated_query_data.get("project_id") or ""),
                error_code=exc.code,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace navigation is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as exc:
            logger.exception("trace_navigation_failed", error_type=type(exc).__name__)
            if is_read_budget_error(exc) or is_clickhouse_query_error(exc):
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace navigation is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            return self._gm.bad_request("Trace navigation could not be loaded")

    @validated_request(
        query_serializer=TraceExportTopicQuerySerializer,
        responses={
            200: openapi.Response(
                "Bounded trace or voice-call CSV export; a terminal comment "
                "row discloses truncation.",
                schema=openapi.Schema(type=openapi.TYPE_STRING),
            ),
            **ERROR_RESPONSES,
            503: ApiErrorResponseSerializer,
        },
        produces=["text/csv"],
    )
    @action(detail=False, methods=["get"])
    def get_trace_export_data(self, request, *args, **kwargs):
        """Export one bounded trace/voice page and disclose remaining rows."""
        try:
            read_deadline = ReadDeadline.start(TRACE_LIST_WALL_DEADLINE_MS)
            validated_data = request.validated_query_data
            topic = validated_data.get("topic")
            project_id = str(validated_data["project_id"])

            project = (
                _project_queryset_for_request(request).filter(id=project_id).first()
            )
            if not project:
                return self._gm.bad_request("Project not found")

            # A configured voice agent is the canonical project-level signal.
            # Do not spend 1.5s of the shared export deadline rediscovering it
            # with ``spans FINAL``. A simulator project can also host a text
            # agent, so source alone is intentionally insufficient. Keep the
            # bounded CH probe as compatibility fallback for older/provider-only
            # voice projects.
            is_voice_export = _has_configured_voice_agent(
                project
            ) or _has_voice_conversation_roots(project_id, read_deadline=read_deadline)
            if is_voice_export:
                page_response = self.list_voice_calls(
                    request,
                    bounded_export=True,
                    read_deadline=read_deadline,
                )
                if page_response.status_code != status.HTTP_200_OK:
                    return page_response
                if topic_not_applied(topic, page_response):
                    return self._gm.bad_request(TOPIC_NOT_APPLIED_MESSAGE)
                result = page_response.data or {}
                export_rows, fieldnames = _voice_call_export_projection(
                    result.get("results"),
                    attribute_keys=validated_data.get("attribute_keys", ()),
                    eval_names=result.get("_export_eval_names", ()),
                )
                return bounded_page_csv_response(
                    rows=export_rows,
                    metadata={
                        "has_more": result.get("has_more"),
                        "query_complete": result.get("query_complete"),
                        "ordering_exact": result.get("query_complete") is not False,
                    },
                    fieldnames=fieldnames,
                    filename=f"{project.name or 'project'}_voice_calls.csv",
                )

            page_response = self.list_traces_of_session(
                request,
                bounded_export=True,
                read_deadline=read_deadline,
            )
            if page_response.status_code != status.HTTP_200_OK:
                return page_response
            if topic_not_applied(topic, page_response):
                return self._gm.bad_request(TOPIC_NOT_APPLIED_MESSAGE)
            result = page_response.data.get("result", {})
            table = result.get("table") or []
            fieldnames = list(dict.fromkeys(key for row in table for key in row))
            from simulate.utils.recording_visibility import names_attachment

            fieldnames.extend(
                key
                for key in validated_data.get("attribute_keys", ())
                if key not in fieldnames and not names_attachment(key)
            )
            return bounded_page_csv_response(
                rows=table,
                metadata=result.get("metadata"),
                fieldnames=fieldnames,
                filename=f"{project.name or 'project'}_traces.csv",
            )

        except _TRAJECTORY_READ_ERRORS:
            raise  # 503 (Retry-After when retryable) from the global handler
        except Exception as exc:
            if is_clickhouse_api_read_unavailable_error(exc):
                logger.warning(
                    "trace_export_query_unavailable",
                    project_id=str(
                        getattr(request, "validated_query_data", {}).get(
                            "project_id", ""
                        )
                    ),
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace export data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            logger.exception(
                "trace_export_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Trace export could not be generated",
                code="server_error",
            )

    def _list_traces_of_session_clickhouse(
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
        """List traces-of-session using ClickHouse backend.

        When ``org_project_ids`` is provided (cross-project user-detail
        mode), the builder is constructed with `project_ids=...` and the
        view falls back to a PG-side EvalLogger lookup scoped to those
        projects (the CH dict-lookup path requires a single project_id).

        Telemetry is direct-write-only, so this path always uses the CH25
        builder paired with the V2 query service supplied by its endpoint.
        """
        from tracer.services.clickhouse.v2.query_builders.trace_list import (
            apply_trace_rollup,
        )

        read_deadline = read_deadline or ReadDeadline.start(TRACE_LIST_WALL_DEADLINE_MS)

        org_scope = bool(org_project_ids)
        filters = list(validated_data.get("filters", []) or [])
        attested_filters = list(filters)
        filtered_attribute_keys = [
            str(item.get("column_id") or item.get("columnId") or "")
            for item in filters
            if (item.get("filter_config") or item.get("filterConfig") or {}).get(
                "col_type"
            )
            == "SPAN_ATTRIBUTE"
        ]
        # A key of the attachment namespace is never served as a column.
        from simulate.utils.recording_visibility import names_attachment

        requested_attribute_keys = tuple(
            key
            for key in dict.fromkeys(
                [
                    *(validated_data.get("attribute_keys", []) or []),
                    *filtered_attribute_keys,
                ]
            )
            if not names_attachment(key)
        )
        if (
            len(requested_attribute_keys) > MAX_ATTRIBUTE_KEYS
            or sum(len(key.encode("utf-8")) for key in requested_attribute_keys)
            > MAX_ATTRIBUTE_KEY_BYTES
        ):
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                get_error_message("ATTRIBUTE_KEYS_OVER_BUDGET"),
                code=ApiErrorCode.ATTRIBUTE_KEYS_OVER_BUDGET,
            )
        page_number = validated_data["page_number"]
        page_size = validated_data["page_size"]
        cursor_token = validated_data.get("cursor")
        cursor_requested = bool(cursor_token or validated_data.get("cursor_mode"))
        scope_project_ids = [
            str(value)
            for value in (org_project_ids or ([project_id] if project_id else []))
        ]
        cursor_scope = cursor_scope_for_request(request, project_ids=scope_project_ids)
        simulation_filter = resolve_simulation_filter(
            validated_data.get("simulation_filter"),
            default=SIMULATION_FILTER_EXCLUDE,
        )
        cursor_query = {
            key: value
            for key, value in validated_data.items()
            if key != "simulation_filter"
        }
        if simulation_filter != SIMULATION_FILTER_EXCLUDE:
            cursor_query["simulation_filter"] = simulation_filter
        cursor_query["trace_root_contract"] = "physical-root-winner-v1"
        cursor_state = None
        cursor_order_token = None
        if cursor_token:
            cursor_state = decode_list_cursor(
                cursor_token,
                resource="observe_traces",
                scope=cursor_scope,
                query=cursor_query,
                page_size=page_size,
            )
            cursor_order_token = _decode_trace_list_cursor_order(
                cursor_state.order,
                org_scope=org_scope,
            )
            filters.append(frozen_window_filter(cursor_state))
            page_number = 0
        if not cursor_token and numbered_page_depth_exceeded(
            page_number=page_number,
            page_size=page_size,
        ):
            logger.info(
                "trace_list_page_depth_exceeded_preflight",
                project_id=str(project_id) if project_id else None,
                page_number=page_number,
                page_size=page_size,
            )
            return self._gm.custom_error_response(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                PAGE_DEPTH_EXCEEDED_MESSAGE,
                code=PAGE_DEPTH_EXCEEDED_CODE,
            )
        session_id = (
            str(validated_data["session_id"])
            if validated_data.get("session_id")
            else None
        )
        bookmark_filter, bookmark_filter_truncated = _trace_bookmark_filter_scope(
            validated_data.get("bookmarked"),
            scope_project_ids,
            reused_id_probe=(
                _bookmark_reused_id_probe(
                    analytics,
                    scope_project_ids,
                    filters,
                    timeout_ms=read_deadline.remaining_ms(
                        TRACE_LIST_ENRICHMENT_TIMEOUT_MS
                    ),
                )
                if org_scope
                else None
            ),
        )
        if bookmark_filter is not None:
            filters.append(bookmark_filter)
        if session_id:
            filters.append(
                {
                    "column_id": "trace_session_id",
                    "filter_config": {
                        "col_type": "NORMAL",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": session_id,
                    },
                }
            )

        # Eval configuration metadata is small and remains in PostgreSQL. Never
        # discover data-bearing configs through PG Trace/EvalLogger telemetry:
        # direct-write CH25 is authoritative and those rows need not exist in
        # PostgreSQL. In org mode, including a config with no page result only
        # adds an empty column; it is safer than silently losing CH-only data.
        eval_config_ids = []
        if org_scope:
            eval_configs = CustomEvalConfig.objects.filter(
                _NOT_A_RESCORE_COPY,
                project_id__in=org_project_ids,
                deleted=False,
            ).select_related("eval_template")
            eval_config_ids = [str(c.id) for c in eval_configs]
        else:
            # Config metadata is already a finite project-scoped PG read. Do
            # not put a second, window-wide CH discovery query in front of the
            # authoritative page read: on large tenants that optional column
            # pruning phase consumed the whole endpoint deadline. Empty configs
            # merely render empty cells; page-scoped eval hydration below stays
            # finite by trace IDs + this finite config set.
            eval_configs = list(
                CustomEvalConfig.objects.filter(
                    _NOT_A_RESCORE_COPY, project_id=project_id, deleted=False
                ).select_related("eval_template")
            )
            eval_config_ids = [str(c.id) for c in eval_configs]

        annotation_label_ids_by_project = None
        labels_by_project = {}
        if org_scope:
            if any(
                (item.get("column_id") or item.get("columnId")) == "has_annotation"
                for item in filters
            ):
                labels_by_project = get_annotation_labels_by_project(
                    [str(project_id) for project_id in org_project_ids],
                    organization=org,
                )
                annotation_label_ids_by_project = {
                    project_key: [str(label.id) for label in labels]
                    for project_key, labels in labels_by_project.items()
                }
            # Organization user-detail rows intentionally retain their
            # existing presentation columns; the per-project map above is the
            # authoritative metadata used by residual has_annotation filters.
            annotation_labels = []
        else:
            annotation_labels = get_annotation_labels_for_project(project_id)
        annotation_label_ids = list(
            dict.fromkeys(
                str(label.id)
                for label in [
                    *annotation_labels,
                    *(
                        label
                        for project_labels in labels_by_project.values()
                        for label in project_labels
                    ),
                ]
            )
        )
        label_types = {
            str(label.id): label.type
            for label in [
                *annotation_labels,
                *(
                    label
                    for project_labels in labels_by_project.values()
                    for label in project_labels
                ),
            ]
        }

        cursor_supported = snapshot_cursor_supported(
            filters,
            resource="observe_traces",
            project_ids=org_project_ids if org_scope else project_id,
        )
        if cursor_state is not None and not cursor_supported:
            raise ListCursorError(
                "cursor_unsupported",
                "Cursor pagination is unavailable for this query shape.",
            )
        cursor_enabled = cursor_requested and cursor_supported
        from tracer.services.clickhouse.runtime_cohorts import LATENCY_DESC
        from tracer.services.clickhouse.v2.query_builders.observe_runtime import (
            RuntimeLatencyQueryBuilderV2,
        )
        from tracer.services.clickhouse.v2.query_builders.observe_usage import (
            ObserveTraceListQueryBuilderV2,
        )
        from tracer.services.clickhouse.v2.query_builders.trace_list import (
            TraceListQueryBuilderV2,
        )

        list_sort = validated_data.get("sort_params") or []
        # Typed as the shared base, as the former conditional expression inferred it.
        builder: TraceListQueryBuilderV2
        if list_sort == LATENCY_DESC:
            builder = RuntimeLatencyQueryBuilderV2(
                project_id=None if org_scope else str(project_id),
                project_ids=[str(p) for p in org_project_ids] if org_scope else None,
                filters=filters,
                page_number=page_number,
                page_size=page_size,
                eval_config_ids=eval_config_ids,
                annotation_label_ids=annotation_label_ids,
                annotation_label_ids_by_project=annotation_label_ids_by_project,
                eval_count_mode=True,
                simulation_filter=simulation_filter,
            )
        else:
            builder = ObserveTraceListQueryBuilderV2(
                project_id=None if org_scope else str(project_id),
                project_ids=[str(p) for p in org_project_ids] if org_scope else None,
                filters=filters,
                page_number=page_number,
                page_size=page_size,
                eval_config_ids=eval_config_ids,
                annotation_label_ids=annotation_label_ids,
                annotation_label_ids_by_project=annotation_label_ids_by_project,
                eval_count_mode=True,
                simulation_filter=simulation_filter,
            )
        pin_filter_seed_witness_slack(builder, cursor_state)
        requires_cursor = (
            not list_sort and builder.requires_cursor_for_long_filtered_read()
        )
        if requires_cursor and not cursor_supported:
            # A long filtered request must never escape to the legacy broad
            # query merely because its filter shape cannot carry a cursor.
            # Fail before the first ClickHouse call; the public endpoint
            # converts this domain error into its sanitized invalid-filter
            # response.
            raise UnsupportedFilterShapeError(
                "Long-window trace filter is not cursor-safe"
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
            # Temporary rolling-upgrade lane for clients that predate cursor
            # fields. Keep their complete-or-fail bounded numbered contract on
            # every page; implicitly publishing a partial cursor chunk would be
            # silently truncated by an old grid that only checks row count.
            logger.info(
                "trace_list_legacy_numbered_cursor_compatibility",
                project_id=str(project_id) if project_id else None,
                page_number=page_number,
            )
        # Continuations freeze only the request window and ordered scan
        # checkpoint. ReplacingMergeTree version predicates are not snapshots:
        # background merges may remove the older row they depend on. Every
        # page therefore classifies current latest state under the same finite
        # read settings.
        page_read_settings = TRACE_LIST_READ_SETTINGS

        # Phase 1: Paginated traces (light columns only — no input/output)
        bounded_page = None
        count_result = None
        bounded_error_code = builder.bounded_filter_degraded_error_code()
        if bounded_error_code == "unsupported_filter_shape":
            raise UnsupportedFilterShapeError(
                "Trace filter cannot be evaluated by the bounded list reader"
            )
        try:
            # Only a cursor page can stop early and still resume exactly, so
            # only a cursor page runs its acquisition at the page wall.
            candidate_deadline_ms = read_deadline.remaining_ms(
                TRACE_LIST_PAGE_WALL_MS
                if cursor_enabled
                else TRACE_LIST_CANDIDATE_DEADLINE_MS
            )
        except ReadDeadlineExceeded:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        if isinstance(builder, RuntimeLatencyQueryBuilderV2):
            from tracer.services.clickhouse.query_service import QueryResult

            if not analytics.supports_per_query_read_settings:
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Bounded latency ordering is unavailable on this connection.",
                    code="service_unavailable",
                )

            def read_page(statement, parameters):
                remaining = read_deadline.remaining_ms()
                return analytics.execute_ch_query(
                    statement,
                    parameters,
                    timeout_ms=remaining,
                    server_execution_cap_ms=remaining,
                    settings={
                        **page_read_settings,
                        "max_memory_usage": min(
                            page_read_settings["max_memory_usage"], 512 * 1024**2
                        ),
                    },
                )

            count_result = read_page(*builder.build_runtime_latency_page(list_sort))
            (receipt,) = count_result.data
            total_count = receipt["total"]
            ranked = builder.runtime_latency_page_rows(receipt["page"])
            result = QueryResult([], 0, "clickhouse", 0.0)
            if ranked:
                result = read_page(*builder.build_filter_page_hydration_query(ranked))
                # Light replay returns newest first. Reassemble only after proving
                # it hydrated every ranked physical winner, version and latency.
                by_trace = {row["trace_id"]: row for row in result.data}
                if not builder.content_root_rows_match(ranked, result.data) or any(
                    row["latency_ms"] != by_trace[row["trace_id"]]["latency_ms"]
                    for row in ranked
                ):
                    return self._gm.custom_error_response(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Trace data changed while loading this page. Please retry.",
                        code="service_unavailable",
                    )
                result.data = [by_trace[row["trace_id"]] for row in ranked]
        elif list_sort:
            query, params = builder.build_usage_sorted_query(
                list_sort, include_total=True
            )
            remaining = read_deadline.remaining_ms()
            result = analytics.execute_ch_query(
                query,
                params,
                timeout_ms=remaining,
                server_execution_cap_ms=remaining,
                settings=page_read_settings,
            )
            if result.data and "_total_rows" in result.data[0]:
                total_count = int(result.data[0]["_total_rows"])
                for row in result.data:
                    row.pop("_total_rows", None)
            elif not result.data and page_number == 0:
                total_count = 0
            else:
                count_query, count_params = builder.build_usage_sorted_query(
                    list_sort, count_only=True
                )
                remaining = read_deadline.remaining_ms()
                count_result = analytics.execute_ch_query(
                    count_query,
                    count_params,
                    timeout_ms=remaining,
                    server_execution_cap_ms=remaining,
                    settings=page_read_settings,
                )
                total_count = count_result.data[0]["total"]
        elif builder.supports_bounded_filter_scan():
            from tracer.selectors.trace_filter_reads import read_bounded_filter_page
            from tracer.services.clickhouse.query_service import QueryResult

            # A first-page caller may explicitly opt in to a bounded, visibly
            # degraded result when the exact ordered prefix cannot be proven.
            # The selector publishes only latest-state-classified matches, never
            # raw candidates. Omitted/false, numbered page N, and cursor
            # continuations remain fail-closed so an incomplete working set can
            # never be mistaken for an exact continuation.
            publish_bounded_partial = bool(
                (cursor_enabled or validated_data.get("allow_sampled") is True)
                and page_number == 0
                and (cursor_state is None or cursor_enabled)
            )
            bounded_page = read_bounded_filter_page(
                builder=builder,
                analytics=analytics,
                filters=filters,
                key_field="trace_id",
                page_number=page_number,
                page_size=page_size,
                deadline_ms=candidate_deadline_ms,
                hydration_deadline_ms=read_deadline.remaining_ms(),
                cursor_start_time=(
                    cursor_state.order[0] if cursor_state is not None else None
                ),
                cursor_order_token=(
                    cursor_order_token if cursor_state is not None else None
                ),
                read_settings=page_read_settings,
                include_incomplete_rows=publish_bounded_partial,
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
                carry_continuation_slice_width=cursor_enabled,
                # Only project-scoped CH25 Observe trace cursors opt in. Keep
                # org-user direct seeds, numbered/exact-total and session-detail
                # reads unchanged; never replace an unfinished keyset.
                root_time_discovery=bool(
                    cursor_enabled
                    and page_number == 0
                    and not org_scope
                    and not session_id
                    and not validated_data.get("require_exact_total", False)
                    and not exact_total_explicitly_required(request, validated_data)
                    and (
                        cursor_state is None
                        or (
                            cursor_state.scan_slice_end is not None
                            and cursor_state.scan_before_start_time is None
                            and cursor_state.scan_before_id is None
                        )
                    )
                    and builder.supports_filter_root_time_discovery()
                ),
            )
            if not bounded_page.complete:
                if bounded_page.error_code == PAGE_DEPTH_EXCEEDED_CODE:
                    logger.info(
                        "trace_list_page_depth_exceeded",
                        project_id=str(project_id) if project_id else None,
                        page_number=page_number,
                        page_size=page_size,
                    )
                    return self._gm.custom_error_response(
                        status.HTTP_422_UNPROCESSABLE_ENTITY,
                        PAGE_DEPTH_EXCEEDED_MESSAGE,
                        code=PAGE_DEPTH_EXCEEDED_CODE,
                    )
                failed_attempt = next(
                    (
                        attempt
                        for attempt in bounded_page.attempts
                        if attempt.error_code is not None
                    ),
                    None,
                )
                safe_cursor_checkpoint = bool(
                    cursor_enabled and bounded_page.continuation_slice_end is not None
                )
                if failed_attempt is not None and not safe_cursor_checkpoint:
                    logger.warning(
                        "trace_list_bounded_statement_failed",
                        project_id=str(project_id) if project_id else None,
                        page_number=page_number,
                        error_code=failed_attempt.error_code,
                    )
                    return self._gm.custom_error_response(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Filtered trace data is temporarily unavailable. Please retry.",
                        code="service_unavailable",
                    )
                if failed_attempt is not None:
                    logger.warning(
                        "trace_list_bounded_statement_checkpoint_published",
                        project_id=str(project_id) if project_id else None,
                        page_number=page_number,
                        error_code=failed_attempt.error_code,
                    )
                logger.warning(
                    "trace_list_bounded_read_incomplete",
                    project_id=str(project_id) if project_id else None,
                    page_number=page_number,
                    error_code=bounded_page.error_code,
                )
                if not publish_bounded_partial:
                    return self._gm.custom_error_response(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Filtered trace data is temporarily unavailable. Please retry.",
                        code="service_unavailable",
                    )
                if cursor_enabled and bounded_page.continuation_slice_end is None:
                    return self._gm.custom_error_response(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Filtered trace data is temporarily unavailable. Please retry.",
                        code="service_unavailable",
                    )
            # The strict exact-total gate needs only the bounded page, so it
            # runs here, before any enrichment read. Same condition and
            # response as the metadata gate further down.
            page_total_is_lower_bound = not (
                bounded_page.complete and not bounded_page.has_more
            )
            if page_total_is_lower_bound and exact_total_explicitly_required(
                request,
                validated_data,
                allow_exact_cursor_lower_bound=True,
            ):
                logger.warning(
                    "trace_list_strict_total_refused",
                    project_id=str(project_id) if project_id else None,
                    page_number=page_number,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    TRACE_LIST_EXACT_TOTAL_UNAVAILABLE_MESSAGE,
                    code="service_unavailable",
                )
            result = QueryResult(
                data=bounded_page.rows,
                row_count=len(bounded_page.rows),
                backend_used="clickhouse",
                query_time_ms=bounded_page.elapsed_ms,
            )
            total_count = bounded_page.total_rows_lower_bound
        elif bounded_error_code:
            logger.warning(
                "trace_list_filter_unsupported",
                project_id=str(project_id) if project_id else None,
                page_number=page_number,
                error_code=bounded_error_code,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Filtered trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        else:
            if cursor_state is not None:
                raise ListCursorError(
                    "cursor_unsupported",
                    "Cursor pagination is unavailable for this query shape.",
                )
            query, params = builder.build()
            result = analytics.execute_ch_query(
                query,
                params,
                timeout_ms=read_deadline.remaining_ms(1_200),
                settings=page_read_settings,
            )

            # De-duplicate the common sorted prefix before slicing page N.
            result.data, _has_more = paginate_deduped(
                result.data,
                ("project_id", "trace_id") if org_scope else "trace_id",
                page_number,
                page_size,
            )

            count_query, count_params = builder.build_count_query()
            count_result = analytics.execute_ch_query(
                count_query,
                count_params,
                timeout_ms=read_deadline.remaining_ms(1_200),
                settings=page_read_settings,
            )
            total_count = (
                count_result.data[0].get("total", 0) if count_result.data else 0
            )

        count_rows = count_result.data if count_result is not None else []
        query_count = (
            bounded_page.query_count
            if bounded_page is not None
            else (1 if count_result is None else 2)
        )
        query_rows_returned = (
            bounded_page.rows_returned
            if bounded_page is not None
            else len(result.data) + len(count_rows or [])
        )
        query_result_payload_bytes = (
            bounded_page.result_payload_bytes
            if bounded_page is not None
            else len(
                json.dumps(
                    [result.data, count_rows],
                    default=str,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
        )

        # Every page-scoped ClickHouse enrichment shares the request's one wall
        # deadline. They are independent once the trace page is known, so run
        # them concurrently: endpoint latency is selector + max(enrichment),
        # never selector + the serial sum of five independent queries.
        trace_ids = [str(row.get("trace_id", "")) for row in result.data]
        trace_user_identities = tuple(
            dict.fromkeys(
                (
                    str(row.get("project_id") or project_id or ""),
                    str(row.get("trace_id") or ""),
                )
                for row in result.data
                if (row.get("project_id") or project_id) and row.get("trace_id")
            )
        )
        bounded_user_resolver = getattr(
            builder, "resolve_user_ids_for_trace_identities", None
        )
        user_params: dict[str, Any]
        if callable(bounded_user_resolver):
            user_query, user_params = "", {}
        else:
            user_query, user_params = builder.build_user_id_query(trace_ids)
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
        # Observe lists show exact count tiles. The prototype trace list and
        # other non-Observe readers keep their average / percentage projection.
        eval_query, eval_params = builder.build_eval_replay_query(
            trace_ids, count_mode=True
        )

        def _execute_enrichment(query, params):
            return analytics.execute_ch_query(
                query,
                params,
                timeout_ms=read_deadline.remaining_ms(TRACE_LIST_ENRICHMENT_TIMEOUT_MS),
                settings=page_read_settings,
            )

        def _fetch_span_trace_map():
            if org_scope:
                scored_span_ids_by_project = _annotation_score_span_ids_by_project(
                    annotation_label_ids_by_project,
                    trace_user_identities,
                )
                scored_span_identities = tuple(
                    (candidate_project_id, span_id)
                    for candidate_project_id, span_ids in scored_span_ids_by_project.items()
                    for span_id in span_ids
                )
                if not scored_span_identities:
                    return {}
                return analytics.get_span_trace_map(
                    trace_ids,
                    trace_identities=trace_user_identities,
                    scored_span_identities=scored_span_identities,
                    timeout_ms=read_deadline.remaining_ms(
                        TRACE_LIST_ENRICHMENT_TIMEOUT_MS
                    ),
                    settings=page_read_settings,
                )

            scored_span_ids = _annotation_score_span_ids(
                annotation_label_ids,
                str(project_id),
            )
            if not scored_span_ids:
                return {}
            return analytics.get_span_trace_map(
                trace_ids,
                project_id=str(project_id),
                start_date=builder.params.get("start_date"),
                end_date=builder.params.get("end_date"),
                timeout_ms=read_deadline.remaining_ms(TRACE_LIST_ENRICHMENT_TIMEOUT_MS),
                settings=page_read_settings,
                scored_span_ids=scored_span_ids,
            )

        tasks: dict[str, Any] = {}

        def _probe_skill_links(client, compiler, probe_deadline, probe_expires_at):
            # Discover across the project, not just this page's traces. Only an
            # elected load inside the *full* time filter proves availability.
            # ``compiler`` arrives with its B7 denials already resolved on the
            # request thread, so this worker thread never touches Postgres.
            from tracer.services.clickhouse.application_read_policy import (
                application_read_context,
            )
            from tracer.services.clickhouse.query_builders.filters import (
                SkillEvidenceWindow,
            )
            from tracer.services.clickhouse.query_service import QueryResult
            from tracer.services.clickhouse.skill_replay_errors import (
                SkillReplayBudgetExceeded,
            )
            from tracer.services.clickhouse.v2.query_builders.skill_runtime import (
                iter_runtime_load_replays,
            )

            start, end = builder.parse_time_range(filters)
            assert start is not None and end is not None
            window = SkillEvidenceWindow.from_bounds(start, end, filters)
            calls = rows = payload_bytes = 0
            expires_at = probe_expires_at

            def read_rows(sql, params):
                nonlocal calls, rows, payload_bytes
                # The optional native lane takes a permit without waiting or
                # retrying. It clamps max_execution_time at send_query, after
                # connection setup, to the lesser of timeout_ms and the wall.
                remaining = min(
                    read_deadline.remaining_ms(TRACE_LIST_ENRICHMENT_TIMEOUT_MS),
                    probe_deadline.remaining_ms(TRACE_LIST_ENRICHMENT_TIMEOUT_MS),
                )
                calls += 1
                with application_read_context(execution_cap_ms=remaining):
                    raw, columns, elapsed, _, _ = client.execute_read_with_progress(
                        sql,
                        params,
                        timeout_ms=remaining,
                        settings=page_read_settings,
                        retained_until=expires_at,
                    )
                data = QueryResult.from_clickhouse_rows(raw, columns, elapsed).data
                rows += len(data)
                payload_bytes += len(
                    json.dumps(
                        data, default=str, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                )
                return data

            try:
                for replay, params in iter_runtime_load_replays(
                    compiler,
                    read_rows,
                    skill_window=window,
                    max_keys=page_read_settings["max_result_rows"],
                ):
                    if read_rows(f"SELECT 1 FROM ({replay}) LIMIT 1", params):
                        return True, calls, rows, payload_bytes
            except Exception as exc:
                if not (
                    isinstance(
                        exc, (SkillReplayBudgetExceeded, TimeoutError, ConnectionError)
                    )
                    or is_read_budget_error(exc)
                    or is_clickhouse_query_error(exc)
                ):
                    raise
                # A local admission refusal, server limit, or incomplete scan
                # establishes no negative. Keep the page without the hint.
                return None, calls, rows, payload_bytes
            return False, calls, rows, payload_bytes

        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
            pinned_read_state,
            trajectory_read_state,
        )

        # One read state for the content SQL and its hydration below. A
        # second read could differ (a READY from the fallback probe or a true
        # flag is not latched), and a NOT_READY at hydration time would serve
        # the previews of rows read with pointers. An empty page builds no
        # content SQL and reads no state.
        content_read_state = (
            trajectory_read_state() if result.data else TrajectoryReadState.NOT_READY
        )
        content_task_names: list[str] = []
        attribute_task_names: list[str] = []
        attribute_task_expected_rows: dict[str, int] = {}
        for chunk_index, chunk_start in enumerate(
            range(0, len(result.data), TRACE_LIST_ENRICHMENT_CHUNK_SIZE)
        ):
            chunk_rows = result.data[
                chunk_start : chunk_start + TRACE_LIST_ENRICHMENT_CHUNK_SIZE
            ]
            chunk_trace_ids = list(
                dict.fromkeys(
                    str(row.get("trace_id") or "")
                    for row in chunk_rows
                    if row.get("trace_id")
                )
            )
            chunk_trace_identities = tuple(
                dict.fromkeys(
                    (
                        str(row.get("project_id") or project_id or ""),
                        str(row.get("trace_id") or ""),
                    )
                    for row in chunk_rows
                    if (row.get("project_id") or project_id) and row.get("trace_id")
                )
            )
            try:
                content_kwargs: dict[str, Any] = {
                    "root_identities": builder.content_root_identities_for_rows(
                        chunk_rows
                    ),
                    # Whole-trace usage and the first LLM span's content, for
                    # traces whose root carries neither (OpenRouter Broadcast).
                    "include_trace_rollup": True,
                }
                # The page and the CSV both read the pointers (only while the
                # store is readable; otherwise this is the dev statement).
                content_kwargs["include_trajectory"] = True
                with pinned_read_state(content_read_state):
                    content_query, content_params = builder.build_content_query(
                        chunk_trace_ids,
                        **content_kwargs,
                    )
            except ValueError:
                # Never publish a cursor checkpoint for roots that cannot be
                # replayed. Retrying the input cursor revisits these matches.
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            if content_query:
                task_name = f"content:{chunk_index}"
                tasks[task_name] = (content_query, content_params)
                content_task_names.append(task_name)
            attr_query, attr_params = builder.build_span_attributes_query(
                chunk_trace_ids,
                attribute_keys=requested_attribute_keys,
                trace_identities=chunk_trace_identities,
            )
            if attr_query:
                task_name = f"attributes:{chunk_index}"
                tasks[task_name] = (attr_query, attr_params)
                attribute_task_names.append(task_name)
                attribute_task_expected_rows[task_name] = len(
                    chunk_trace_identities
                ) * len(requested_attribute_keys)
        if user_query:
            tasks["users"] = (user_query, user_params)
        if eval_query and trace_ids and eval_config_ids:
            tasks["evals"] = (eval_query, eval_params)

        enrichment_results: dict[str, Any] = {}
        pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=TRACE_LIST_ENRICHMENT_MAX_WORKERS
        )
        future_names: dict[concurrent.futures.Future, str] = {}
        try:
            for task_name, (task_query, task_params) in tasks.items():
                future = pool.submit(_execute_enrichment, task_query, task_params)
                future_names[future] = task_name
            if callable(bounded_user_resolver) and trace_user_identities:
                user_future = pool.submit(
                    bounded_user_resolver,
                    trace_user_identities,
                    analytics,
                    settings=page_read_settings,
                    timeout_ms_provider=lambda: read_deadline.remaining_ms(
                        TRACE_LIST_ENRICHMENT_TIMEOUT_MS
                    ),
                )
                future_names[user_future] = "users"
            if trace_ids and annotation_label_ids:
                span_map_future = pool.submit(_fetch_span_trace_map)
                future_names[span_map_future] = "span_trace_map"

            wait_seconds = read_deadline.remaining_ms() / 1000
            enrichment_results, user_degradation = _collect_trace_enrichment_futures(
                future_names,
                timeout_seconds=wait_seconds,
            )
            if user_degradation is not None:
                logger.warning(
                    "trace_list_user_enrichment_degraded",
                    error_type=user_degradation[0],
                    clickhouse_error_code=user_degradation[1],
                    project_id=str(project_id) if project_id else None,
                    page_number=page_number,
                )
            if user_degradation != ("TimeoutError", None):
                read_deadline.remaining_ms()
        except (concurrent.futures.TimeoutError, ReadDeadlineExceeded) as exc:
            logger.warning(
                "trace_list_enrichment_deadline_exceeded",
                error_type=type(exc).__name__,
                project_id=str(project_id) if project_id else None,
                page_number=page_number,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as exc:
            failed_phase = next(
                (
                    name
                    for future, name in future_names.items()
                    if future.done() and future.exception() is exc
                ),
                "unknown",
            )
            logger.warning(
                "trace_list_enrichment_failed",
                phase=failed_phase,
                error_type=type(exc).__name__,
                read_budget_error=is_read_budget_error(exc),
                project_id=str(project_id) if project_id else None,
                page_number=page_number,
                exc_info=True,
            )
            if not (is_read_budget_error(exc) or is_clickhouse_query_error(exc)):
                raise
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        if set(enrichment_results) != set(future_names.values()):
            raise AssertionError("trace enrichment futures did not all complete")

        def _chunked_enrichment_rows(task_names: list[str]) -> list[dict[str, Any]]:
            rows: list[dict[str, Any]] = []
            for task_name in task_names:
                task_result = enrichment_results.get(task_name)
                if task_result is not None:
                    rows.extend(task_result.data or [])
            return rows

        query_count += len(future_names)
        resolved_users = enrichment_results.get("users")
        query_count += max(0, getattr(resolved_users, "query_count", 1) - 1)
        for task_result in enrichment_results.values():
            task_rows = (
                task_result.data if hasattr(task_result, "data") else task_result
            )
            if isinstance(task_rows, dict):
                task_rows = list(task_rows.items())
            if isinstance(task_rows, (list, tuple)):
                query_rows_returned += len(task_rows)
                query_result_payload_bytes += len(
                    json.dumps(
                        task_rows,
                        default=str,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                )

        content_rows = _chunked_enrichment_rows(content_task_names)
        if not org_scope:
            for content_row in content_rows:
                content_row.setdefault("project_id", str(project_id or ""))
        expected_content_identities = tuple(trace_user_identities)
        actual_content_identities = tuple(
            (
                str(content_row.get("project_id") or ""),
                str(content_row.get("trace_id") or ""),
            )
            for content_row in content_rows
        )
        if content_task_names and (
            len(expected_content_identities) != len(result.data)
            or len(actual_content_identities) != len(expected_content_identities)
            or set(actual_content_identities) != set(expected_content_identities)
            or not builder.content_root_rows_match(result.data, content_rows)
        ):
            logger.warning(
                "trace_list_content_replay_incomplete",
                returned=len(actual_content_identities),
                requested=len(expected_content_identities),
                project_id=str(project_id) if project_id else None,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        if content_rows:
            from tracer.services.clickhouse.v2.query_builders.trace_list import (
                hydrate_trace_content_rows,
            )
            from tracer.services.clickhouse.v2.trajectory_hydration import (
                TrajectoryHydrationUnavailable,
            )
            from tracer.services.clickhouse.v2.trajectory_refs import (
                analytics_items_query,
            )

            try:
                # The state the content SQL was built under, never a new read.
                read_state = content_read_state
                if read_state.projects_pointers:
                    before = _json_payload_bytes(content_rows)
                    hydrate_trace_content_rows(
                        content_rows,
                        analytics_items_query(
                            analytics,
                            timeout_ms=lambda: read_deadline.remaining_ms(
                                TRACE_LIST_ENRICHMENT_TIMEOUT_MS
                            ),
                            base_settings=page_read_settings,
                        ),
                        project_id_fallback=None if org_scope else str(project_id),
                        state=read_state,
                        surface="trace_csv" if bounded_export else "trace_list",
                    )
                    # Hydrated content counts toward the page payload.
                    query_result_payload_bytes += max(
                        0, _json_payload_bytes(content_rows) - before
                    )
            except TrajectoryHydrationUnavailable as exc:
                logger.warning(
                    "trace_list_trajectory_hydration_unavailable",
                    error_code=exc.code,
                    project_id=str(project_id) if project_id else None,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
        content_map = merge_content_rows(
            result.data,
            content_rows,
            id_key=("project_id", "trace_id"),
            keys=(
                "input",
                "output",
                "attrs_string",
                "attrs_number",
                "attrs_bool",
                "attributes_extra",
                "trace_tags",
                "has_resource_mark",
            ),
        )
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            CONTENT_STATE_KEY,
            CONTENT_UNAVAILABLE_KEY,
            content_unavailable_sides,
            mark_csv_unavailable_previews,
        )

        if any(CONTENT_STATE_KEY in content_row for content_row in content_rows):
            # Only hydrated rows carry a content state; dev rows never do.
            merge_content_rows(
                result.data,
                content_rows,
                id_key=("project_id", "trace_id"),
                keys=(CONTENT_STATE_KEY,),
            )

        # metadata needs JSON-parsing from the raw CH column
        for row in result.data:
            content = content_map.get(
                (
                    str(row.get("project_id") or project_id or ""),
                    str(row.get("trace_id", "")),
                ),
                {},
            )
            apply_trace_rollup(row, content)
            if bounded_export:
                # The CSV keeps a missing side's preview, marked as such.
                mark_csv_unavailable_previews((row,))
            # Call links stay for the recording gate; file-read evidence goes.
            row["metadata"] = nonspan_attributes(content.get("metadata", "{}"))

        user_result = enrichment_results.get("users")
        user_id_map: dict[tuple[str, str], str] = {}
        for user_row in user_result.data if user_result is not None else []:
            row_project_id = user_row.get("project_id")
            # A trace id is not globally unique.  Legacy single-project rows do
            # not carry project_id, so add the known request scope only when it
            # is unambiguous; organization-scoped unqualified labels fail closed.
            if not row_project_id and not org_scope:
                row_project_id = project_id
            if row_project_id and user_row.get("trace_id") and user_row.get("user_id"):
                user_id_map[(str(row_project_id), str(user_row["trace_id"]))] = str(
                    user_row["user_id"]
                )

        # Phase 2: page-scoped eval scores.
        eval_map = {}
        eval_result = enrichment_results.get("evals")
        if eval_result is not None:
            try:
                expanded_eval_rows = builder.expand_eval_replay_rows(
                    eval_result.data, count_mode=True
                )
                eval_map = builder.pivot_eval_results(
                    [(list(row.values())) for row in expanded_eval_rows],
                    (list(expanded_eval_rows[0].keys()) if expanded_eval_rows else []),
                    count_mode=True,
                    output_types=eval_output_types,
                    declared_choices=eval_declared_choices,
                )
                eval_target_types, eval_observed_choice_labels = count_column_metadata(
                    expanded_eval_rows, eval_map, eval_output_types
                )
            except (TypeError, ValueError) as exc:
                logger.warning(
                    "trace_list_eval_replay_invalid",
                    error_type=type(exc).__name__,
                    project_id=str(project_id) if project_id else None,
                    page_number=page_number,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )

        # Phase 3: Annotations — PG values, span->trace resolved via CH.
        # In org-scoped mode the page spans multiple projects, so scope the
        # map on the window only (a single project_id would drop other
        # projects' spans).
        span_trace_map = enrichment_results.get("span_trace_map", {})
        annotation_map = _build_annotation_map_from_scores(
            trace_ids,
            annotation_label_ids,
            label_types,
            span_trace_map,
            analytics=analytics,
            project_id=None if org_scope else str(project_id),
            trace_identities=trace_user_identities if org_scope else None,
            annotation_label_ids_by_project=annotation_label_ids_by_project,
        )
        try:
            read_deadline.remaining_ms()
        except ReadDeadlineExceeded as exc:
            logger.warning(
                "trace_list_annotation_hydration_deadline_exceeded",
                error_type=type(exc).__name__,
                project_id=str(project_id) if project_id else None,
                page_number=page_number,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

        # Phase 4: Aggregated span attributes for custom columns
        _SKIP_ATTR_PREFIXES = (
            "raw.",
            "llm.input_messages",
            "llm.output_messages",
            "input.value",
            "output.value",
        )
        # (project_id, trace_id) -> {attr_key -> values}
        aggregated_attrs: dict[tuple[str, str], dict[str, list[Any]]] = {}
        for task_name in attribute_task_names:
            task_result = enrichment_results.get(task_name)
            task_rows = task_result.data if task_result is not None else []
            # The query returns at most one row for every exact page identity
            # and requested key. A larger replay is impossible for valid SQL
            # and therefore indicates a malformed/cross-tenant result rather
            # than a legitimate high-fanout trace.
            expected_rows = attribute_task_expected_rows.get(task_name, 0)
            if len(task_rows or ()) > expected_rows:
                logger.warning(
                    "trace_list_attribute_result_bound_exceeded",
                    returned=len(task_rows),
                    expected_rows=expected_rows,
                    requested_key_count=len(requested_attribute_keys),
                    project_id=str(project_id) if project_id else None,
                    page_number=page_number,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )

        requested_attribute_key_set = set(requested_attribute_keys)
        try:
            for attr_row in _chunked_enrichment_rows(attribute_task_names):
                tid = str(attr_row.get("trace_id", ""))
                attr_project_id = str(
                    attr_row.get("project_id") or (project_id if not org_scope else "")
                )
                if not tid or not attr_project_id:
                    continue
                attr_identity = (attr_project_id, tid)
                aggregated_attrs.setdefault(attr_identity, {})

                # Current CH25 shape: one exact distinct value per requested
                # (project, trace, key).  Values are JSON across every typed
                # storage family, so decoding retains scalar/structured type.
                if "attribute_key" in attr_row:
                    key = str(attr_row.get("attribute_key") or "")
                    if not key or key not in requested_attribute_key_set:
                        raise ValueError(
                            "trace attribute replay returned an unrequested key"
                        )
                    value = _decode_projected_trace_attribute_value(
                        attr_row.get("attribute_value_json")
                    )
                    if key in aggregated_attrs[attr_identity]:
                        raise ValueError(
                            "trace attribute replay returned a duplicate identity"
                        )
                    # The container keys ("fi", "fi.skill") carry file-read
                    # evidence too: serve the value only as it survives the
                    # same cleaning every other read path applies.
                    kept = stored_file_attributes({key: value})
                    if key not in kept:
                        continue
                    aggregated_attrs[attr_identity][key] = [kept[key]]
                    continue

                # Historical expanded/packed rows remain accepted by tests and
                # rolling-version callers, but retain their legacy exclusions.
                for attrs in _iter_merged_trace_attribute_rows(attr_row):
                    for key, value in attrs.items():
                        if key.startswith(_SKIP_ATTR_PREFIXES):
                            continue
                        if isinstance(value, str) and len(value) > 500:
                            continue
                        values = aggregated_attrs[attr_identity].setdefault(key, [])
                        _append_trace_attribute_value(values, value)
        except ValueError as exc:
            logger.warning(
                "trace_list_attribute_replay_invalid",
                error_type=type(exc).__name__,
                project_id=str(project_id) if project_id else None,
                page_number=page_number,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

        # Build column config — get_default_trace_config() already includes
        # all standard columns (latency, tokens, cost, user_id, etc.)
        column_config = get_default_trace_config()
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

        # A trace linked, by any span of it, to a simulation call whose run
        # keeps no recordings is served in strict mode, the CSV export
        # included; asked once for the page. Each row's own link is read by
        # the resolver every surface shares, its metadata included where the
        # row carries it, and each row's trace by every physical row of it
        # (``_trace_row_gate``). No list row carries an attachment reference,
        # on any trace.
        from simulate.utils.recording_visibility import (
            without_attachment_attributes,
            without_attachment_references,
        )

        page_attributes = [merged_row_span_attributes(row) for row in result.data]
        page_traces = [
            _trace_row_key(row.get("project_id") or project_id, row.get("trace_id"))
            for row in result.data
        ]
        page_metadata = [row.get("metadata") for row in result.data]
        # The resource-mark flag only starts the evidence read; it is taken
        # off the rows so it is never served.
        page_marks = [row.pop("has_resource_mark", None) for row in result.data]

        # Format response matching PG format. Keep the typed sidecar separate
        # from arbitrary attributes/eval columns, which may use the same names.
        trace_capture_coverage: dict[str | None, dict[str, Any]] = {}
        bookmarked_keys = _bookmarked_trace_keys(
            (str(row.get("project_id") or project_id or ""), str(row.get("trace_id")))
            for row in result.data
        )
        bookmarked_param = validated_data.get("bookmarked")

        def build_entry(row: dict[str, Any], span_attributes: Any) -> dict:
            """A row's entry, built from ``span_attributes`` as served, before
            the recording gate's payload pass."""
            trace_id = str(row.get("trace_id", ""))
            raw_cost = row.get("cost", 0)
            entry = {
                "trace_id": trace_id,
                "project_id": (
                    str(row.get("project_id")) if row.get("project_id") else None
                ),
                "input": bound_observe_list_value(
                    without_attachment_references(row.get("input", ""))
                ),
                "output": bound_observe_list_value(
                    without_attachment_references(row.get("output", ""))
                ),
                "created_at": (
                    _format_trace_list_created_at(row["start_time"])
                    if row.get("start_time")
                    else None
                ),
                "node_type": row.get("observation_type", ""),
                "latency": row.get("latency_ms"),
                "total_tokens": row.get("total_tokens"),
                "prompt_tokens": row.get("prompt_tokens"),
                "completion_tokens": row.get("completion_tokens"),
                "cost": (
                    raw_cost
                    if isinstance(raw_cost, (int, float))
                    and not isinstance(raw_cost, bool)
                    and math.isfinite(raw_cost)
                    else (None if raw_cost is None else 0)
                ),
                "trace_name": row.get("trace_name") or row.get("span_name") or "",
                "start_time": row.get("start_time"),
                "status": row.get("status"),
                "model": row.get("model"),
                "provider": row.get("provider"),
                "tags": _trace_list_row_tags(row),
                "bookmarked": (
                    str(row.get("project_id") or project_id or ""),
                    trace_id,
                )
                in bookmarked_keys,
                "user_id": user_id_map.get(
                    (str(row.get("project_id") or project_id or ""), trace_id)
                ),
            }
            if not bounded_export:
                # The session's id, as the root span stores it: what Topics
                # keeps a session under. The customer's own name for it is the
                # ``session.id`` attribute below. The CSV keeps its columns.
                session = str(row.get("trace_session_id") or "")
                entry["trace_session_id"] = (
                    session if session and session != NIL_UUID else None
                )

            # Add eval metrics
            trace_evals = eval_map.get(trace_id, {})
            for config in eval_configs:
                if org_scope and str(getattr(config, "project_id", "")) != str(
                    row.get("project_id") or ""
                ):
                    continue
                config_id = str(config.id)
                if config_id not in trace_evals:
                    continue
                entry[config_id] = trace_evals[config_id]

            # Add annotations
            trace_annotations = annotation_map.get(
                (str(row.get("project_id") or ""), trace_id) if org_scope else trace_id,
                {},
            )
            for label in annotation_labels:
                label_id = str(label.id)
                if label_id in trace_annotations:
                    entry[label_id] = trace_annotations[label_id]

            unavailable = content_unavailable_sides(row)
            if unavailable:
                # The stored preview is shown and marked as not the full content.
                entry[CONTENT_UNAVAILABLE_KEY] = unavailable

            # Root-span attributes for custom columns (typed maps + attributes_extra)
            flatten_span_attributes_into_entry(entry, row, span_attributes)

            # Include metadata for custom columns
            metadata = row.get("metadata") or {}
            if isinstance(metadata, dict):
                for key, value in metadata.items():
                    if key not in entry:
                        if isinstance(value, str) and len(value) > 500:
                            entry[key] = value[:500] + "..."
                        else:
                            entry[key] = value

            # Requested custom columns use the deterministic latest live value
            # across every span in the trace. This intentionally supersedes an
            # older root-span value for the same requested key, while never
            # clobbering typed core columns of TraceListTableRowSerializer.
            trace_attrs = aggregated_attrs.get(
                (str(row.get("project_id") or project_id or ""), trace_id), {}
            )
            for key, values in trace_attrs.items():
                if key in _TRACE_ROW_CORE_KEYS:
                    continue
                vals = sorted(values, key=_trace_attribute_value_token)
                entry[key] = vals[0] if len(vals) == 1 else vals

            # Price availability, apart from the amount: "unknown" (no price
            # for some usage, cost null) or "known" (an explicit or estimated
            # amount, $0 included). Set after the attribute columns so a span
            # attribute of the same name never stands in for it.
            for key in ("cost_status", "price_known"):
                if key in row:
                    entry[key] = row[key]
                else:
                    entry.pop(key, None)
            return entry

        # A row strict mode leaves as it is, its attributes and its whole
        # entry, is served alike whatever its trace's verdict: it needs none.
        # Its entry, built from the stored attributes, is kept apart and
        # served only where no row of the page needs a verdict.
        served_rows = []
        dry_entries = []
        row_verdicts: list[tuple[TraceRowKey | None, bool]] = []
        bookmark_rows_dropped = 0
        for row, span_attributes, page_trace in zip(
            result.data, page_attributes, page_traces, strict=True
        ):
            trace_id = str(row.get("trace_id", ""))
            if (
                bookmarked_param is not None
                and org_scope
                and ((str(row.get("project_id") or ""), trace_id) in bookmarked_keys)
                is not bool(bookmarked_param)
            ):
                bookmark_rows_dropped += 1
                # Not served, but its trace stays in the read.
                row_verdicts.append((page_trace, True))
                continue
            served_rows.append((row, span_attributes, page_trace))
            entry = build_entry(row, span_attributes)
            if row.get("capture_coverage") is not None:
                trace_capture_coverage.setdefault(entry["project_id"], {})[trace_id] = (
                    row["capture_coverage"]
                )
            row_verdicts.append(
                (
                    page_trace,
                    not served_alike_in_strict_mode(span_attributes)
                    or not served_alike_in_strict_mode(entry),
                )
            )
            dry_entries.append(entry)

        verdict_free, any_needed = verdict_free_trace_keys(row_verdicts)
        if not any_needed:
            # No list row carries an attachment reference, on any trace.
            table_data = [without_attachment_attributes(entry) for entry in dry_entries]
        else:
            dry_entries = []
            try:
                recording_gate = _trace_row_gate(
                    request,
                    page_attributes,
                    page_metadata,
                    page_traces,
                    read_deadline=read_deadline,
                    resource_marks=page_marks,
                    verdict_free_keys=verdict_free,
                )
            except (TraceEvidenceUnavailable, RecordingLookupUnavailable) as exc:
                # No recording verdict for the page (its evidence read or a
                # recording lookup failed): no row is served.
                logger.warning(
                    "trace_list_recordings_unavailable",
                    project_id=str(project_id) if project_id else None,
                    page_number=page_number,
                    error_type=type(exc.__cause__ or exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            table_data = []
            for row, span_attributes, page_trace in served_rows:
                entry = build_entry(
                    row, recording_gate.attributes(span_attributes, page_trace)
                )
                # After every addition: metadata and the requested columns of
                # the trace's other spans are served without the recordings
                # too.
                recording_gate.payload(entry, span_attributes, page_trace)
                # A list row serves no attachment reference, in any column.
                table_data.append(without_attachment_attributes(entry))

        try:
            read_deadline.remaining_ms()
        except ReadDeadlineExceeded:
            logger.warning(
                "trace_list_response_deadline_exceeded",
                project_id=str(project_id) if project_id else None,
                page_number=page_number,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

        next_cursor = None
        cursor_seen_rows = (
            (
                cursor_state.seen_rows
                if cursor_state is not None
                else page_number * page_size
            )
            + len(result.data)
            - bookmark_rows_dropped
        )
        cursor_has_more = False
        if (
            cursor_enabled
            and bounded_page is not None
            and (
                (bounded_page.complete and bounded_page.has_more)
                or (
                    not bounded_page.complete
                    and (
                        bounded_page.has_more
                        or bounded_page.continuation_slice_end is not None
                    )
                )
            )
        ):
            window_start, window_end = builder.parse_time_range(filters)
            cursor_order = _trace_list_cursor_order_for_partial_page(
                rows=result.data,
                bounded_page=bounded_page,
                cursor_state=cursor_state,
                org_scope=org_scope,
            )
            next_cursor = encode_list_cursor(
                witness_slack_hours=read_filter_seed_witness_slack(builder),
                resource="observe_traces",
                scope=cursor_scope,
                query=cursor_query,
                page_size=page_size,
                window_start=window_start,
                window_end=window_end,
                order=cursor_order,
                seen_rows=cursor_seen_rows,
                scan_slice_start=(
                    bounded_page.continuation_slice_start
                    if not bounded_page.has_more
                    else None
                ),
                scan_slice_end=(
                    bounded_page.continuation_slice_end
                    if not bounded_page.has_more
                    else None
                ),
                scan_before_start_time=(
                    bounded_page.continuation_before_start_time
                    if not bounded_page.has_more
                    else None
                ),
                scan_before_id=(
                    bounded_page.continuation_before_id
                    if not bounded_page.has_more
                    else None
                ),
            )
            cursor_has_more = True

        metadata_total_rows = total_count
        if (
            cursor_enabled
            and bounded_page is not None
            and bounded_page.complete
            and not bounded_page.has_more
        ):
            # A bounded cursor read reports only this transport's matches.
            # Once the frozen cursor window is exhausted, the exact global
            # total is the previously published prefix plus this final page.
            metadata_total_rows = cursor_seen_rows
        elif bookmark_rows_dropped and metadata_total_rows is not None:
            metadata_total_rows = max(metadata_total_rows - bookmark_rows_dropped, 0)

        metadata = {"total_rows": metadata_total_rows}
        # Only spend the remaining wall on the optional project-wide scan once
        # the required page is complete. A stalled probe must neither occupy a
        # required worker slot nor make a later required deadline check fail.
        if (
            project_id
            and validated_data.get("include_skill_links")
            and page_number == 0
            # A cursor resets page_number, but clients read the hint only from
            # visible page zero. Once the published prefix fills that page,
            # later continuations would only repeat the project-wide scan.
            and (cursor_state is None or cursor_state.seen_rows < page_size)
        ):
            from tracer.services.clickhouse.client import ClickHouseClient

            client = getattr(analytics, "ch_client", None)
            if getattr(
                analytics, "supports_per_query_read_settings", False
            ) and isinstance(client, ClickHouseClient):
                from tracer.services.clickhouse.v2.query_builders.filters import (
                    ClickHouseFilterBuilderV2,
                )

                probe_compiler = ClickHouseFilterBuilderV2(project_id=str(project_id))
                probe_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                try:
                    read_deadline.remaining_ms()
                    # B7 workspace denials read Postgres. Resolve them here on the
                    # request thread, not on the throwaway probe thread. A failed
                    # read degrades this optional hint and fails closed: the
                    # project takes every workspace's denials.
                    degraded = False
                    try:
                        probe_compiler.prime_skill_load_via_exclusions()
                    except (DatabaseError, InterfaceError) as exc:
                        logger.warning(
                            "trace_list_skill_links_denylist_degraded",
                            error_type=type(exc).__name__,
                            project_id=str(project_id),
                            page_number=page_number,
                            exc_info=True,
                        )
                        probe_compiler.deny_every_workspace_skill_load_via()
                        degraded = True
                    probe_cap_ms = min(
                        TRACE_LIST_SKILL_PROBE_WAIT_MS,
                        max(0, read_deadline.total_ms - read_deadline.elapsed_ms()),
                    )
                    probe_started = (
                        read_deadline.started + read_deadline.elapsed_ms() / 1000
                    )
                    probe_deadline = ReadDeadline(
                        total_ms=int(probe_cap_ms),
                        started=probe_started,
                    )
                    probe_expires_at = min(
                        read_deadline.started + read_deadline.total_ms / 1000,
                        probe_started + probe_cap_ms / 1000,
                    )
                    future = probe_pool.submit(
                        _probe_skill_links,
                        client,
                        probe_compiler,
                        probe_deadline,
                        probe_expires_at,
                    )
                    wait_ms = min(
                        TRACE_LIST_SKILL_PROBE_WAIT_MS,
                        max(0, read_deadline.total_ms - read_deadline.elapsed_ms()),
                    )
                    verdict, calls, rows, payload_bytes = future.result(
                        timeout=wait_ms / 1000
                    )
                    query_count += calls
                    query_rows_returned += rows
                    query_result_payload_bytes += payload_bytes
                    # Denying every workspace's vias can hide a link the real
                    # denylist keeps, so a degraded probe proves only True.
                    if (
                        verdict is not None
                        and (verdict or not degraded)
                        and read_deadline.elapsed_ms() < read_deadline.total_ms
                    ):
                        metadata["skill_links_exist"] = verdict
                except TimeoutError:
                    pass  # A pending probe is unknown, not a failed trace page.
                finally:
                    probe_pool.shutdown(wait=False, cancel_futures=True)
        if bounded_page is not None:
            published_has_more = (
                bool(bounded_page.complete and bounded_page.has_more) or cursor_has_more
            )
            total_rows_is_lower_bound = not (
                bounded_page.complete and not bounded_page.has_more
            )
            # ``bounded_page.complete`` describes whether this one transport
            # read exhausted/proved the whole requested window.  A signed
            # cursor checkpoint that carries classified rows is a different,
            # exact public contract, so it is published as a complete chunk;
            # a checkpoint that proved no row keeps the selector's degraded
            # status instead of presenting an unsearched window as empty.
            # Totals stay explicitly lower-bound until the chain is exhausted.
            public_chunk_complete = bounded_chunk_complete(
                read_complete=bounded_page.complete,
                cursor_has_more=cursor_has_more,
                published_rows=len(bounded_page.rows),
            )
            metadata.update(
                {
                    "total_rows_is_lower_bound": total_rows_is_lower_bound,
                    "has_more": published_has_more,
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
        if bounded_page is None or bounded_page.complete or cursor_has_more:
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
        if (
            bounded_page is not None
            and not bounded_page.complete
            and not cursor_has_more
        ):
            # An opted-in numbered request can still publish a first classified
            # prefix, but only a signed snapshot cursor may continue it.
            metadata["has_more"] = False
            metadata["next_cursor"] = None
        # Backstop for the early gate after the bounded read; that gate
        # normally refuses these requests before enrichment.
        if metadata.get(
            "total_rows_is_lower_bound"
        ) and exact_total_explicitly_required(
            request,
            validated_data,
            allow_exact_cursor_lower_bound=True,
        ):
            logger.warning(
                "trace_list_strict_total_refused",
                project_id=str(project_id) if project_id else None,
                page_number=page_number,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                TRACE_LIST_EXACT_TOTAL_UNAVAILABLE_MESSAGE,
                code="service_unavailable",
            )
        if project_id:
            filter_evidence = applied_filter_attestation(
                project_id=project_id,
                observe_type="trace",
                filters=attested_filters,
            )
            if filter_evidence["query_applied_filter_count"]:
                metadata.update(filter_evidence)
        if validated_data.get("bookmarked") is not None:
            metadata["bookmark_filter_truncated"] = bookmark_filter_truncated
        if table_data:
            try:
                from tracer.queries.trace_error_feed import (
                    is_error_feed_entitled,
                    list_issues_for_traces,
                )

                entitlement_org = org or _get_request_organization(request)
                entitlement_org_id = getattr(entitlement_org, "id", None)
                if is_error_feed_entitled(organization_id=entitlement_org_id):
                    row_project_ids = {
                        str(row["project_id"])
                        for row in table_data
                        if row.get("project_id")
                    }
                    if project_id:
                        row_project_ids.add(str(project_id))
                    row_trace_ids = [
                        str(row["trace_id"])
                        for row in table_data
                        if row.get("trace_id")
                    ]
                    issues_by_trace = list_issues_for_traces(
                        project_ids=row_project_ids,
                        trace_ids=row_trace_ids,
                    )
                    for row in table_data:
                        row["issues"] = issues_by_trace.get(
                            str(row.get("trace_id") or ""), []
                        )
            except (
                DatabaseError,
                LookupError,
                ValueError,
                TypeError,
                RuntimeError,
            ) as exc:
                logger.warning(
                    "trace_list_error_feed_enrichment_failed",
                    project_id=str(project_id) if project_id else None,
                    error=str(exc),
                )
        response = {
            "metadata": metadata,
            "table": _sanitize_nonfinite_floats(table_data),
            "config": column_config,
            **(
                {"trace_capture_coverage": trace_capture_coverage}
                if trace_capture_coverage
                else {}
            ),
        }

        return self._gm.success_response(response)

    def _list_voice_calls_clickhouse(
        self,
        request,
        project_id,
        validated_data,
        remove_simulation_calls,
        analytics,
        *,
        include_export_fields=False,
        read_deadline=None,
    ):
        """List voice calls using ClickHouse backend.

        Telemetry is direct-write-only, so this path always uses CH25 query
        builders paired with the V2 query service supplied by its endpoint.
        """
        from tracer.services.clickhouse.read_budget import is_read_budget_error
        from tracer.services.clickhouse.v2.query_builders.trace_list import (
            TraceListQueryBuilderV2,
        )
        from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
            VOICE_PROMOTED_UNAVAILABLE_KEYS,
            VoiceCallListQueryBuilderV2,
        )
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            CONTENT_UNAVAILABLE_KEY,
            CSV_UNAVAILABLE_PREFIX,
            TrajectoryHydrationUnavailable,
            pinned_read_state,
            trajectory_read_state,
        )

        read_deadline = read_deadline or ReadDeadline.start(TRACE_LIST_WALL_DEADLINE_MS)

        filters = list(validated_data.get("filters", []) or [])
        attested_filters = list(filters)
        page = validated_data.get("page", 1)
        page_size = validated_data.get("page_size", 30)
        page_number = page - 1  # Convert 1-based to 0-based
        cursor_token = validated_data.get("cursor")
        cursor_requested = bool(cursor_token or validated_data.get("cursor_mode"))
        cursor_scope = cursor_scope_for_request(request, project_ids=[str(project_id)])
        simulation_filter = resolve_simulation_filter(
            validated_data.get("simulation_filter"),
            remove_simulation_calls=remove_simulation_calls,
            default=SIMULATION_FILTER_INCLUDE,
        )
        sim_flag = simulation_filter == SIMULATION_FILTER_EXCLUDE
        # Old checkpoints used a different root-winner identity and cannot
        # attest an exact continuation under the CH25 physical replay contract.
        cursor_query = {
            key: value
            for key, value in validated_data.items()
            if key != "simulation_filter"
        }
        if "remove_simulation_calls" in cursor_query:
            cursor_query["remove_simulation_calls"] = sim_flag
        elif sim_flag:
            cursor_query["simulation_filter"] = SIMULATION_FILTER_EXCLUDE
        if simulation_filter == SIMULATION_FILTER_ONLY:
            cursor_query["simulation_filter"] = SIMULATION_FILTER_ONLY
        cursor_query["voice_root_contract"] = "physical-root-winner-v1"
        cursor_state = None
        cursor_order_token = None
        if cursor_token:
            cursor_state = decode_list_cursor(
                cursor_token,
                resource="voice_calls",
                scope=cursor_scope,
                query=cursor_query,
                page_size=page_size,
            )
            cursor_order_token = _decode_trace_list_cursor_order(
                cursor_state.order,
                org_scope=False,
            )
            filters.append(frozen_window_filter(cursor_state))
            page_number = 0

        # Reject unsupported numbered-page depths before any PG or ClickHouse
        # work.  The builder's scan recommendations depend only on the request
        # shape; eval and annotation projections do not affect this bound.
        preflight_builder = VoiceCallListQueryBuilderV2(
            project_id=str(project_id),
            filters=filters,
            page_number=page_number,
            page_size=page_size,
            eval_config_ids=[],
            remove_simulation_calls=sim_flag,
            simulation_filter=simulation_filter,
            eval_count_mode=True,
            annotation_label_ids=[],
        )
        preflight_classify_batch_size = int(
            preflight_builder.recommended_filter_classify_batch_size() or 50
        )
        preflight_seed_batch_size = int(
            preflight_builder.recommended_filter_seed_batch_size()
        )
        if not cursor_requested and bounded_numbered_page_depth_exceeded(
            page_number=page_number,
            page_size=page_size,
            classify_batch_size=preflight_classify_batch_size,
            seed_batch_size=preflight_seed_batch_size,
        ):
            logger.info(
                "voice_call_list_page_depth_exceeded_preflight",
                project_id=str(project_id),
                page_number=page_number,
                page_size=page_size,
            )
            return self._gm.custom_error_response(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                PAGE_DEPTH_EXCEEDED_MESSAGE,
                code=PAGE_DEPTH_EXCEEDED_CODE,
            )

        # Eval configs for the project, from PG (indexed) — replaces the
        # unbounded CH dictGet discovery scan.
        eval_configs, eval_config_ids = get_project_eval_configs(project_id)

        # Get annotation labels that have actual annotations/scores for this project
        annotation_labels = get_annotation_labels_for_project(project_id)
        annotation_label_ids = [str(label.id) for label in annotation_labels]
        label_types = {str(label.id): label.type for label in annotation_labels}

        # A voice-call page is a trace-root page over the same versioned spans
        # table. Reuse the trace cursor eligibility check so independently
        # mutable eval/annotation relations continue to use numbered pages
        # instead of receiving a snapshot guarantee we cannot uphold.
        cursor_supported = snapshot_cursor_supported(
            filters, resource="observe_traces", project_ids=project_id
        )
        if cursor_state is not None and not cursor_supported:
            raise ListCursorError(
                "cursor_unsupported",
                "Cursor pagination is unavailable for this query shape.",
            )
        cursor_enabled = cursor_requested and cursor_supported

        builder = VoiceCallListQueryBuilderV2(
            project_id=str(project_id),
            filters=filters,
            page_number=page_number,
            page_size=page_size,
            eval_config_ids=eval_config_ids,
            remove_simulation_calls=sim_flag,
            simulation_filter=simulation_filter,
            eval_count_mode=True,
            annotation_label_ids=annotation_label_ids,
        )
        pin_filter_seed_witness_slack(builder, cursor_state)
        voice_request_start, voice_request_end = builder.parse_time_range(filters)
        requires_cursor = long_filtered_read_requires_cursor(
            filters,
            request_start=voice_request_start,
            request_end=voice_request_end,
        )
        if requires_cursor and not cursor_supported:
            # Cursor-ineligible long filters cannot safely fall through to a
            # broad voice-root scan.
            raise UnsupportedFilterShapeError(
                "Long-window voice-call filter is not cursor-safe"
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
                "voice_call_list_legacy_numbered_cursor_compatibility",
                project_id=str(project_id),
                page_number=page_number,
            )
        # The signed cursor carries the immutable window and keyset progress;
        # each page resolves current latest state. A raw version ceiling cannot
        # survive ReplacingMergeTree background merges.
        page_read_settings = TRACE_LIST_READ_SETTINGS

        # Phase 1: bounded, newest-first latest-state voice roots. This is used
        # for the healthy path too: the previous raw count scanned the complete
        # project/window and dominated latency even when the first page itself
        # was cheap. The selector proves the requested prefix and exposes a
        # lower-bound count/has-more marker without a second broad aggregation.
        from tracer.selectors.trace_filter_reads import read_bounded_filter_page
        from tracer.services.clickhouse.query_service import QueryResult

        # A caller must opt in explicitly before an incomplete prefix can be
        # published. The bounded selector exposes only fully classified matches,
        # never raw candidates, and permits this contract only for page zero.
        # Omitted/false remain fail-closed so existing clients cannot silently
        # reinterpret a partial page as an exact ordered result.
        publish_bounded_partial = bool(
            (cursor_enabled or validated_data.get("allow_sampled") is True)
            and page_number == 0
            and (cursor_state is None or cursor_enabled)
        )
        bounded_page = read_bounded_filter_page(
            builder=builder,
            analytics=analytics,
            filters=filters,
            key_field="trace_id",
            page_number=page_number,
            page_size=page_size,
            deadline_ms=read_deadline.remaining_ms(TRACE_LIST_CANDIDATE_DEADLINE_MS),
            cursor_start_time=(
                cursor_state.order[0] if cursor_state is not None else None
            ),
            cursor_order_token=(
                cursor_order_token if cursor_state is not None else None
            ),
            read_settings=page_read_settings,
            include_incomplete_rows=publish_bounded_partial,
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
            carry_continuation_slice_width=cursor_enabled,
        )
        if not bounded_page.complete:
            if bounded_page.error_code == PAGE_DEPTH_EXCEEDED_CODE:
                logger.info(
                    "voice_call_list_page_depth_exceeded",
                    project_id=str(project_id),
                    page_number=page_number,
                    page_size=page_size,
                )
                return self._gm.custom_error_response(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    PAGE_DEPTH_EXCEEDED_MESSAGE,
                    code=PAGE_DEPTH_EXCEEDED_CODE,
                )
            failed_attempt = next(
                (
                    attempt
                    for attempt in bounded_page.attempts
                    if attempt.error_code is not None
                ),
                None,
            )
            safe_cursor_checkpoint = bool(
                cursor_enabled and bounded_page.continuation_slice_end is not None
            )
            if failed_attempt is not None and not safe_cursor_checkpoint:
                logger.warning(
                    "voice_call_list_bounded_statement_failed",
                    project_id=str(project_id),
                    page_number=page_number,
                    error_code=failed_attempt.error_code,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Voice call data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            if failed_attempt is not None:
                logger.warning(
                    "voice_call_list_bounded_statement_checkpoint_published",
                    project_id=str(project_id),
                    page_number=page_number,
                    error_code=failed_attempt.error_code,
                )
            logger.warning(
                "voice_call_list_bounded_read_incomplete",
                project_id=str(project_id),
                page_number=page_number,
                error_code=bounded_page.error_code,
            )
            if not publish_bounded_partial or (
                cursor_enabled and bounded_page.continuation_slice_end is None
            ):
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Voice call data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
        result = QueryResult(
            data=bounded_page.rows,
            row_count=len(bounded_page.rows),
            backend_used="clickhouse",
            query_time_ms=bounded_page.elapsed_ms,
        )

        # Phase 1b: hydrate only the exact physical roots selected above.
        # Replay the complete CH25 physical identity and selected version. The
        # exact timestamp alone is mutable, and an id can occur in more than
        # one service. No broad FINAL scan is used.
        page_rows = result.data
        attrs_map = {}
        # Statements issued past the selector, counted where they are made so
        # the published ``query_count`` is the page's real ClickHouse cost.
        content_query_attempts = 0
        eval_query_attempts = 0
        if page_rows:
            normalized_root_identities = [
                builder.bounded_filter_page_hydration_identity(row) for row in page_rows
            ]
            if any(identity is None for identity in normalized_root_identities) or len(
                set(normalized_root_identities)
            ) != len(normalized_root_identities):
                logger.warning(
                    "voice_call_content_identity_invalid",
                    project_id=str(project_id),
                    page_number=page_number,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Voice call data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )

            content_batch_size = settings.VOICE_CONTENT_MAX_BATCH_SIZE
            content_min_remaining_ms = settings.VOICE_CONTENT_MIN_REMAINING_MS

            def hydrate_content_batch(
                batch_rows: list[dict[str, Any]],
            ) -> list[dict[str, Any]]:
                """Hydrate exact roots, splitting only a CH memory failure."""

                nonlocal content_query_attempts
                if content_query_attempts >= _VOICE_CONTENT_MAX_QUERY_ATTEMPTS:
                    raise ReadDeadlineExceeded(
                        "voice content hydration query budget exceeded"
                    )
                batch_identities = builder.content_root_identities_for_rows(batch_rows)
                with pinned_read_state(voice_read_state):
                    attrs_query, attrs_params = builder.build_content_query(
                        [identity[2] for identity in batch_identities],
                        root_identities=batch_identities,
                    )
                content_query_attempts += 1
                try:
                    content_timeout_ms = read_deadline.remaining_ms(
                        content_min_remaining_ms
                    )
                    attrs_result = analytics.execute_ch_query(
                        attrs_query,
                        attrs_params,
                        timeout_ms=content_timeout_ms,
                        settings={
                            **page_read_settings,
                            "max_result_rows": len(batch_identities),
                            "result_overflow_mode": "throw",
                        },
                    )
                except Exception as exc:
                    if _clickhouse_error_code(exc) != 241 or len(batch_identities) == 1:
                        raise
                    midpoint = len(batch_identities) // 2
                    return hydrate_content_batch(
                        batch_rows[:midpoint],
                    ) + hydrate_content_batch(
                        batch_rows[midpoint:],
                    )

                if not builder.content_root_rows_match(batch_rows, attrs_result.data):
                    raise VoiceContentHydrationIncomplete(
                        "voice content hydration identity mismatch"
                    )
                return list(attrs_result.data)

            try:
                # One read state for every content batch's SQL and the
                # restore below; a second read could differ (a READY from the
                # fallback probe or a true flag is not latched).
                voice_read_state = trajectory_read_state()
                hydrated_rows = []
                for batch_start in range(0, len(page_rows), content_batch_size):
                    batch_end = batch_start + content_batch_size
                    hydrated_rows.extend(
                        hydrate_content_batch(
                            page_rows[batch_start:batch_end],
                        )
                    )

                if not builder.content_root_rows_match(page_rows, hydrated_rows):
                    raise VoiceContentHydrationIncomplete(
                        "voice content hydration global identity mismatch"
                    )
                if any("payload_encoding" in arow for arow in hydrated_rows):
                    # The replay carried the trajectory columns: rebuild the
                    # attribute each items_v1 root's sentinel stands for.
                    from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
                        restore_voice_promoted_attributes,
                    )
                    from tracer.services.clickhouse.v2.trajectory_refs import (
                        analytics_items_query,
                    )

                    run_items = analytics_items_query(
                        analytics,
                        timeout_ms=lambda: read_deadline.remaining_ms(
                            content_min_remaining_ms
                        ),
                        base_settings=page_read_settings,
                    )

                    def counted_items_query(sql, params):
                        nonlocal content_query_attempts
                        content_query_attempts += 1
                        return run_items(sql, params)

                    restore_voice_promoted_attributes(
                        hydrated_rows,
                        counted_items_query,
                        # The state the content SQL was built under.
                        state=voice_read_state,
                        surface=(
                            "voice_call_csv"
                            if include_export_fields
                            else "voice_call_list"
                        ),
                        project_id_fallback=str(project_id),
                    )
            except TrajectoryHydrationUnavailable as exc:
                logger.warning(
                    "voice_call_trajectory_hydration_unavailable",
                    project_id=str(project_id),
                    page_number=page_number,
                    error_code=exc.code,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Voice call data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            except VoiceContentHydrationIncomplete:
                logger.warning(
                    "voice_call_content_replay_incomplete",
                    project_id=str(project_id),
                    page_number=page_number,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Voice call data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            except Exception as exc:
                if not is_read_budget_error(exc):
                    raise
                logger.warning(
                    "voice_call_content_read_budget_exceeded",
                    project_id=str(project_id),
                    page_number=page_number,
                    error_code=_clickhouse_error_code(exc),
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Voice call data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )

            for arow in hydrated_rows:
                attr_identity = builder.bounded_filter_page_hydration_identity(arow)
                raw = arow.get("span_attributes", "{}")
                try:
                    parsed = json.loads(raw) if isinstance(raw, str) else (raw or {})
                except (json.JSONDecodeError, TypeError):
                    parsed = {}
                if not isinstance(parsed, dict):
                    parsed = {}
                # Union typed Maps over attributes_extra: voice spans split call.* scalars
                # into the Maps and overflow keys into attributes_extra, so never skip the Maps.
                for k, v in (arow.get("attrs_string") or {}).items():
                    parsed.setdefault(k, v)
                for k, v in (arow.get("attrs_number") or {}).items():
                    parsed.setdefault(k, v)
                for k, v in (arow.get("attrs_bool") or {}).items():
                    parsed.setdefault(k, bool(v))
                # The list row and the CSV copy these scalars as the voice
                # call detail serves them: without the file-read evidence.
                parsed = stored_file_attributes(parsed, ch_numbers=True)
                attrs_map[attr_identity] = {
                    "span_attributes": parsed,
                    "provider": arow.get("provider"),
                    CONTENT_UNAVAILABLE_KEY: arow.get(CONTENT_UNAVAILABLE_KEY),
                    VOICE_PROMOTED_UNAVAILABLE_KEYS: arow.get(
                        VOICE_PROMOTED_UNAVAILABLE_KEYS
                    ),
                    # Read only for the row's simulation call link, as the
                    # voice-call detail reads the span metadata for it
                    # (``span_call_links`` decodes it the same way).
                    "metadata": _span_metadata_object(arow.get("metadata")),
                    # Only starts the evidence read; never served.
                    "has_resource_mark": arow.get("has_resource_mark"),
                }

        cursor_seen_before = cursor_state.seen_rows if cursor_state is not None else 0
        total_count = (
            cursor_seen_before + bounded_page.total_rows_lower_bound
            if cursor_enabled
            else bounded_page.total_rows_lower_bound
        )

        trace_ids = [str(row.get("trace_id", "")) for row in page_rows]

        # Phase 2: Eval scores, as the same count tiles the Observe lists show.
        eval_map = {}
        eval_output_types = {
            str(config.id): eval_output_type_for_config(config)
            for config in eval_configs
        }
        eval_target_types: dict[str, str] = {}
        eval_observed_choice_labels: dict[str, list[str]] = {}
        if trace_ids and eval_config_ids:
            eval_query, eval_params = builder.build_eval_query(
                trace_ids, count_mode=True
            )
            if eval_query:
                try:
                    eval_timeout_ms = read_deadline.remaining_ms(1_500)
                    eval_query_attempts += 1
                    eval_result = analytics.execute_ch_query(
                        eval_query,
                        eval_params,
                        timeout_ms=eval_timeout_ms,
                        settings={
                            "max_threads": 1,
                            "max_memory_usage": 36 * 1024 * 1024 * 1024,
                            "max_bytes_to_read": 36 * 1024 * 1024 * 1024,
                            "read_overflow_mode": "throw",
                            "max_result_rows": 5001,
                            "result_overflow_mode": "throw",
                        },
                    )
                except Exception as exc:
                    if not is_read_budget_error(exc):
                        raise
                    logger.warning(
                        "voice_call_eval_read_budget_exceeded",
                        project_id=str(project_id),
                        page_number=page_number,
                    )
                    return self._gm.custom_error_response(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Voice call data is temporarily unavailable. Please retry.",
                        code="service_unavailable",
                    )
                if len(eval_result.data) > 5000:
                    logger.warning(
                        "voice_call_eval_result_limit_exceeded",
                        project_id=str(project_id),
                        page_number=page_number,
                    )
                    return self._gm.custom_error_response(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Voice call data is temporarily unavailable. Please retry.",
                        code="service_unavailable",
                    )
                eval_map = TraceListQueryBuilderV2.pivot_eval_results(
                    [(list(row.values())) for row in eval_result.data],
                    list(eval_result.data[0].keys()) if eval_result.data else [],
                    count_mode=True,
                    output_types=eval_output_types,
                    declared_choices={
                        str(config.id): list(config.eval_template.choices or [])
                        for config in eval_configs
                        if getattr(config, "eval_template", None) is not None
                    },
                )
                eval_target_types, eval_observed_choice_labels = count_column_metadata(
                    eval_result.data, eval_map, eval_output_types
                )

        # Phase 3: Annotations — fetch from PG Score (unified annotation system)
        try:
            annotation_map = _build_annotation_map_from_scores(
                trace_ids,
                annotation_label_ids,
                label_types,
                analytics=analytics,
                project_id=str(project_id),
                start_date=builder.params.get("start_date"),
                end_date=builder.params.get("end_date"),
            )
        except AnnotationScoreReadBoundExceeded:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Voice call data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

        # Phase 4 (child spans) removed — observation_span is a detail-only field.

        # Build column config
        column_config = update_column_config_based_on_eval_config(
            [],
            eval_configs,
            skip_choices=True,
            is_simulator=True,
            property_source="traces",
            target_types=eval_target_types,
            observed_choice_labels=eval_observed_choice_labels,
            count_mode=True,
        )
        column_config = update_span_column_config_based_on_annotations(
            column_config, annotation_labels, project_id=project_id
        )

        # Assemble results
        results = []
        # (entry, span attributes, own call link, provider call id) of each
        # row, for the recording gate asked once for the page below.
        gated_rows = []
        # Each gated row's resource-mark flag, in the same order.
        gated_resource_marks: list[Any] = []
        for row in page_rows:
            trace_id = str(row.get("trace_id", ""))
            span_id = str(row.get("root_span_id") or row.get("span_id") or "")

            # Get span_attributes from CH CDC table (Phase 1b)
            attr_identity = builder.bounded_filter_page_hydration_identity(row)
            attr_row = attrs_map.get(attr_identity, {})
            span_attrs = attr_row.get("span_attributes") or {}
            # The same voice provider the list's ClickHouse predicate resolves.
            provider = ObservabilityService.resolve_voice_provider(
                attr_row.get("provider") or row.get("provider"), span_attrs
            )

            raw_log = span_raw_log(span_attrs, span_id=span_id)
            # Parity backstop: simulator_call_sql already dropped these in
            # ClickHouse when Phase 1 selected the page.
            if sim_flag and VoiceCallListQueryBuilderV2.is_simulator_call(
                raw_log, provider, span_attributes=span_attrs
            ):
                continue

            voice_metrics = self._extract_voice_turn_and_talk_metrics(
                span_attrs, raw_log
            )

            # Process raw_log through existing provider-specific logic
            processed_log = ObservabilityService.process_raw_logs(
                raw_log, provider, span_attributes=span_attrs
            )
            # Collector-routed pulls carry no raw_log (OTLP); span start/end times
            # are the call start/duration.
            if not raw_log:
                _backfill_span_call_times(processed_log, row)
                # The list's date column binds created_at.
                if not processed_log.get("created_at"):
                    processed_log["created_at"] = processed_log.get("started_at")

            # The simulation calls the row is linked to, read by the resolver
            # every surface shares (``span_call_links``): every link under any
            # spelling, the span metadata included, and the provider's call id.
            row_metadata = attr_row.get("metadata")
            own_call_ids, provider_call_id = span_call_links(
                span_attrs,
                eval_attributes=span_attrs.get("eval_attributes"),
                raw_log=raw_log,
                metadata=row_metadata,
                processed_log=processed_log,
            )

            entry = {
                **processed_log,
                "id": trace_id,
                "trace_id": trace_id,
                "project_id": str(row.get("project_id") or project_id),
                "turn_count": voice_metrics.get("turn_count"),
                "talk_ratio": voice_metrics.get("talk_ratio"),
                "agent_talk_percentage": voice_metrics.get("agent_talk_percentage"),
                "bot_talk_pct": voice_metrics.get("bot_talk_pct"),
                "user_talk_pct": voice_metrics.get("user_talk_pct"),
                "avg_agent_latency_ms": self._round_metric(
                    span_attrs.get("avg_agent_latency_ms")
                ),
                "user_wpm": self._round_metric(span_attrs.get("call.user_wpm")),
                "bot_wpm": self._round_metric(span_attrs.get("call.bot_wpm")),
                "user_interruption_count": self._round_metric(
                    span_attrs.get("user_interruption_count")
                ),
                "ai_interruption_count": self._round_metric(
                    span_attrs.get("ai_interruption_count")
                ),
            }
            # Only override with voice_metrics if they have values —
            # otherwise keep the ones computed by process_raw_logs.
            if voice_metrics.get("turn_count") is not None:
                entry["turn_count"] = voice_metrics["turn_count"]
            if voice_metrics.get("talk_ratio") is not None:
                entry["talk_ratio"] = voice_metrics["talk_ratio"]
            if voice_metrics.get("agent_talk_percentage") is not None:
                entry["agent_talk_percentage"] = voice_metrics["agent_talk_percentage"]
            if voice_metrics.get("bot_talk_pct") is not None:
                entry["bot_talk_pct"] = voice_metrics["bot_talk_pct"]
                entry["user_talk_pct"] = voice_metrics["user_talk_pct"]
            # Backfill response_time_ms from avg_agent_latency if VAPI didn't set it
            if not entry.get("response_time_ms") and entry.get("avg_agent_latency_ms"):
                entry["response_time_ms"] = entry["avg_agent_latency_ms"]

            # Ordinary list responses keep heavy content in the detail API.
            # The bounded compatibility CSV needs the historical transcript
            # and recording columns, and content hydration is already limited
            # to this finite page before provider processing reaches here.
            if not include_export_fields:
                for key in self._VOICE_CALL_HEAVY_KEYS:
                    entry.pop(key, None)
            # Heavy-key strip drops observation_span, which the drawer needs to route to
            # voice; collector rows lack raw_log to fall back. Seed a stub (detail fetch replaces it).
            entry["observation_span"] = (
                [
                    {
                        "id": span_id,
                        "observation_type": "conversation",
                        "parent_span_id": None,
                    }
                ]
                if span_id
                else []
            )

            # Include span attributes for custom columns (skip heavy/nested values
            # and typed core columns of TraceVoiceCallRowSerializer).
            # provider_transcript / fi.conversation.transcript / metrics_data are
            # detail-only transcript payloads — never in a list row.
            for key, value in span_attrs.items():
                if (
                    key
                    in (
                        "raw_log",
                        "call",
                        "call_logs",
                        "provider_transcript",
                        "fi.conversation.transcript",
                        "metrics_data",
                    )
                    or key in entry
                    or key in _VOICE_CALL_ROW_CORE_KEYS
                ):
                    continue
                if isinstance(value, (str, int, float, bool)):
                    entry[key] = value

            unavailable_sides = attr_row.get(CONTENT_UNAVAILABLE_KEY)
            if unavailable_sides:
                # An items_v1 root whose promoted attribute could not be
                # rebuilt: the attribute is absent, never a preview, and the
                # row says so. The CSV cell carries the fixed marker.
                entry[CONTENT_UNAVAILABLE_KEY] = list(unavailable_sides)
                if include_export_fields:
                    for key in attr_row.get(VOICE_PROMOTED_UNAVAILABLE_KEYS) or ():
                        entry.setdefault(key, CSV_UNAVAILABLE_PREFIX.rstrip())

            # Add eval metrics
            trace_evals = eval_map.get(trace_id, {})
            if trace_evals:
                metrics = {}
                for config in eval_configs:
                    config_id = str(config.id)
                    if config_id in trace_evals:
                        scores = trace_evals[config_id]
                        metric_name = getattr(config, "name", None) or (
                            getattr(config, "eval_template", None).name
                            if getattr(config, "eval_template", None)
                            else None
                        )
                        eval_template_config = (
                            config.eval_template.config
                            if getattr(config, "eval_template", None)
                            else {}
                        ) or {}
                        output_type = eval_template_config.get("output", "score")
                        metric_entry = {"name": metric_name, "output_type": output_type}
                        # All eval rows errored — surface error to frontend
                        if isinstance(scores, dict) and scores.get("error"):
                            metric_entry["error"] = True
                            metrics[config_id] = metric_entry
                            continue
                        # Non-terminal / skipped eval — surface the lifecycle
                        # status so the FE renders a loading/pending/skipped
                        # cell instead of a blank/0.
                        if isinstance(scores, dict) and isinstance(
                            scores.get("status"), str
                        ):
                            metric_entry["status"] = scores["status"]
                            if scores.get("skipped_reason"):
                                metric_entry["skipped_reason"] = scores[
                                    "skipped_reason"
                                ]
                            metrics[config_id] = metric_entry
                            continue
                        if isinstance(scores, dict):
                            # A count tile. ``output`` keeps the pass rate /
                            # chosen labels that the voice drawer, annotation
                            # queue and simulate views read.
                            metric_entry["counts"] = scores
                            if output_type == EvalOutputType.PASS_FAIL.value:
                                passed = scores.get("pass", 0)
                                total = passed + scores.get("fail", 0)
                                metric_entry["output"] = (
                                    round(passed * 100 / total, 2) if total else None
                                )
                            else:
                                metric_entry["output"] = [
                                    label for label, count in scores.items() if count
                                ]
                                metric_entry["output_type"] = "str_list"
                        else:
                            metric_entry["output"] = scores
                        metrics[config_id] = metric_entry
                if metrics:
                    entry["eval_outputs"] = metrics

                # The flat key carries the cell itself, as on the trace list.
                for eval_config in eval_configs:
                    cid = str(eval_config.id)
                    if cid in trace_evals:
                        entry[cid] = trace_evals[cid]

            # Add annotation outputs — flatten onto the row for frontend grid compatibility
            # Frontend valueGetter reads params.data[labelId] directly
            trace_annotations = annotation_map.get(trace_id, {})
            if trace_annotations:
                annotation_outputs = {}
                for label in annotation_labels:
                    label_id = str(label.id)
                    if label_id in trace_annotations:
                        entry[label_id] = trace_annotations[label_id]
                        annotation_outputs[label_id] = trace_annotations[label_id]
                if annotation_outputs:
                    entry["annotation_outputs"] = annotation_outputs

            gated_rows.append(
                (entry, span_attrs, own_call_ids, provider_call_id, row_metadata)
            )
            gated_resource_marks.append(attr_row.get("has_resource_mark"))
            results.append(entry)

        # Calls linked to a simulation call whose run keeps no recordings are
        # served without them, the CSV export included; asked once for the
        # page. A call whose conversation's trace is withheld, by any span of
        # it (``_trace_row_gate``, every physical row of the trace read), is
        # served in strict mode, with no URL at all. Every other call is gated
        # by its own links and its provider call id, as the voice-call detail
        # resolves the call; a call that any of them names is withheld.
        from tracer.services.simulation_recordings import (
            PageRecordingGate,
            request_organization,
            request_recording_memo,
        )

        page_traces = [
            _trace_row_key(entry.get("project_id"), entry.get("trace_id"))
            for entry, *_ in gated_rows
        ]
        # A recording lookup can run anywhere here: the trace gate's, the row
        # gate's, and the withheld calls' own URLs, read on the first withheld
        # row. Where any fails, or the evidence read does, no row is served.
        # Rows served without recordings, a withheld trace's included, get no
        # attachment statuses either.
        withheld_entries = set()
        try:
            trace_gate = _trace_row_gate(
                request,
                [span_attributes for _, span_attributes, *_ in gated_rows],
                [row_metadata for *_, row_metadata in gated_rows],
                page_traces,
                read_deadline=read_deadline,
                resource_marks=gated_resource_marks,
            )
            recording_gate = PageRecordingGate(
                request_organization(request),
                [span_attributes for _, span_attributes, *_ in gated_rows],
                extra_call_ids=[
                    call_id
                    for _, _, call_ids, _, _ in gated_rows
                    for call_id in call_ids
                ],
                provider_call_ids=[provider_id for *_, provider_id, _ in gated_rows],
                span_metadata=[row_metadata for *_, row_metadata in gated_rows],
                memo=request_recording_memo(request),
            )
            for gated, page_trace in zip(gated_rows, page_traces, strict=True):
                entry, span_attributes, call_ids, provider_id, metadata = gated
                if trace_gate.withholds_trace(page_trace):
                    strict_mode_payload(entry)
                    withheld_entries.add(id(entry))
                    continue
                recording_gate.payload(
                    entry, span_attributes, call_ids, provider_id, metadata=metadata
                )
                if recording_gate.withholds(
                    span_attributes, call_ids, provider_id, metadata=metadata
                ):
                    withheld_entries.add(id(entry))
        except (TraceEvidenceUnavailable, RecordingLookupUnavailable) as exc:
            logger.warning(
                "voice_call_list_recordings_unavailable",
                project_id=str(project_id),
                page_number=page_number,
                error_type=type(exc.__cause__ or exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Voice call data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

        # A list row, and the export built from it, serves no attachment
        # reference in any column; the authorized attachment status is added
        # below. Each row is changed in place, as it is tracked by identity.
        from simulate.utils.recording_visibility import without_attachment_attributes

        for entry in results:
            served = without_attachment_attributes(entry)
            entry.clear()
            entry.update(served)

        if not include_export_fields:
            # Evaluation/export reuse is not attachment authorization.
            from tracer.services.attachments.view_enrichment import enrich_voice_page

            enrich_voice_page(
                request=request,
                project_id=project_id,
                entries=[
                    entry for entry in results if id(entry) not in withheld_entries
                ],
                reader=self.attachment_reader,
            )

        # Return DRF-style paginated response
        import math

        total_pages = math.ceil(total_count / page_size) if page_size else 1
        response_page = (
            (cursor_seen_before // page_size) + 1 if cursor_state is not None else page
        )
        next_cursor = None
        cursor_seen_rows = cursor_seen_before + len(page_rows)
        cursor_has_more = False
        if cursor_enabled and (
            (bounded_page.complete and bounded_page.has_more)
            or (
                not bounded_page.complete
                and (
                    bounded_page.has_more
                    or bounded_page.continuation_slice_end is not None
                )
            )
        ):
            window_start, window_end = builder.parse_time_range(filters)
            next_cursor = encode_list_cursor(
                witness_slack_hours=read_filter_seed_witness_slack(builder),
                resource="voice_calls",
                scope=cursor_scope,
                query=cursor_query,
                page_size=page_size,
                window_start=window_start,
                window_end=window_end,
                order=_trace_list_cursor_order_for_partial_page(
                    rows=page_rows,
                    bounded_page=bounded_page,
                    cursor_state=cursor_state,
                    org_scope=False,
                ),
                seen_rows=cursor_seen_rows,
                scan_slice_start=(
                    bounded_page.continuation_slice_start
                    if not bounded_page.has_more
                    else None
                ),
                scan_slice_end=(
                    bounded_page.continuation_slice_end
                    if not bounded_page.has_more
                    else None
                ),
                scan_before_start_time=(
                    bounded_page.continuation_before_start_time
                    if not bounded_page.has_more
                    else None
                ),
                scan_before_id=(
                    bounded_page.continuation_before_id
                    if not bounded_page.has_more
                    else None
                ),
            )
            cursor_has_more = True
        # A nonterminal cursor chunk that published rows is still an exact
        # public result: every row is latest-state classified and the signed
        # token resumes at the first unclassified root. Keep totals
        # lower-bound until exhaustion, but do not expose the selector's
        # internal finite-scan stop as a data error. A checkpoint that proved
        # no row is not an answer and keeps its degraded status. Numbered
        # allow_sampled compatibility retains its degraded metadata below
        # because it has no exact continuation contract. Simulator calls are
        # dropped from ``results`` after classification, so the published list
        # -- not the selector's own rows -- is what the caller actually sees.
        public_chunk_complete = bounded_chunk_complete(
            read_complete=bounded_page.complete,
            cursor_has_more=cursor_has_more,
            published_rows=len(results),
        )
        response_data = {
            "count": total_count,
            "count_is_lower_bound": (
                cursor_has_more or not bounded_page.complete if cursor_enabled else True
            ),
            "total_pages": total_pages,
            "current_page": response_page,
            "next": None,
            "previous": None,
            "results": results,
            "config": column_config,
            "has_more": cursor_has_more if cursor_enabled else bounded_page.has_more,
            "query_complete": public_chunk_complete,
            "query_status": (
                "complete" if public_chunk_complete else bounded_page.status
            ),
            "query_count": (
                bounded_page.query_count + content_query_attempts + eval_query_attempts
            ),
            **list_page_exactness(complete=public_chunk_complete),
        }
        if include_export_fields:
            response_data["_export_eval_names"] = sorted(
                {
                    str(
                        getattr(config, "name", None)
                        or getattr(getattr(config, "eval_template", None), "name", None)
                        or f"Eval_{config.id}"
                    )
                    for config in eval_configs
                }
            )
        if cursor_enabled:
            response_data["next_cursor"] = next_cursor
            response_data["next_cursor_fingerprint"] = list_cursor_boundary_fingerprint(
                next_cursor
            )
        if bounded_page.error_code and not public_chunk_complete:
            response_data["query_error_code"] = bounded_page.error_code
        if response_data["count_is_lower_bound"] and exact_total_explicitly_required(
            request,
            validated_data,
            allow_exact_cursor_lower_bound=True,
        ):
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Voice call data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        if response_data["has_more"]:
            response_data["next"] = response_page + 1
        if response_page > 1:
            response_data["previous"] = response_page - 1
        filter_evidence = applied_filter_attestation(
            project_id=project_id,
            observe_type="voice",
            filters=attested_filters,
        )
        if filter_evidence["query_applied_filter_count"]:
            response_data.update(filter_evidence)

        from rest_framework.response import Response

        return Response(response_data)

    def _list_traces_clickhouse(
        self,
        request,
        project_version_id,
        analytics,
        query_params,
        *,
        read_deadline=None,
    ):
        """List traces using ClickHouse backend.

        Telemetry is direct-write-only, so this path always uses the CH25
        builder paired with the V2 query service supplied by its endpoint.
        """
        from tracer.services.clickhouse.v2.query_builders.trace_list import (
            TraceListQueryBuilderV2,
        )

        read_deadline = read_deadline or ReadDeadline.start(TRACE_LIST_WALL_DEADLINE_MS)

        filters = query_params["filters"]
        sort_params = query_params["sort_params"]
        page_number = query_params["page_number"]
        page_size = query_params["page_size"]
        if numbered_page_depth_exceeded(
            page_number=page_number,
            page_size=page_size,
        ):
            logger.info(
                "prototype_trace_list_page_depth_exceeded_preflight",
                project_version_id=str(project_version_id),
                page_number=page_number,
                page_size=page_size,
            )
            return self._gm.custom_error_response(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                PAGE_DEPTH_EXCEEDED_MESSAGE,
                code=PAGE_DEPTH_EXCEEDED_CODE,
            )

        # Get project_id from project_version
        project_version = _project_version_queryset_for_request(self.request).get(
            id=project_version_id,
        )
        project_id = str(project_version.project_id)

        # Eval configuration metadata is a finite project-scoped PG read. Do
        # not put a separate window-wide ClickHouse discovery query in front of
        # the authoritative trace page: that optional column-pruning step used
        # to carry its own wall timeout and could consume the request before
        # the list query started. Page-scoped eval hydration below remains
        # bounded by the selected trace IDs and this finite config set; configs
        # without page data simply render empty cells.
        project_configs = list(
            CustomEvalConfig.objects.filter(
                _NOT_A_RESCORE_COPY, project_id=project_id, deleted=False
            ).select_related("eval_template")
        )
        eval_configs = project_configs
        eval_config_ids = [str(c.id) for c in eval_configs]

        # Get annotation labels that have actual annotations for this project
        annotation_labels = get_annotation_labels_for_project(
            project_version.project_id
        )
        annotation_label_ids = [str(label.id) for label in annotation_labels]
        label_types = {str(label.id): label.type for label in annotation_labels}

        builder = TraceListQueryBuilderV2(
            project_id=project_id,
            filters=filters,
            page_number=page_number,
            page_size=page_size,
            sort_params=sort_params,
            eval_config_ids=eval_config_ids,
            annotation_label_ids=annotation_label_ids,
            project_version_id=str(project_version_id),
        )

        # Phase 1: Get paginated traces. Project-version-scoped task/eval
        # selectors use the same bounded latest-state reader as Observe; the
        # project_version_id is pushed into both seed and classifier reads.
        bounded_page = None
        bounded_error_code = builder.bounded_filter_degraded_error_code()
        if bounded_error_code == "unsupported_filter_shape":
            raise UnsupportedFilterShapeError(
                "Trace filter cannot be evaluated by the bounded list reader"
            )
        try:
            candidate_deadline_ms = read_deadline.remaining_ms(
                TRACE_LIST_CANDIDATE_DEADLINE_MS
            )
        except ReadDeadlineExceeded:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        if builder.supports_bounded_filter_scan():
            from tracer.selectors.trace_filter_reads import read_bounded_filter_page
            from tracer.services.clickhouse.query_service import QueryResult

            bounded_page = read_bounded_filter_page(
                builder=builder,
                analytics=analytics,
                filters=filters,
                key_field="trace_id",
                page_number=page_number,
                page_size=page_size,
                deadline_ms=candidate_deadline_ms,
            )
            if not bounded_page.complete:
                if bounded_page.error_code == PAGE_DEPTH_EXCEEDED_CODE:
                    logger.info(
                        "prototype_trace_list_page_depth_exceeded",
                        project_version_id=str(project_version_id),
                        page_number=page_number,
                        page_size=page_size,
                    )
                    return self._gm.custom_error_response(
                        status.HTTP_422_UNPROCESSABLE_ENTITY,
                        PAGE_DEPTH_EXCEEDED_MESSAGE,
                        code=PAGE_DEPTH_EXCEEDED_CODE,
                    )
                logger.warning(
                    "non_observe_trace_list_bounded_read_incomplete",
                    project_id=project_id,
                    project_version_id=str(project_version_id),
                    page_number=page_number,
                    error_code=bounded_page.error_code,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Filtered trace data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            result = QueryResult(
                data=bounded_page.rows,
                row_count=len(bounded_page.rows),
                backend_used="clickhouse",
                query_time_ms=bounded_page.elapsed_ms,
            )
            total_count = bounded_page.total_rows_lower_bound
        elif bounded_error_code:
            logger.warning(
                "non_observe_trace_list_filter_unsupported",
                project_id=project_id,
                project_version_id=str(project_version_id),
                page_number=page_number,
                error_code=bounded_error_code,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Filtered trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        else:
            # The content replay below needs each page row's root identity.
            # Page and count read each physical root's latest version only.
            # Root-only metric leaves are compared on that row, so the row,
            # its project version and every such leaf are one root; other
            # span leaves match spans of the same project version. The count
            # uses the same predicates and counts traces exactly.
            query, params = builder.build(
                include_root_identity=True,
                root_row_metrics=True,
            )

            # Prefix-dedup pagination (Phase 1 fetches the sorted prefix
            # [0, offset + 2*page_size); dedup by trace id + slice — see
            # TraceListQueryBuilder.build and page_dedup.py). Several matching
            # roots of one trace fill several prefix rows, so widen the prefix
            # until it holds the requested distinct traces or the source is
            # exhausted. A short prefix is never published as a full page.
            required_traces = (page_number + 1) * page_size
            prefix_limit = int(params["limit"])
            while True:
                result = analytics.execute_ch_query(
                    query,
                    {**params, "limit": prefix_limit},
                    timeout_ms=read_deadline.remaining_ms(1_200),
                    settings=TRACE_LIST_READ_SETTINGS,
                )
                prefix_traces = {str(row.get("trace_id", "")) for row in result.data}
                if (
                    len(prefix_traces) >= required_traces
                    or len(result.data) < prefix_limit
                ):
                    break
                if prefix_limit >= MAX_NUMBERED_PAGE_WORK_ROWS:
                    logger.warning(
                        "non_observe_trace_list_prefix_incomplete",
                        project_id=project_id,
                        project_version_id=str(project_version_id),
                        page_number=page_number,
                        prefix_rows=prefix_limit,
                    )
                    return self._gm.custom_error_response(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        "Trace data is temporarily unavailable. Please retry.",
                        code="service_unavailable",
                    )
                prefix_limit = min(prefix_limit * 2, MAX_NUMBERED_PAGE_WORK_ROWS)

            result.data, _has_more = paginate_deduped(
                result.data, "trace_id", page_number, page_size
            )

            count_query, count_params = builder.build_count_query(
                root_row_metrics=True,
                exact=True,
            )
            count_result = analytics.execute_ch_query(
                count_query,
                count_params,
                timeout_ms=read_deadline.remaining_ms(1_200),
                settings=TRACE_LIST_READ_SETTINGS,
            )
            total_count = (
                count_result.data[0].get("total", 0) if count_result.data else 0
            )

        def _finite_float(raw: Any) -> float:
            try:
                value = float(raw or 0)
            except (TypeError, ValueError):
                return 0.0
            return value if math.isfinite(value) else 0.0

        aggregates = None
        if page_number == 0 and not builder.search and not bounded_error_code:
            try:
                aggregate_query, aggregate_params = builder.build_aggregate_query()
                aggregate_result = analytics.execute_ch_query(
                    aggregate_query,
                    aggregate_params,
                    timeout_ms=read_deadline.remaining_ms(1_200),
                    settings=TRACE_LIST_READ_SETTINGS,
                )
                aggregate_row = (
                    aggregate_result.data[0] if aggregate_result.data else {}
                )
                aggregates = {
                    "total_traces": int(aggregate_row.get("total_traces") or 0),
                    "total_cost": _finite_float(aggregate_row.get("total_cost")),
                    "avg_cost": _finite_float(aggregate_row.get("avg_cost")),
                    "avg_tokens": _finite_float(aggregate_row.get("avg_tokens")),
                    "avg_latency": _finite_float(aggregate_row.get("avg_latency")),
                }
            except (ValueError, ReadDeadlineExceeded):
                aggregates = None
            except Exception:
                logger.warning(
                    "prototype_trace_list_aggregate_query_failed",
                    project_id=project_id,
                    project_version_id=str(project_version_id),
                    exc_info=True,
                )
                aggregates = None

        # Every page-scoped ClickHouse enrichment shares the same request wall
        # deadline and finite read settings. Content, eval, and user reads are
        # independent after page selection, so run them concurrently instead of
        # stacking the former independent per-query timeouts.
        trace_ids = [str(row.get("trace_id", "")) for row in result.data]
        trace_user_identities = tuple(
            dict.fromkeys(
                (str(row.get("project_id") or project_id), str(row.get("trace_id")))
                for row in result.data
                if row.get("trace_id")
            )
        )
        bounded_user_resolver = getattr(
            builder, "resolve_user_ids_for_trace_identities", None
        )
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryReadState,
            pinned_read_state,
            trajectory_read_state,
        )

        # One read state for the content SQL and its hydration below. A
        # second read could differ (a READY from the fallback probe or a true
        # flag is not latched), and a NOT_READY at hydration time would serve
        # the previews of rows read with pointers. An empty page builds no
        # content SQL and reads no state.
        content_read_state = (
            trajectory_read_state() if trace_ids else TrajectoryReadState.NOT_READY
        )
        try:
            # Reads the pointers only while the store is readable; otherwise
            # this is the dev statement.
            with pinned_read_state(content_read_state):
                content_query, content_params = builder.build_content_query(
                    trace_ids,
                    root_identities=builder.content_root_identities_for_rows(
                        result.data
                    ),
                    include_trajectory=True,
                )
        except ValueError:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        eval_query, eval_params = builder.build_eval_query(trace_ids)
        user_params: dict[str, Any]
        if callable(bounded_user_resolver):
            user_query, user_params = "", {}
        else:
            user_query, user_params = builder.build_user_id_query(trace_ids)

        def _execute_project_version_enrichment(query, params):
            return analytics.execute_ch_query(
                query,
                params,
                timeout_ms=read_deadline.remaining_ms(TRACE_LIST_ENRICHMENT_TIMEOUT_MS),
                settings=TRACE_LIST_READ_SETTINGS,
            )

        tasks: dict[str, tuple[str, dict[str, Any]]] = {}
        if content_query:
            tasks["content"] = (content_query, content_params)
        if eval_query and trace_ids and eval_config_ids:
            tasks["evals"] = (eval_query, eval_params)
        if user_query:
            tasks["users"] = (user_query, user_params)

        enrichment_results: dict[str, Any] = {}
        if tasks or (callable(bounded_user_resolver) and trace_user_identities):
            pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=min(
                    TRACE_LIST_ENRICHMENT_MAX_WORKERS,
                    len(tasks) + int(callable(bounded_user_resolver)),
                )
            )
            future_names = {
                pool.submit(_execute_project_version_enrichment, query, params): name
                for name, (query, params) in tasks.items()
            }
            if callable(bounded_user_resolver) and trace_user_identities:
                user_future = pool.submit(
                    bounded_user_resolver,
                    trace_user_identities,
                    analytics,
                    settings=TRACE_LIST_READ_SETTINGS,
                    timeout_ms_provider=lambda: read_deadline.remaining_ms(
                        TRACE_LIST_ENRICHMENT_TIMEOUT_MS
                    ),
                )
                future_names[user_future] = "users"
            try:
                wait_seconds = read_deadline.remaining_ms() / 1000
                (
                    enrichment_results,
                    user_degradation,
                ) = _collect_trace_enrichment_futures(
                    future_names,
                    timeout_seconds=wait_seconds,
                )
                if user_degradation is not None:
                    logger.warning(
                        "non_observe_trace_list_user_enrichment_degraded",
                        error_type=user_degradation[0],
                        clickhouse_error_code=user_degradation[1],
                        project_id=project_id,
                        project_version_id=str(project_version_id),
                        page_number=page_number,
                    )
                if user_degradation != ("TimeoutError", None):
                    read_deadline.remaining_ms()
            except (concurrent.futures.TimeoutError, ReadDeadlineExceeded) as exc:
                logger.warning(
                    "non_observe_trace_list_enrichment_deadline_exceeded",
                    error_type=type(exc).__name__,
                    project_id=project_id,
                    project_version_id=str(project_version_id),
                    page_number=page_number,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            except Exception as exc:
                logger.warning(
                    "non_observe_trace_list_enrichment_failed",
                    error_type=type(exc).__name__,
                    read_budget_error=is_read_budget_error(exc),
                    project_id=project_id,
                    project_version_id=str(project_version_id),
                    page_number=page_number,
                    exc_info=True,
                )
                if not (is_read_budget_error(exc) or is_clickhouse_query_error(exc)):
                    raise
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

        content_result = enrichment_results.get("content")
        content_rows = content_result.data if content_result is not None else []
        for content_row in content_rows:
            content_row.setdefault("project_id", str(project_id))
        if content_query and not builder.content_root_rows_match(
            result.data, content_rows
        ):
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            CONTENT_STATE_KEY,
            CONTENT_UNAVAILABLE_KEY,
            TrajectoryHydrationUnavailable,
            content_unavailable_sides,
            hydrate_span_dicts,
        )
        from tracer.services.clickhouse.v2.trajectory_refs import (
            analytics_items_query,
        )

        content_keys: tuple[str, ...] = (
            "input",
            "output",
            "trace_tags",
            "attrs_string",
            "attrs_number",
            "attrs_bool",
            "attributes_extra",
        )
        if content_rows:
            try:
                # The state the content SQL was built under, never a new read.
                read_state = content_read_state
                if read_state.projects_pointers:
                    hydrate_span_dicts(
                        content_rows,
                        analytics_items_query(
                            analytics,
                            timeout_ms=lambda: read_deadline.remaining_ms(1_200),
                            base_settings=TRACE_LIST_READ_SETTINGS,
                        ),
                        project_id_fallback=str(project_id),
                        attr_key="attributes_extra",
                        state=read_state,
                        surface="trace_list",
                    )
                    if any(CONTENT_STATE_KEY in r for r in content_rows):
                        content_keys += (CONTENT_STATE_KEY,)
            except TrajectoryHydrationUnavailable as exc:
                logger.warning(
                    "trace_list_trajectory_hydration_unavailable",
                    error_code=exc.code,
                    project_id=str(project_id) if project_id else None,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Trace data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
        merge_content_rows(
            result.data,
            content_rows,
            id_key=("project_id", "trace_id"),
            keys=content_keys
            + (
                # Read only for the simulation call link the recording gate
                # below reads; not served.
                "metadata",
                # Only starts the evidence read; taken off the rows before
                # they are served.
                "has_resource_mark",
            ),
        )

        eval_map = {}
        eval_result = enrichment_results.get("evals")
        if eval_result is not None:
            eval_map = builder.pivot_eval_results(
                [(list(row.values())) for row in eval_result.data],
                list(eval_result.data[0].keys()) if eval_result.data else [],
                # Same type source as session detail and the call drawer.
                output_types={
                    str(config.id): (
                        derive_output_type(config.eval_template)
                        if config.eval_template
                        else None
                    )
                    for config in eval_configs
                },
            )

        user_result = enrichment_results.get("users")
        user_id_map = {
            (
                str(row.get("project_id") or project_id),
                str(row.get("trace_id", "")),
            ): str(row["user_id"])
            for row in (user_result.data if user_result is not None else [])
            if row.get("trace_id") and row.get("user_id")
        }

        # Phase 3: Annotations — fetch from PG Score (unified annotation system)
        try:
            annotation_map = _build_annotation_map_from_scores(
                trace_ids,
                annotation_label_ids,
                label_types,
                analytics=analytics,
                project_id=str(project_id),
                start_date=builder.params.get("start_date"),
                end_date=builder.params.get("end_date"),
            )
        except AnnotationScoreReadBoundExceeded:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        try:
            read_deadline.remaining_ms()
        except ReadDeadlineExceeded:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

        # Build column config
        column_config = get_default_trace_config()
        column_config = update_column_config_based_on_eval_config(
            column_config, eval_configs
        )
        column_config = update_span_column_config_based_on_annotations(
            column_config, annotation_labels, project_id=project_id
        )

        # A trace linked, by any span of it, to a simulation call whose run
        # keeps no recordings is served in strict mode; asked once for the
        # page. Each row's own link is read by the resolver every surface
        # shares, its metadata included where the row carries it, and each
        # row's trace by every physical row of it (``_trace_row_gate``). No
        # list row carries an attachment reference, on any trace.
        from simulate.utils.recording_visibility import (
            without_attachment_attributes,
            without_attachment_references,
        )

        page_attributes = [merged_row_span_attributes(row) for row in result.data]
        page_traces = [
            _trace_row_key(row.get("project_id") or project_id, row.get("trace_id"))
            for row in result.data
        ]
        page_marks = [row.pop("has_resource_mark", None) for row in result.data]
        try:
            recording_gate = _trace_row_gate(
                request,
                page_attributes,
                [row.get("metadata") for row in result.data],
                page_traces,
                read_deadline=read_deadline,
                resource_marks=page_marks,
            )
        except (TraceEvidenceUnavailable, RecordingLookupUnavailable) as exc:
            # No recording verdict for the page (its evidence read or a
            # recording lookup failed): no row is served.
            logger.warning(
                "non_observe_trace_list_recordings_unavailable",
                project_id=project_id,
                project_version_id=str(project_version_id),
                page_number=page_number,
                error_type=type(exc.__cause__ or exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

        # Format response to match existing PG format
        table_data = []
        for row, span_attributes, page_trace in zip(
            result.data, page_attributes, page_traces, strict=True
        ):
            trace_id = str(row.get("trace_id", ""))
            entry = {
                "node_type": row.get("observation_type", ""),
                "trace_id": trace_id,
                "input": bound_observe_list_value(
                    without_attachment_references(row.get("input", ""))
                ),
                "output": bound_observe_list_value(
                    without_attachment_references(row.get("output", ""))
                ),
                "trace_name": row.get("trace_name") or row.get("span_name") or "",
                "start_time": row.get("start_time"),
                "status": row.get("status"),
                "latency": row.get("latency_ms"),
                "total_tokens": row.get("total_tokens"),
                "prompt_tokens": row.get("prompt_tokens"),
                "completion_tokens": row.get("completion_tokens"),
                "cost": row.get("cost"),
                "model": row.get("model"),
                "provider": row.get("provider"),
                "session_id": (
                    None
                    if str(row.get("trace_session_id", "")) == NIL_UUID
                    else row.get("trace_session_id")
                ),
                "tags": _trace_list_row_tags(row),
                "user_id": user_id_map.get(
                    (str(row.get("project_id") or project_id), trace_id)
                ),
            }
            unavailable = content_unavailable_sides(row)
            if unavailable:
                # The stored preview is shown and marked as not the full content.
                entry[CONTENT_UNAVAILABLE_KEY] = unavailable

            # Add eval metrics matching PG format
            trace_evals = eval_map.get(trace_id, {})
            for config in eval_configs:
                config_id = str(config.id)
                if config_id not in trace_evals:
                    continue
                flatten_eval_score_into_entry(
                    entry,
                    config_id,
                    trace_evals[config_id],
                    eval_output_type_for_config(config),
                )

            # Add annotations
            trace_annotations = annotation_map.get(trace_id, {})
            for label in annotation_labels:
                label_id = str(label.id)
                if label_id in trace_annotations:
                    entry[label_id] = trace_annotations[label_id]

            # Root-span attributes for custom columns (typed maps + attributes_extra)
            flatten_span_attributes_into_entry(
                entry, row, recording_gate.attributes(span_attributes, page_trace)
            )
            recording_gate.payload(entry, span_attributes, page_trace)

            # A list row serves no attachment reference, in any column.
            table_data.append(without_attachment_attributes(entry))

        metadata = {"total_rows": total_count}
        if bounded_page is not None:
            total_rows_is_lower_bound = not (
                bounded_page.complete and not bounded_page.has_more
            )
            metadata.update(
                {
                    "total_rows_is_lower_bound": total_rows_is_lower_bound,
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
        ) and exact_total_explicitly_required(request, query_params):
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        response = {
            "column_config": column_config,
            "metadata": metadata,
            "table": _sanitize_nonfinite_floats(table_data),
        }
        if aggregates is not None:
            response["aggregates"] = aggregates

        return self._gm.success_response(response)

    # ------------------------------------------------------------------
    # Agent Graph — aggregate topology visualization
    # ------------------------------------------------------------------

    @validated_request(
        read_post=True,
        query_serializer=TraceAgentGraphQuerySerializer,
        responses={
            200: TraceAgentGraphResponseSerializer,
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get", "post"])
    def agent_graph(self, request, *args, **kwargs):
        """Return one cached exact Agent Graph.

        ``edges`` are parent-to-child topology transitions. ``path_edges`` link
        adjacent children of one parent, ordered by start time, when the first
        ended at or before the next started. They are marked ``observed_start_order``:
        observed sibling order, not recorded causality, and they carry no usage
        metrics.
        """
        project_id = None
        try:
            query = request.validated_query_data
            project_id = str(query["project_id"])
            if getattr(request, "workspace", None) is None:
                # The graph is served only from exact snapshots, which are
                # kept per workspace; a request with no workspace schedules
                # none and is answered at once.
                return self._gm.bad_request(
                    "Select a workspace to view the agent graph"
                )
            project = (
                _project_queryset_for_request(request).filter(id=project_id).first()
            )
            if not project:
                return self._gm.bad_request("Project not found")

            filters = bind_request_my_annotations_principal(
                request,
                list(query.get("filters") or []),
            )
            # The graph over a list opened from a topic is of its traces, as
            # the chart in its place is.
            if holds_topic(filters):
                return self._gm.bad_request("Filter column is not valid")
            filters = [
                *filters,
                *chart_topic_filters(request, project_id, query.get("topic")),
            ]
            refresh = bool(query.get("refresh", False))
            tenant_scope = {}
            if getattr(project, "organization_id", None):
                tenant_scope["organization_id"] = str(project.organization_id)
            if getattr(request, "workspace", None):
                tenant_scope["workspace_id"] = str(request.workspace.id)

            result = fetch_agent_graph_ch(
                project_id=project_id,
                filters=filters,
                refresh=refresh,
                observe_type=query["observe_type"],
                **tenant_scope,
            )
            return self._gm.success_response(result)

        except TopicTooLarge as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, exc.message, code=exc.code
            )
        except (UnsupportedFilterShapeError, FilterPrincipalContextError):
            return self._gm.bad_request("Agent graph filter configuration is invalid")
        except Exception as exc:
            if is_clickhouse_api_read_unavailable_error(exc):
                logger.warning(
                    "agent_graph_query_unavailable",
                    project_id=str(project_id or ""),
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Agent graph data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            logger.exception(
                "agent_graph_request_failed",
                project_id=str(project_id or ""),
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Agent graph data could not be loaded",
                code="server_error",
            )

    @swagger_auto_schema(
        responses={
            200: openapi.Response(
                "Paginated trace list.",
                TraceListPaginatedResponseSerializer,
                headers={
                    TRACE_LIST_RECORDING_WITHHELD_HEADER: openapi.Schema(
                        type=openapi.TYPE_STRING,
                        description=(
                            "Present and set to 'true' when the recording-visibility "
                            "check could not complete and URLs were withheld from "
                            "unverified rows in fail-closed strict mode."
                        ),
                    )
                },
            ),
            503: ApiErrorResponseSerializer,
        }
    )
    @bounded_list_request(
        wall_ms=TRACE_LIST_WALL_DEADLINE_MS,
        resource="trace_rows",
        unavailable_message="Trace data is temporarily unavailable. Please retry.",
        page_read_alias=lambda view: view.get_queryset().db,
    )
    def list(self, request, *args, **kwargs):
        # A row of a trace linked, by any span of it, to a simulation call
        # whose run keeps no recordings is served in strict mode, as the trace
        # detail serves its header (``_withhold_trace_rows``). Where the gate
        # fails or does not finish within its short wall, every unverified row
        # of the page is served in strict mode, with no URL at all, instead of
        # no page, and the response carries a body flag and a response header.
        # The whole request runs under one wall: the page's Postgres reads, on
        # the connection they are routed to, are stopped at what is left of
        # it (``page_read_alias``), and the gate gets at most its own shorter
        # budget (``TRACE_LIST_RECORDING_GATE_WALL_MS``) within what is left.
        # (No docstring: it would become the API description.)
        read_deadline = kwargs.pop("read_deadline")
        response = super().list(request, *args, **kwargs)
        data = response.data
        rows = data.get("results") if isinstance(data, dict) else data
        try:
            self._withhold_trace_rows(
                request,
                rows,
                read_deadline=read_deadline,
                gate_wall_ms=TRACE_LIST_RECORDING_GATE_WALL_MS,
                use_failure_backoff=True,
            )
        except TraceRowRecordingsUnavailable as exc:
            # No verdict: fail closed by withholding unverified rows, not the
            # page, and mark the response so callers can tell it apart from
            # full data.
            clear_keys = exc.clear_trace_keys
            for row in rows or ():
                if not isinstance(row, dict):
                    continue
                row_key = (
                    trace_evidence_key(row["project"], row["id"])
                    if row.get("project") and row.get("id")
                    else None
                )
                if row_key is not None and row_key in clear_keys:
                    continue
                strict_mode_payload(row)
            if isinstance(data, dict):
                data[TRACE_LIST_RECORDING_WITHHELD_FIELD] = True
            response[TRACE_LIST_RECORDING_WITHHELD_HEADER] = "true"
        _serve_trace_rows_without_attachments(rows)
        return response

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        if isinstance(response.data, dict):
            try:
                self._withhold_trace_rows(request, [response.data])
            except TraceRowRecordingsUnavailable:
                # The trace is saved, and a retry would create a second one:
                # answer with it, in strict mode.
                strict_mode_payload(response.data)
            _serve_trace_rows_without_attachments([response.data])
        return response

    def update(self, request, *args, **kwargs):
        # Check recording visibility before writing so a project move or
        # metadata replacement still honours the trace's prior provenance.
        from tracer.services.simulation_recordings import (
            strict_mode_payload,
            strict_mode_value,
        )

        instance = self.get_object()
        pre_project_id = str(instance.project_id) if instance.project_id else None
        pre_metadata = instance.metadata
        pre_row = {
            "id": str(instance.id),
            "project": pre_project_id,
            "metadata": pre_metadata,
        }
        try:
            pre_withheld = self._is_trace_row_withheld(request, pre_row)
        except TraceRowRecordingsUnavailable:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace data is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

        response = super().update(request, *args, **kwargs)
        if pre_withheld:
            instance.refresh_from_db()
            post_project_id = str(instance.project_id) if instance.project_id else None
            if post_project_id != pre_project_id or instance.metadata != pre_metadata:
                instance.input = strict_mode_value(instance.input)
                instance.output = strict_mode_value(instance.output)
                instance.metadata = strict_mode_value(instance.metadata)
                instance.error = strict_mode_value(instance.error)
                instance.save(update_fields=["input", "output", "metadata", "error"])
                # The ClickHouse copy was written with the values just replaced.
                mirror_traces_on_commit([instance.id])
            if isinstance(response.data, dict):
                strict_mode_payload(response.data)
        elif isinstance(response.data, dict):
            try:
                self._withhold_trace_rows(request, [response.data])
            except TraceRowRecordingsUnavailable:
                # The change is saved: answer with the trace, in strict mode.
                strict_mode_payload(response.data)
        if isinstance(response.data, dict):
            _serve_trace_rows_without_attachments([response.data])
        return response

    def _is_trace_row_withheld(self, request, row) -> bool:
        from tracer.services.simulation_recordings import (
            request_organization,
            request_recording_memo,
            trace_header_is_withheld,
        )

        deadline = ReadDeadline.start(TRACE_ROW_RECORDING_GATE_WALL_MS)
        try:
            with bounded_list_postgres_reads(deadline):
                withheld = trace_header_is_withheld(
                    request_organization(request),
                    row,
                    _trace_evidence_execute,
                    request_recording_memo(request),
                    deadline=deadline,
                )
            deadline.remaining_ms(floor_ms=1)
            return withheld
        except Exception as exc:  # noqa: BLE001 - re-raised unless unavailable
            if not (
                isinstance(exc, (DatabaseError, TraceEvidenceUnavailable))
                or is_clickhouse_api_read_unavailable_error(exc)
            ):
                raise
            logger.warning(
                "trace_row_recordings_unavailable",
                error_type=type(exc).__name__,
            )
            raise TraceRowRecordingsUnavailable(
                "trace row recordings unavailable"
            ) from exc

    def _withhold_trace_rows(
        self,
        request,
        rows,
        read_deadline: ReadDeadline | None = None,
        *,
        gate_wall_ms: int | None = None,
        use_failure_backoff: bool = False,
    ):
        """Serve serialized trace rows in strict mode where their trace is
        withheld (``withhold_trace_headers``), under one wall: what is left
        of ``read_deadline`` where it is given, never more than
        ``TRACE_ROW_RECORDING_GATE_WALL_MS`` or ``gate_wall_ms``.

        Each row's trace is decided by every physical row of it, with the
        evidence read of the rows' traces, read once for the page; each
        ClickHouse statement is sent with its own settings
        (``_trace_evidence_execute``) and what is left of the gate's wall as
        its server-side execution cap. Where the read runs, a row whose trace
        has no row in the trace store is served in strict mode too. No
        Postgres lookup starts after the wall, and each runs under its own
        statement timeout. A read that fails or runs out of time, or a gate
        that ends past the wall, raises ``TraceRowRecordingsUnavailable``: no
        verdict is reached, so the caller serves unverified rows in strict
        mode or not at all. With ``use_failure_backoff``, a failure sets a
        short per-org/project backoff so consecutive pages skip the failing
        read immediately. Changes the rows in place.
        """
        from tracer.services.simulation_recordings import (
            request_organization,
            request_recording_memo,
            withhold_trace_headers,
        )

        rows = [row for row in rows or () if isinstance(row, dict)]
        if not rows:
            return
        wall_ms = TRACE_ROW_RECORDING_GATE_WALL_MS
        if gate_wall_ms is not None:
            wall_ms = min(wall_ms, int(gate_wall_ms))
        if read_deadline is not None:
            wall_ms = read_deadline.remaining_ms(wall_ms, floor_ms=1)
        deadline = ReadDeadline.start(wall_ms)

        organization = request_organization(request)
        backoff_keys = (
            _recording_gate_backoff_keys(organization, rows)
            if use_failure_backoff
            else ()
        )

        def _check_backoff() -> None:
            if _recording_gate_in_backoff(backoff_keys):
                raise _TraceRowRecordingGateBackedOff(
                    "trace row recording gate in backoff"
                )

        # A caller passing ``read_deadline`` runs under ``bounded_list_request``,
        # whose reads stop at the request wall (a gate past its own wall is
        # unavailable all the same, below). A second policy on that connection
        # would hold a transaction open across the gate's ClickHouse reads.
        postgres_reads = (
            contextlib.nullcontext()
            if read_deadline is not None
            else bounded_list_postgres_reads(deadline)
        )
        withhold_kwargs: dict[str, Any] = {"deadline": deadline}
        if backoff_keys:
            withhold_kwargs["before_read"] = _check_backoff
        try:
            with postgres_reads:
                withhold_trace_headers(
                    organization,
                    rows,
                    _trace_evidence_execute,
                    request_recording_memo(request),
                    **withhold_kwargs,
                )
            deadline.remaining_ms(floor_ms=1)
        except Exception as exc:  # noqa: BLE001 - re-raised unless unavailable
            if not (
                isinstance(
                    exc,
                    (DatabaseError, TraceEvidenceUnavailable, ReadDeadlineExceeded),
                )
                or is_clickhouse_api_read_unavailable_error(exc)
            ):
                raise
            backed_off = isinstance(exc, _TraceRowRecordingGateBackedOff)
            if backoff_keys and not backed_off:
                _remember_recording_gate_failure(backoff_keys)
            logger.warning(
                "trace_row_recordings_unavailable",
                error_type=type(exc).__name__,
                backoff_active=backed_off,
            )
            clear_trace_keys = (
                exc.clear_trace_keys
                if isinstance(exc, RecordingLookupUnavailable)
                else frozenset()
            )
            raise TraceRowRecordingsUnavailable(
                "trace row recordings unavailable",
                clear_trace_keys=clear_trace_keys,
            ) from exc


class UsersView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @staticmethod
    def _requested_columns_for_request(request, query_data):
        """Restore the omitted-vs-explicit-empty distinction after validation."""

        if "requested_columns" not in getattr(
            getattr(request, "validated_query_serializer", None),
            "initial_data",
            request.query_params,
        ):
            return None
        return query_data.get("requested_columns", [])

    @validated_request(
        read_post=True,
        query_serializer=UsersQuerySerializer,
        responses={
            200: UsersResponseSerializer,
            **ERROR_RESPONSES,
            422: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
        # `export=true` returns text/csv; list returns JSON.
        produces=["application/json", "text/csv"],
    )
    def get(self, request, *args, **kwargs):
        """
        List traces filtered by project ID with optimized queries.
        """
        # Thin transport layer: deserialize the request, resolve the
        # request-scoped allowed projects, then delegate all query/enrichment/
        # CSV work to UsersListManager (export=true streams CSV; else JSON).
        try:
            query_data = request.validated_query_data

            # Serializer is BooleanField(default=False), so this is already a bool.
            export = query_data.get("export", False)
            search = query_data.get("search", "")

            try:
                page_size = int(query_data.get("page_size", 30))
                current_page = int(query_data.get("current_page_index", 0))
            except (ValueError, TypeError):
                page_size = 10
                current_page = 0

            cursor_token = query_data.get("cursor")
            cursor_requested = bool(cursor_token or query_data.get("cursor_mode"))
            if (export or cursor_requested) and query_data.get("sort_params"):
                return self._gm.custom_error_response(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    (
                        "Sorted user exports are unavailable; clear the sort and retry."
                        if export
                        else "Sorted user pages require numbered pagination."
                    ),
                    code="cursor_sort_unsupported",
                )

            # Workspace isolation is request-bound, so resolve the allowed
            # projects here and pass the plain list to the manager (CH25: the
            # curated source has no workspace_id column to filter on).  The
            # same read supplies each project's display name: a Users row is
            # one user within one project, and the row names that project.
            try:
                organization = _get_request_organization(request)
            except ValueError:
                return self._gm.custom_error_response(
                    status.HTTP_403_FORBIDDEN, "A current organization is required."
                )
            allowed_projects = {
                str(pid): name
                for pid, name in _project_queryset_for_request(request).values_list(
                    "id", "name"
                )
            }
            manager = UsersListManager(
                organization_id=str(organization.id),
                allowed_project_ids=list(allowed_projects),
                project_names=allowed_projects,
                project_id=query_data.get("project_id") or None,
                search=search.strip() if search else None,
                filters=query_data.get("filters", []),
                sort_params=query_data.get("sort_params", []),
                # Preserve the pre-projection API contract when the parameter
                # is omitted, while retaining an explicit ``[]`` as the
                # projection-aware opt-out.  The serializer default alone
                # cannot distinguish those two wire representations.
                requested_columns=self._requested_columns_for_request(
                    request, query_data
                ),
                attribute_keys=query_data.get("attribute_keys", []),
            )

            if export:
                # Finish the finite cursor read before publishing HTTP 200.
                # Read-budget/ClickHouse failures can then remain sanitized
                # retryable responses instead of header-only CSV downloads.
                # The export is not a list page: it keeps filling its bounded
                # page instead of stopping at the cursor page wall.
                cursor_read = manager.list_cursor_payload(
                    page_size=USER_EXPORT_PAGE_SIZE,
                    cursor=None,
                    page_wall=False,
                )
                response = IncrementalStreamingHttpResponse(
                    # Sending stops once the requester leaves the organization.
                    stream_while_member(
                        manager.iter_export_csv(cursor_read=cursor_read),
                        request,
                        organization,
                    ),
                    content_type="text/csv",
                )
                response["Content-Disposition"] = "attachment"
                return response

            if cursor_requested:
                cursor_scope = cursor_scope_for_request(
                    request,
                    project_ids=manager.scoped_project_ids,
                )
                cursor_query = {
                    "project_id": str(query_data.get("project_id") or ""),
                    "search": manager.search or "",
                    "filters": manager.filters,
                    "sort_params": manager.sort_params,
                }
                cursor_state = None
                if cursor_token:
                    cursor_state = decode_list_cursor(
                        cursor_token,
                        resource="observe_users",
                        scope=cursor_scope,
                        query=cursor_query,
                        page_size=page_size,
                    )
                cursor_read = manager.list_cursor_payload(
                    page_size=page_size,
                    cursor=cursor_state,
                )
                next_cursor = None
                if cursor_read.has_more:
                    if cursor_read.checkpoint_order is None:
                        raise RuntimeError(
                            "user cursor page omitted its scan checkpoint"
                        )
                    next_cursor = encode_list_cursor(
                        resource="observe_users",
                        scope=cursor_scope,
                        query=cursor_query,
                        page_size=page_size,
                        window_start=cursor_read.window_start,
                        window_end=cursor_read.window_end,
                        order=cursor_read.checkpoint_order,
                        seen_rows=cursor_read.seen_rows,
                    )
                payload = dict(cursor_read.payload)
                payload["next_cursor"] = next_cursor
                payload["next_cursor_fingerprint"] = list_cursor_boundary_fingerprint(
                    next_cursor
                )
                return self._gm.success_response(payload)

            payload = manager.list_payload(
                page_size=page_size, current_page=current_page
            )
            return self._gm.success_response(payload)

        except ListCursorError as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, str(exc), code=exc.code
            )
        except UnsupportedBoundedUserListQuery:
            if not query_data.get("sort_params"):
                # Raw-span, eval/annotation and derived-metric filters decide
                # membership after the page is read, so a numbered OFFSET page
                # cannot be exact. The cursor contract (the UI's) serves them.
                return self._gm.custom_error_response(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    get_error_message("USER_FILTER_REQUIRES_CURSOR"),
                    code=ApiErrorCode.USER_FILTER_REQUIRES_CURSOR,
                )
            # A globally sorted page over a derived metric requires evaluating
            # every matching user before LIMIT.  The bounded cursor path cannot
            # preserve that contract, so fail explicitly instead of leaking a
            # programming-style 500 or silently returning a page-local sort.
            return self._gm.custom_error_response(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "This user sort is not available for the selected filters. Clear the sort and retry.",
                code="user_sort_unsupported",
            )
        except _TRAJECTORY_READ_ERRORS:
            raise  # 503 (Retry-After when retryable) from the global handler
        except Exception as exc:
            if is_clickhouse_api_read_unavailable_error(exc):
                logger.warning(
                    "users_list_query_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "User data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            logger.exception("users_list_failed", error_type=type(exc).__name__)
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "User data could not be loaded",
                code="server_error",
            )

    post = get


class GetUserCodeExampleView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={200: UserCodeExampleResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request, *args, **kwargs):
        project_name = "New Project"
        project_id = request.GET.get("project_id")
        if project_id:
            project = get_object_or_404(
                _project_queryset_for_request(request), id=project_id
            )
            project_name = project.name
            project_type = project.trace_type
            if project_type != "observe":
                return self._gm.bad_request("Project type must be 'observe'.")

        # JSON's ASCII mode splits non-BMP characters into surrogate pairs,
        # which Python literals do not recombine. Escape Unicode using Python's
        # codec after JSON has safely quoted the ordinary string characters.
        project_name_literal = (
            json.dumps(project_name, ensure_ascii=False)
            .encode("ascii", "backslashreplace")
            .decode("ascii")
        )
        # Off Future AGI Cloud, point the SDK at this install's API and
        # collector before register() runs.
        url_lines = sdk_url_lines("Python")
        os_import = "import os\n" if url_lines else ""
        url_block = f"{url_lines}\n" if url_lines else ""
        code_example = f"""{os_import}import openai
from fi_instrumentation import FITracer, register, using_attributes
from fi_instrumentation.fi_types import ProjectType
from traceai_openai import OpenAIInstrumentor

{url_block}trace_provider = register(
    project_type=ProjectType.OBSERVE,
    project_name={project_name_literal},
)

tracer = FITracer(trace_provider.get_tracer(__name__))
OpenAIInstrumentor().instrument(tracer_provider=trace_provider)

client = openai.OpenAI()

with using_attributes(
    session_id="new-session",
    user_id="newuser@example.com",
):
    response = client.chat.completions.create(
        model="gpt-6.1-terra",
        messages=[{{"role": "user", "content": "Write a haiku."}}],
    )
        """
        return self._gm.success_response(code_example)


def _resolve_recorded_experiment_trace(request, trace_id):
    if not trace_id:
        return None
    try:
        org = _get_request_organization(request)
    except ValueError:
        return None
    from model_hub.services.experiment_run_traces import (
        resolve_recorded_trace_detail,
    )
    from tracer.utils.request_authority import project_workspace_scope_q

    dataset_scope_q = project_workspace_scope_q(
        request, project_prefix="run__dataset_version__dataset__"
    )
    return resolve_recorded_trace_detail(
        trace_id=str(trace_id),
        organization_id=org.id,
        dataset_scope_q=dataset_scope_q,
    )
