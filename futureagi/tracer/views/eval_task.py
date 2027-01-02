import copy
import json
import math
import uuid as uuid_module
from collections import Counter, defaultdict
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from functools import wraps
from itertools import islice
from typing import Any

import structlog
from django.conf import settings
from django.db import DatabaseError, connection, models, transaction
from django.db.models import (
    Count,
    Exists,
    F,
    Func,
    Max,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Sum,
    Value,
)
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce, Collate, Left, Length, NullIf
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers
from rest_framework import status as drf_status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.fields import DateTimeField
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.utils.urls import replace_query_param
from rest_framework.viewsets import ModelViewSet

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization_membership import (
    OrganizationMembership,
    org_admin_q,
)
from agentcc.permissions import RefusesSupportWritesMixin
from evaluations.ran_on import ran_on_label
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.eval_input_validation import (
    PARTIAL_INPUT_MESSAGE,
    PARTIAL_INPUT_WARNING_TYPE,
)
from tfc.routers import primary_required
from tfc.temporal.eval_tasks.client import (
    signal_pause_eval_task_workflow,
    start_eval_task_workflow_sync,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiErrorResponseSerializer,
    EmptyRequestSerializer,
)
from tfc.utils.base_viewset import BaseModelViewSetMixin, reads_every_workspace_of
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import (
    RESUMABLE_TASK_STATUSES,
    EvalTask,
    EvalTaskLogger,
    EvalTaskStatus,
    RowType,
    RunType,
)
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.selectors.eval_tasks.scope import (
    eval_tasks_in_scope,
    project_workspace_scope_q,
    public_eval_config_scope,
)
from tracer.serializers.eval_task import (
    EVAL_TASK_USAGE_MAX_PAGE,
    EditEvalTaskSerializer,
    EvalTaskCreateResponseSerializer,
    EvalTaskDeleteRequestSerializer,
    EvalTaskDetailsQuerySerializer,
    EvalTaskDetailsResponseSerializer,
    EvalTaskDetailsSamplingPolicySerializer,
    EvalTaskIdQuerySerializer,
    EvalTaskListQuerySerializer,
    EvalTaskListWithProjectNameQuerySerializer,
    EvalTaskLogsResponseSerializer,
    EvalTaskMessageResponseSerializer,
    EvalTaskResumeQuerySerializer,
    EvalTaskSerializer,
    EvalTaskUpdateRequestSerializer,
    EvalTaskUpdateResponseSerializer,
    EvalTaskUsageQuerySerializer,
    EvalTaskUsageResponseSerializer,
)
from tracer.serializers.eval_task_conditions import (
    lock_task_graph,
    validate_run_condition,
)
from tracer.services.analysis_retention import end_instant_runs
from tracer.services.clickhouse.read_budget import ReadDeadline, ReadDeadlineExceeded
from tracer.services.eval_tasks.config_hash import resolved_config_hash
from tracer.services.eval_tasks.dataset_source import SOURCE_TYPE_DATASET
from tracer.services.eval_tasks.edit_options import validate_edit_action
from tracer.services.eval_tasks.entries import (
    soft_delete_eval_results,
    soft_delete_live,
)
from tracer.services.eval_tasks.sampling.policy import (
    InvalidSamplingPolicy,
    population_changed,
)
from tracer.services.eval_tasks.sampling.semantics import validate_fresh_run
from tracer.services.filter_principal_context import (
    FilterPrincipalContextError,
    bind_request_my_annotations_principal,
)
from tracer.services.postgres_read_policy import application_postgres_reads
from tracer.utils.eval import (
    GROUND_TRUTH_NOT_APPLIED_MESSAGE,
    GROUND_TRUTH_NOT_APPLIED_WARNING_TYPE,
)
from tracer.utils.filters import FilterEngine
from tracer.utils.helper import get_default_eval_task_config
from tracer.views.custom_eval_config import (
    live_linked_task_ids,
    validated_config_update,
)
from tracer.views.eval_sampling import SamplingPreviewMixin

logger = structlog.get_logger(__name__)


class _EvalTaskCreateFailure(Exception):
    """Local create/start failure carrying only a bounded exception type name."""

    def __init__(self, error_type: str):
        self.error_type = error_type[:80]
        super().__init__(self.error_type)


@contextmanager
def _normalize_eval_task_create_failure(*, preserve_validation_errors: bool):
    """Expose only bounded failure metadata to create's local handlers."""
    try:
        yield
    except Exception as exc:
        # Validation remains client-facing only in the precommit path.
        if preserve_validation_errors and isinstance(
            exc, (ValidationError, FilterPrincipalContextError)
        ):
            raise
        raise _EvalTaskCreateFailure(type(exc).__name__) from None


class _RegexpReplace(Func):
    """
    PostgreSQL `regexp_replace(string, pattern, replacement, flags)`.

    Used by get_eval_task_logs to normalize raw error strings inside the
    database so we can GROUP BY a canonical form and collapse thousands of
    near-duplicate errors (which only differ by span UUID) into a small
    set of distinct error groups.

    `output_field` is set explicitly because Django can't infer the
    result type when mixing a TextField source (`eval_explanation`) with
    Value() literal CharFields — it raises "Expression contains mixed
    types: TextField, CharField" otherwise.
    """

    function = "regexp_replace"
    arity = 4
    output_field = models.TextField()


_USAGE_DETAIL_TEXT_MAX_CHARS = settings.EVAL_TASK_USAGE_DETAIL_TEXT_MAX_CHARS
_USAGE_JSON_PREVIEW_MAX_CHARS = settings.EVAL_TASK_USAGE_JSON_PREVIEW_MAX_CHARS
_USAGE_MAPPING_PATH_LIMIT = settings.EVAL_TASK_USAGE_MAPPING_PATH_LIMIT
_USAGE_MAPPING_ENTRY_LIMIT = settings.EVAL_TASK_USAGE_MAPPING_ENTRY_LIMIT
_USAGE_MAPPING_JSON_MAX_CHARS = settings.EVAL_TASK_USAGE_MAPPING_JSON_MAX_CHARS
_USAGE_OMITTED_FIELDS_LIMIT = settings.EVAL_TASK_USAGE_OMITTED_FIELDS_LIMIT
_USAGE_AGGREGATION_JSON_MAX_CHARS = settings.EVAL_TASK_USAGE_AGGREGATION_JSON_MAX_CHARS
_USAGE_AGGREGATION_JSON_MAX_UNITS = settings.EVAL_TASK_USAGE_AGGREGATION_JSON_MAX_UNITS
_EVAL_TASK_ERROR_TEXT_MAX_CHARS = settings.EVAL_TASK_ERROR_TEXT_MAX_CHARS
_EVAL_TASK_WARNING_KEY_LIMIT = settings.EVAL_TASK_WARNING_KEY_LIMIT
_EVAL_TASK_WARNING_KEY_MAX_CHARS = settings.EVAL_TASK_WARNING_KEY_MAX_CHARS
_EVAL_TASK_WARNING_MESSAGE_MAX_CHARS = settings.EVAL_TASK_WARNING_MESSAGE_MAX_CHARS
_EVAL_TASK_LIST_COMPATIBILITY_SCAN_LIMIT = (
    settings.EVAL_TASK_LIST_COMPATIBILITY_SCAN_LIMIT
)
_EVAL_TASK_LIST_COMPATIBILITY_RELATION_LIMIT = (
    settings.EVAL_TASK_LIST_COMPATIBILITY_RELATION_LIMIT
)
_EVAL_TASK_LIST_WALL_MS = settings.INTERACTIVE_READ_DEFAULT_WALL_MS
_EVAL_TASK_ROOT_MAX_PAGE_SIZE = settings.INTERACTIVE_READ_DEFAULT_MAX_PAGE_SIZE
_EVAL_TASK_LIST_MAX_OFFSET = settings.EVAL_TASK_LIST_MAX_OFFSET
_EVAL_TASK_LIST_DEFAULT_PAGE_SIZE = settings.EVAL_TASK_LIST_DEFAULT_PAGE_SIZE
_EVAL_TASK_LIST_WITH_PROJECT_DEFAULT_PAGE_SIZE = (
    settings.EVAL_TASK_LIST_WITH_PROJECT_DEFAULT_PAGE_SIZE
)
_EVAL_TASK_LIST_MAX_RESPONSE_UNITS = (
    settings.INTERACTIVE_READ_DEFAULT_MAX_RESPONSE_UNITS
)
_EVAL_TASK_LIST_COMPATIBILITY_FILTER_UNITS = (
    settings.EVAL_TASK_LIST_COMPATIBILITY_FILTER_UNITS
)
_EVAL_TASK_ROOT_JSON_PREFLIGHT_UNITS = settings.EVAL_TASK_ROOT_JSON_PREFLIGHT_UNITS
# The EvalLogger column that names an entry's target, per task row type. A task
# materializes one entry per (target, eval), so its targets are the distinct
# values here, not its entries. Trace entries also carry the root span id, so
# they count by trace.
_EVAL_TASK_TARGET_FIELD = {
    RowType.SPANS: "observation_span_id",
    RowType.VOICE_CALLS: "observation_span_id",
    RowType.TRACES: "trace_id",
    RowType.SESSIONS: "trace_session_id",
}


class _EvalTaskPageNumberPagination(ExtendedPageNumberPagination):
    """Bound the legacy root list route's caller-controlled ``limit``."""

    max_page_size = _EVAL_TASK_ROOT_MAX_PAGE_SIZE

    def get_schema_operation_parameters(self, view):
        parameters = super().get_schema_operation_parameters(view)
        for parameter in parameters:
            schema = parameter.get("schema", {})
            if parameter.get("name") == self.page_query_param:
                schema["minimum"] = 1
                parameter["description"] = (
                    "A one-based page number. Deep pages whose offset exceeds "
                    f"{_EVAL_TASK_LIST_MAX_OFFSET} are rejected."
                )
            elif parameter.get("name") == self.page_size_query_param:
                schema.update(
                    {
                        "minimum": 1,
                        "maximum": self.max_page_size,
                        "default": self.page_size,
                    }
                )
        return parameters


class _BoundedEvalTaskListQuerySerializer(EvalTaskListQuerySerializer):
    page_size = serializers.IntegerField(
        required=False,
        default=_EVAL_TASK_LIST_DEFAULT_PAGE_SIZE,
        min_value=1,
        max_value=_EVAL_TASK_ROOT_MAX_PAGE_SIZE,
    )
    source_type = serializers.ChoiceField(choices=[SOURCE_TYPE_DATASET], required=False)


class _BoundedEvalTaskListWithProjectNameQuerySerializer(
    EvalTaskListWithProjectNameQuerySerializer
):
    page_size = serializers.IntegerField(
        required=False,
        default=_EVAL_TASK_LIST_WITH_PROJECT_DEFAULT_PAGE_SIZE,
        min_value=1,
        max_value=_EVAL_TASK_ROOT_MAX_PAGE_SIZE,
    )


class _EvalTaskListRowResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_null=True)
    project_name = serializers.CharField(required=False)
    status = serializers.CharField(allow_null=True)
    failure_reason = serializers.CharField(allow_null=True, required=False)
    run_type = serializers.CharField(allow_null=True)
    row_type = serializers.CharField(allow_null=True)
    filters_applied = serializers.JSONField(allow_null=True)
    created_at = serializers.DateTimeField()
    evals_applied = serializers.ListField(child=serializers.CharField(allow_null=True))
    sampling_rate = serializers.FloatField(allow_null=True)
    # Cohort tasks keep sampling_rate at its default; the policy is the truth.
    sampling_policy = EvalTaskDetailsSamplingPolicySerializer(
        allow_null=True, required=False
    )
    last_run = serializers.DateTimeField(allow_null=True)


class _EvalTaskListResultResponseSerializer(serializers.Serializer):
    metadata = serializers.DictField(child=serializers.IntegerField(min_value=0))
    table = _EvalTaskListRowResponseSerializer(many=True)
    config = serializers.ListField(child=serializers.JSONField())


class _EvalTaskListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = _EvalTaskListResultResponseSerializer()


class EvalTaskCompatibilityScopeTooBroad(Exception):
    """The exact Python compatibility filter would exceed its bounded scan."""


class EvalTaskPageDepthExceeded(Exception):
    """A numbered page would require an excessive OFFSET scan."""


class EvalTaskResponseTooLarge(Exception):
    """A finite page still exceeds the interactive response budget."""


def _validate_eval_task_page_depth(page_number, page_size):
    if int(page_size) > _EVAL_TASK_ROOT_MAX_PAGE_SIZE:
        raise EvalTaskResponseTooLarge
    offset = int(page_number) * int(page_size)
    if offset > _EVAL_TASK_LIST_MAX_OFFSET:
        raise EvalTaskPageDepthExceeded
    return offset


def _ensure_eval_task_response_bounded(value):
    """Conservatively bound renderer work without constructing a second JSON copy."""

    remaining = _EVAL_TASK_LIST_MAX_RESPONSE_UNITS
    stack = [value]
    while stack:
        item = stack.pop()
        if item is None or isinstance(item, bool):
            remaining -= 4
        elif isinstance(item, str):
            # One Unicode code point needs at most four UTF-8 bytes.
            remaining -= 4 * len(item) + 2
        elif isinstance(item, int | float):
            remaining -= 32
        elif isinstance(item, dict):
            remaining -= 2 + 2 * len(item)
            for key, child in item.items():
                remaining -= 4 * len(str(key)) + 2
                stack.append(child)
        elif isinstance(item, list | tuple):
            remaining -= 2 + len(item)
            stack.extend(item)
        else:
            remaining -= 4 * len(str(item)) + 2
        if remaining < 0:
            raise EvalTaskResponseTooLarge


def _bounded_eval_task_compatibility_rows(queryset):
    """Materialize at most one bounded compatibility-filter candidate set.

    A few legacy filters intentionally retain Python ``FilterEngine`` semantics
    (notably Unicode case folding and arbitrary result-dict fields).  They
    cannot be translated exactly to PostgreSQL, but they must not turn a page
    request into an unbounded table read.  Fetch one sentinel row beyond the
    cap and fail closed before serialization when the scope is too broad.
    """

    # Clear the broad relation prefetch and avoid hydrating large JSON fields
    # that the compatibility result table never emits. ``filters`` remains
    # selected because it is part of the public row.
    if hasattr(queryset, "prefetch_related") and hasattr(queryset, "only"):
        queryset = queryset.prefetch_related(None).only(
            "id",
            "project_id",
            "project__id",
            "project__name",
            "name",
            "status",
            "failure_reason",
            "run_type",
            "row_type",
            "filters",
            "created_at",
            "sampling_rate",
            "sampling_policy",
            "last_run",
        )
    if hasattr(queryset, "annotate") and hasattr(queryset, "values_list"):
        preflight = list(
            queryset.annotate(
                _compat_filter_chars=Coalesce(
                    Length(Cast("filters", output_field=models.TextField())),
                    Value(0),
                )
            ).values_list("id", "_compat_filter_chars")[
                : _EVAL_TASK_LIST_COMPATIBILITY_SCAN_LIMIT + 1
            ]
        )
        if len(preflight) > _EVAL_TASK_LIST_COMPATIBILITY_SCAN_LIMIT:
            raise EvalTaskCompatibilityScopeTooBroad
        if (
            sum(4 * int(filter_chars or 0) for _task_id, filter_chars in preflight)
            > _EVAL_TASK_LIST_COMPATIBILITY_FILTER_UNITS
        ):
            raise EvalTaskResponseTooLarge
        task_ids = [task_id for task_id, _filter_chars in preflight]
        rows = list(queryset.filter(id__in=task_ids)) if task_ids else []
    else:
        rows = list(queryset[: _EVAL_TASK_LIST_COMPATIBILITY_SCAN_LIMIT + 1])
    if len(rows) > _EVAL_TASK_LIST_COMPATIBILITY_SCAN_LIMIT:
        raise EvalTaskCompatibilityScopeTooBroad
    return rows


@contextmanager
def _bounded_eval_task_read_transaction(deadline, *, cap_statements: bool = False):
    """Check the request wall per query; cap each statement at it when asked."""

    def remaining() -> int:
        return int(deadline.remaining_ms(floor_ms=1))

    with application_postgres_reads(
        connection=connection,
        atomic=transaction.atomic,
        check_request=remaining,
        statement_timeout_ms=remaining if cap_statements else None,
    ):
        yield


def _bounded_eval_task_read(view_method=None, *, cap_statements: bool = False):
    """Run one eval-task read response inside its shared bounded PG wall."""

    def decorate(method):
        @wraps(method)
        def wrapped(view, request, *args, **kwargs):
            deadline = ReadDeadline.start(_EVAL_TASK_LIST_WALL_MS)
            try:
                scope = (
                    _bounded_eval_task_read_transaction(deadline, cap_statements=True)
                    if cap_statements
                    else _bounded_eval_task_read_transaction(deadline)
                )
                with scope:
                    return method(view, request, *args, **kwargs)
            except (ReadDeadlineExceeded, DatabaseError) as exc:
                logger.warning(
                    "eval_task.read_unavailable",
                    action=method.__name__,
                    error_type=type(exc).__name__,
                )
                return view._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Evaluation tasks are temporarily unavailable. Please retry.",
                    code="eval_task_read_unavailable",
                )

        return wrapped

    if view_method is None:
        return decorate
    return decorate(view_method)


def _bounded_usage_text(value):
    text = "" if value is None else str(value)
    if len(text) <= _USAGE_DETAIL_TEXT_MAX_CHARS:
        return text
    return f"{text[:_USAGE_DETAIL_TEXT_MAX_CHARS]} [truncated]"


# Warnings persist as a bare type on the row; the copy lives here so a
# 300-char string is not written to every EvalLogger and APICallLog.
_WARNING_FALLBACK_MESSAGES = {
    PARTIAL_INPUT_WARNING_TYPE: PARTIAL_INPUT_MESSAGE,
    GROUND_TRUTH_NOT_APPLIED_WARNING_TYPE: GROUND_TRUTH_NOT_APPLIED_MESSAGE,
}


def _extract_run_warnings(output_metadata):
    """Every typed warning on one EvalLogger row, whatever its type."""
    if not isinstance(output_metadata, dict):
        return []
    warnings = output_metadata.get("warnings") or []
    if isinstance(warnings, dict):
        warnings = [warnings]
    if not isinstance(warnings, list):
        return []
    result = []
    for warning in warnings:
        if not isinstance(warning, dict) or not warning.get("type"):
            continue

        def bounded_keys(value):
            if not isinstance(value, list | tuple):
                return []
            keys = {
                str(key)[:_EVAL_TASK_WARNING_KEY_MAX_CHARS]
                for key in value
                if isinstance(key, str | int | float | bool)
            }
            return sorted(keys)[:_EVAL_TASK_WARNING_KEY_LIMIT]

        message = warning.get("message")
        if not isinstance(message, str):
            message = ""
        result.append(
            {
                "type": str(warning["type"])[:_EVAL_TASK_WARNING_KEY_MAX_CHARS],
                "empty_keys": bounded_keys(warning.get("empty_keys")),
                "filled_keys": bounded_keys(warning.get("filled_keys")),
                "message": message[:_EVAL_TASK_WARNING_MESSAGE_MAX_CHARS],
            }
        )
    return result


_USAGE_PERIOD_DELTAS = {
    "30m": timedelta(minutes=30),
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "1d": timedelta(days=1),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
    "180d": timedelta(days=180),
    "365d": timedelta(days=365),
}
_USAGE_BUCKET_DELTAS = {
    "30m": timedelta(minutes=5),
    "1h": timedelta(minutes=10),
    "6h": timedelta(minutes=30),
    "1d": timedelta(hours=1),
    "7d": timedelta(hours=6),
    "30d": timedelta(days=1),
    "90d": timedelta(days=1),
    "180d": timedelta(days=1),
    "365d": timedelta(days=1),
}
_USAGE_BUCKET_ORIGIN = datetime(2000, 1, 1, tzinfo=UTC)
_USAGE_MAX_CHART_POINTS = settings.EVAL_TASK_USAGE_MAX_CHART_POINTS
_USAGE_AGGREGATION_ROW_LIMIT = settings.EVAL_TASK_USAGE_AGGREGATION_ROW_LIMIT
_EVAL_TASK_LOGS_COUNT_ROW_LIMIT = settings.EVAL_TASK_LOGS_COUNT_ROW_LIMIT


def _usage_bucket_delta(period, start_date, end_date, *, custom=False):
    if not custom:
        return _USAGE_BUCKET_DELTAS[period]
    duration = end_date - start_date
    if duration <= timedelta(minutes=30):
        return timedelta(minutes=5)
    if duration <= timedelta(hours=6):
        return timedelta(minutes=30)
    if duration <= timedelta(days=1):
        return timedelta(hours=1)
    if duration <= timedelta(days=7):
        return timedelta(hours=6)
    return timedelta(days=1)


def _floor_usage_bucket(value, bucket_delta):
    elapsed = value - _USAGE_BUCKET_ORIGIN
    bucket_count = int(elapsed.total_seconds() // bucket_delta.total_seconds())
    return _USAGE_BUCKET_ORIGIN + bucket_count * bucket_delta


def _build_usage_chart(aggregate_rows, start_date, end_date, bucket_delta):
    """Zero-fill an already aggregated, finite set of usage buckets."""

    rows_by_bucket = {row["bucket"]: row for row in aggregate_rows}
    current_bucket = _floor_usage_bucket(start_date, bucket_delta)
    last_bucket = _floor_usage_bucket(
        end_date - timedelta(microseconds=1), bucket_delta
    )
    chart_data: list[dict[str, Any]] = []
    while current_bucket <= last_bucket:
        if len(chart_data) >= _USAGE_MAX_CHART_POINTS:
            raise ValueError("Evaluation usage chart exceeds its bounded point limit")
        row = rows_by_bucket.get(current_bucket, {})
        avg_score = row.get("avg_score")
        chart_data.append(
            {
                "timestamp": current_bucket.isoformat(),
                "calls": int(row.get("calls") or 0),
                "pass_count": int(row.get("pass_count") or 0),
                "fail_count": int(row.get("fail_count") or 0),
                "avg_score": round(float(avg_score), 3)
                if avg_score is not None
                else None,
                "avg_latency_ms": 0,
            }
        )
        current_bucket += bucket_delta
    return chart_data


def _bounded_usage_aggregation_candidates_queryset(base_qs):
    # Only successful terminal span rows contain an aggregatable value.
    # Applying this before the newest-first cap prevents a large pending drain
    # (or skipped/error rows) from crowding completed results out of the finite
    # candidate page.
    return (
        base_qs.filter(
            status=EvalEntryStatus.COMPLETED,
            error=False,
            deleted=False,
            observation_span_id__isnull=False,
        )
        .order_by("-created_at", "-id")
        .values_list("id", flat=True)[: _USAGE_AGGREGATION_ROW_LIMIT + 1]
    )


def _bounded_usage_aggregation_rows(base_qs):
    """Read a deterministic, finite newest-first aggregation candidate page.

    Candidate IDs are materialized before any ObservationSpan read. Date
    filters applied by the caller can therefore inspect at most 5,000 point
    identities rather than scanning an eval task's entire history.
    """

    candidate_ids = list(_bounded_usage_aggregation_candidates_queryset(base_qs))
    sampled = len(candidate_ids) > _USAGE_AGGREGATION_ROW_LIMIT
    candidate_ids = candidate_ids[:_USAGE_AGGREGATION_ROW_LIMIT]
    return candidate_ids, sampled


def _eval_task_logs_scope(
    task_entries: QuerySet[EvalLogger], run_type: str
) -> tuple[QuerySet[EvalLogger], bool]:
    """Narrow a continuous task's logs read to its newest entries.

    One keyset probe finds the oldest entry of the newest window; historical
    tasks keep their full history so their totals still match ``progress``.
    """

    if run_type != RunType.CONTINUOUS:
        return task_entries, False
    limit = _EVAL_TASK_LOGS_COUNT_ROW_LIMIT
    newest_first = task_entries.order_by("-created_at", "-id")
    edge = list(newest_first.values_list("created_at", "id")[limit - 1 : limit + 1])
    if len(edge) != 2:
        return task_entries, False
    cutoff_at, cutoff_id = edge[0]
    window = task_entries.filter(created_at__gte=cutoff_at).filter(
        Q(created_at__gt=cutoff_at) | Q(created_at=cutoff_at, id__gte=cutoff_id)
    )
    return window, True


def _ensure_usage_aggregation_json_bounded(rows_qs):
    """Fail before hydrating an excessive deterministic-output JSON payload."""

    output_text = Coalesce(
        Cast("output_str_list", output_field=models.TextField()),
        Value(""),
        output_field=models.TextField(),
    )
    output_length = Length(output_text)
    preflight = rows_qs.aggregate(
        usage_output_chars=Coalesce(Sum(output_length), Value(0)),
        usage_output_max_chars=Coalesce(Max(output_length), Value(0)),
    )
    total_chars = int(preflight["usage_output_chars"] or 0)
    max_chars = int(preflight["usage_output_max_chars"] or 0)
    if (
        max_chars > _USAGE_AGGREGATION_JSON_MAX_CHARS
        or 4 * total_chars > _USAGE_AGGREGATION_JSON_MAX_UNITS
    ):
        raise EvalTaskResponseTooLarge


def _hydrate_usage_aggregation_rows(candidate_ids, *, span_start=None, span_end=None):
    """Hydrate only a finite set of aggregation candidates."""

    rows_qs = EvalLogger.objects.filter(
        id__in=candidate_ids,
        status=EvalEntryStatus.COMPLETED,
        error=False,
        deleted=False,
        observation_span_id__isnull=False,
    )
    if span_start is not None or span_end is not None:
        # The collector stores spans in ClickHouse only, so most results have no
        # Postgres span. Those are placed by their own creation time, the clock
        # the rest of this endpoint uses. The span is read in a subquery because
        # the null check above makes Django inner join it, which drops them.
        span_created_at = ObservationSpan._base_manager.filter(
            pk=OuterRef("observation_span_id")
        ).values("created_at")
        rows_qs = rows_qs.alias(
            usage_row_time=Coalesce(Subquery(span_created_at), "created_at")
        )
    # In a Q, because mypy's Django plugin rejects an alias as a filter keyword.
    if span_start is not None:
        rows_qs = rows_qs.filter(Q(usage_row_time__gte=span_start))
    if span_end is not None:
        rows_qs = rows_qs.filter(Q(usage_row_time__lte=span_end))
    _ensure_usage_aggregation_json_bounded(rows_qs)
    return list(
        rows_qs.order_by("-created_at", "-id").values(
            "id",
            "created_at",
            "status",
            "error",
            "observation_span_id",
            "custom_eval_config_id",
            "custom_eval_config__name",
            "custom_eval_config__eval_template_id",
            "custom_eval_config__eval_template__output_type_normalized",
            "output_bool",
            "output_float",
            "output_str_list",
        )[:_USAGE_AGGREGATION_ROW_LIMIT]
    )


def _usage_aggregation_metadata(*, candidate_count, sampled, matched_count):
    return {
        "query_complete": not sampled,
        "sampled": sampled,
        "error": "sample_limit" if sampled else None,
        "provenance": "newest_eval_task_candidates",
        "row_limit": _USAGE_AGGREGATION_ROW_LIMIT,
        "rows_scanned": candidate_count,
        "rows_matched": matched_count,
    }


def _bounded_usage_count(queryset):
    """Return a finite count and whether it is only a proven lower bound."""

    count = queryset.order_by().values("id")[: _USAGE_AGGREGATION_ROW_LIMIT + 1].count()
    return min(
        count, _USAGE_AGGREGATION_ROW_LIMIT
    ), count > _USAGE_AGGREGATION_ROW_LIMIT


def _bounded_period_usage_rows(queryset):
    """Return finite newest usage rows for stats and chart publication."""

    rows = list(
        queryset.order_by("-created_at", "-id").values(
            "created_at", "status", "output_bool", "output_float"
        )[: _USAGE_AGGREGATION_ROW_LIMIT + 1]
    )
    sampled = len(rows) > _USAGE_AGGREGATION_ROW_LIMIT
    if sampled:
        rows = rows[:_USAGE_AGGREGATION_ROW_LIMIT]
    return rows, sampled


def _successful_usage_queryset(queryset):
    """Limit usage calls/logs to successful runs.

    Usage counts only successful runs; errored and skipped runs stay in the
    task logs. Legacy rows keep the default COMPLETED status with error=True,
    so success needs both columns.
    """

    return queryset.filter(status=EvalEntryStatus.COMPLETED, error=False)


def _usage_logs_page_metadata(
    *,
    runs_period,
    period_sampled,
    page_number,
    page_size,
    page_row_count,
    more_rows_exist,
    page_limit_reached=False,
):
    """Publish internally consistent period count and pagination metadata.

    Both summary and log-only reads compute the capped selected-period count,
    so ``runs_period`` is exact unless the shared 5,000-row sample cap filled.
    """

    if not period_sampled:
        total_pages = max(1, (runs_period + page_size - 1) // page_size)
        if page_limit_reached:
            total_pages = page_number
        return runs_period, total_pages, False

    offset = (page_number - 1) * page_size if page_row_count else 0
    known_page_count = offset + page_row_count + int(more_rows_exist)
    logs_count = max(runs_period, known_page_count)
    count_is_lower_bound = True
    lower_bound_pages = (logs_count + page_size - 1) // page_size
    total_pages = max(
        1,
        lower_bound_pages,
        page_number + int(more_rows_exist and not page_limit_reached),
    )
    if page_limit_reached:
        total_pages = page_number
    return logs_count, total_pages, count_is_lower_bound


def _bounded_usage_preview(value, original_length):
    text = "" if value is None else str(value)
    if original_length is not None and original_length > len(text):
        return f"{text} [truncated]"
    return text


def _usage_json_path_expression(field_name, path, *, literal=False):
    """Extract JSONB through parameterized text path segments.

    ``KeyTransform`` compiles a single numeric-looking key such as ``"0"``
    to PostgreSQL's integer ``-> 0`` array operator. Eval mappings historically
    treat the root span-attribute object as a dict, so use
    ``jsonb_extract_path(jsonb, text...)`` to keep root keys textual while still
    allowing numeric nested segments to address arrays.
    """

    segments = (str(path),) if literal else tuple(str(path).split("."))
    return Func(
        F(field_name),
        *(Value(segment) for segment in segments),
        function="jsonb_extract_path",
        output_field=models.JSONField(),
    )


def _usage_json_text_annotation(field_name, path):
    source = Coalesce(
        Cast(
            _usage_json_path_expression(field_name, path),
            output_field=models.TextField(),
        ),
        Value(""),
        output_field=models.TextField(),
    )
    return (
        Left(source, _USAGE_JSON_PREVIEW_MAX_CHARS),
        Length(source),
    )


def _usage_json_literal_text_annotation(field_name, key):
    source = Coalesce(
        Cast(
            _usage_json_path_expression(field_name, key, literal=True),
            output_field=models.TextField(),
        ),
        Value(""),
        output_field=models.TextField(),
    )
    return (
        Left(source, _USAGE_JSON_PREVIEW_MAX_CHARS),
        Length(source),
    )


def _bounded_eval_task_error_groups_queryset(queryset):
    """Group errored entries while keeping every selected text value finite."""

    empty_text = Value("", output_field=models.TextField())
    error_source = Coalesce(
        NullIf("eval_explanation", Value("")),
        "error_message",
        empty_text,
        output_field=models.TextField(),
    )
    bounded_source = Left(error_source, _EVAL_TASK_ERROR_TEXT_MAX_CHARS)
    normalized_expr = _RegexpReplace(
        _RegexpReplace(
            F("usage_error_source"),
            Value(r"^Error during evaluation:\s*"),
            Value(""),
            Value(""),
        ),
        Value(r" for span [a-f0-9-]+$"),
        Value(""),
        Value(""),
    )
    return (
        queryset.filter(
            status=EvalEntryStatus.ERRORED,
            deleted=False,
        )
        .annotate(
            usage_error_source=bounded_source,
            usage_error_source_length=Length(error_source),
            normalized=normalized_expr,
        )
        .values("normalized")
        .annotate(
            count=Count("id"),
            sample=Max("usage_error_source"),
            sample_length=Max("usage_error_source_length"),
        )
        .order_by("-count", "normalized")
    )


def _bounded_eval_task_warning_rows_queryset(queryset):
    """Project only a bounded JSON preview of terminal partial-input warnings."""

    warnings_preview, warnings_length = _usage_json_text_annotation(
        "output_metadata", "warnings"
    )
    return (
        queryset.filter(
            status=EvalEntryStatus.COMPLETED,
            deleted=False,
            output_metadata__has_key="warnings",
        )
        .annotate(
            usage_warnings=warnings_preview,
            usage_warnings_length=warnings_length,
        )
        .values("id", "usage_warnings", "usage_warnings_length")
        .order_by("-created_at", "-id")
    )


def _build_eval_task_warning_groups(rows, *, group_limit):
    """Build finite warning groups from already bounded SQL projections."""

    warning_groups_by_key = {}
    warning_text_truncated = False
    for row in rows:
        preview = row.get("usage_warnings")
        original_length = row.get("usage_warnings_length")
        if _usage_preview_was_truncated(preview, original_length):
            warning_text_truncated = True
            continue
        warnings = _parse_usage_json_preview(preview, original_length)
        for warning in _extract_run_warnings({"warnings": warnings}):
            warning_type = warning["type"]
            empty_keys = warning["empty_keys"]
            filled_keys = warning["filled_keys"]
            key = (warning_type, tuple(empty_keys))
            if key not in warning_groups_by_key:
                warning_groups_by_key[key] = {
                    "type": warning_type,
                    "empty_keys": empty_keys,
                    "filled_keys": filled_keys,
                    "message": warning["message"]
                    or _WARNING_FALLBACK_MESSAGES.get(warning_type, ""),
                    "count": 0,
                }
            warning_groups_by_key[key]["count"] += 1

    groups = sorted(
        warning_groups_by_key.values(),
        key=lambda group: group["count"],
        reverse=True,
    )[:group_limit]
    return groups, len(warning_groups_by_key), warning_text_truncated


def _bounded_usage_logs_queryset(queryset):
    """Project a log page without transferring large span/eval JSON blobs."""

    empty_text = Value("", output_field=models.TextField())
    reason_source = Coalesce(
        NullIf("eval_explanation", Value("")),
        "error_message",
        empty_text,
        output_field=models.TextField(),
    )
    output_source = Coalesce("output_str", empty_text, output_field=models.TextField())
    error_source = Coalesce(
        "error_message", empty_text, output_field=models.TextField()
    )
    warnings_preview, warnings_length = _usage_json_text_annotation(
        "output_metadata", "warnings"
    )
    explanation_source = Coalesce(
        Cast("results_explanation", output_field=models.TextField()),
        Value(""),
        output_field=models.TextField(),
    )
    return (
        _successful_usage_queryset(queryset)
        .annotate(
            usage_reason=Left(reason_source, _USAGE_DETAIL_TEXT_MAX_CHARS),
            usage_reason_length=Length(reason_source),
            usage_output_str=Left(output_source, _USAGE_DETAIL_TEXT_MAX_CHARS),
            usage_output_str_length=Length(output_source),
            usage_error_message=Left(error_source, _USAGE_DETAIL_TEXT_MAX_CHARS),
            usage_error_message_length=Length(error_source),
            usage_warnings=warnings_preview,
            usage_warnings_length=warnings_length,
            usage_results_explanation=Left(
                explanation_source, _USAGE_JSON_PREVIEW_MAX_CHARS
            ),
            usage_results_explanation_length=Length(explanation_source),
        )
        .select_related(
            "custom_eval_config",
            "custom_eval_config__eval_template",
            "trace_session",
        )
        .only(
            "id",
            "created_at",
            "status",
            "error",
            "output_bool",
            "output_float",
            "target_type",
            "observation_span_id",
            "trace_id",
            "trace_session_id",
            "trace_session__id",
            "trace_session__name",
            "custom_eval_config_id",
            "custom_eval_config__id",
            "custom_eval_config__name",
            "custom_eval_config__model",
            "custom_eval_config__eval_template_id",
            "custom_eval_config__eval_template__output_type_normalized",
        )
        .order_by("-created_at", "-id")
    )


def _bounded_usage_span_projection(span_ids, mapping_paths, *, project_id=None):
    """Fetch finite span identity plus only the JSON paths this page needs."""

    annotations: dict[str, Any] = {}
    input_preview, input_length = _usage_json_text_annotation(
        "span_attributes", "input"
    )
    input_value_preview, input_value_length = _usage_json_literal_text_annotation(
        "span_attributes", "input.value"
    )
    annotations.update(
        usage_input=input_preview,
        usage_input_length=input_length,
        usage_input_value=input_value_preview,
        usage_input_value_length=input_value_length,
    )
    for ordinal, path in enumerate(mapping_paths):
        preview, length = _usage_json_text_annotation("span_attributes", path)
        annotations[f"usage_mapping_{ordinal}"] = preview
        annotations[f"usage_mapping_{ordinal}_length"] = length
    spans_qs = ObservationSpan.all_objects.filter(id__in=span_ids)
    if project_id is not None:
        spans_qs = spans_qs.filter(project_id=project_id)
    return (
        spans_qs.annotate(**annotations)
        .values("id", "name", "trace_id", *annotations)
        .order_by()
    )


def _parse_usage_json_preview(value, original_length):
    if value in (None, ""):
        return None
    if original_length is not None and original_length > len(value):
        return f"{value} [truncated]"
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _usage_preview_was_truncated(value, original_length):
    return bool(value) and original_length is not None and original_length > len(value)


def _append_usage_omission(omitted_fields, field_name):
    if len(omitted_fields) < _USAGE_OMITTED_FIELDS_LIMIT:
        omitted_fields.append(field_name)
    elif "additional_fields" not in omitted_fields:
        omitted_fields.append("additional_fields")


def _bounded_usage_config_mappings(config_ids):
    """Fetch each config mapping once and never transfer oversized JSON."""

    if not config_ids:
        return {}
    mapping_text = Cast("mapping", output_field=models.TextField())
    rows = (
        CustomEvalConfig.all_objects.filter(id__in=config_ids)
        .annotate(
            usage_mapping_json=Left(mapping_text, _USAGE_MAPPING_JSON_MAX_CHARS),
            usage_mapping_length=Length(mapping_text),
        )
        .values("id", "usage_mapping_json", "usage_mapping_length")
    )
    result = {}
    for row in rows:
        mapping = {}
        oversized = (row["usage_mapping_length"] or 0) > _USAGE_MAPPING_JSON_MAX_CHARS
        if not oversized:
            try:
                parsed = json.loads(row["usage_mapping_json"] or "{}")
                if isinstance(parsed, dict):
                    mapping = parsed
            except (TypeError, ValueError):
                pass
        result[str(row["id"])] = {"mapping": mapping, "oversized": oversized}
    return result


def _bounded_usage_span_context(logs_page, *, project_id=None):
    """Return bounded per-span input/mapping context for at most one log page."""

    span_ids = {log.observation_span_id for log in logs_page if log.observation_span_id}
    config_ids = {
        str(log.custom_eval_config_id) for log in logs_page if log.custom_eval_config_id
    }
    config_mappings = _bounded_usage_config_mappings(config_ids)
    bounded_entries_by_config = {}
    invalid_entries_by_config = {}
    ordered_paths: list[str] = []
    for config_id in sorted(config_ids):
        mapping_record = config_mappings.get(config_id, {})
        mapping = mapping_record.get("mapping") or {}
        candidate_entries = list(islice(mapping.items(), _USAGE_MAPPING_ENTRY_LIMIT))
        valid_entries = [
            (str(variable), path)
            for variable, path in candidate_entries
            if isinstance(path, str) and path
        ]
        bounded_entries_by_config[config_id] = valid_entries
        invalid_entries_by_config[config_id] = len(candidate_entries) - len(
            valid_entries
        )
        for _, path in valid_entries:
            if (
                path not in ordered_paths
                and len(ordered_paths) < _USAGE_MAPPING_PATH_LIMIT
            ):
                ordered_paths.append(path)
    mapping_paths = ordered_paths
    rows_by_id = {
        str(row["id"]): row
        for row in _bounded_usage_span_projection(
            span_ids, mapping_paths, project_id=project_id
        )
    }
    contexts = {}
    for log in logs_page:
        row = rows_by_id.get(str(log.observation_span_id))
        if not row:
            continue
        input_value = _parse_usage_json_preview(
            row["usage_input"], row["usage_input_length"]
        )
        if not input_value:
            input_value = _parse_usage_json_preview(
                row["usage_input_value"], row["usage_input_value_length"]
            )
        if not input_value:
            input_value = row["name"] or ""
        mappings = {}
        config_id = (
            str(log.custom_eval_config_id) if log.custom_eval_config_id else None
        )
        config_record = config_mappings.get(config_id, {})
        config_mapping = config_record.get("mapping") or {}
        config_entries = bounded_entries_by_config.get(config_id, [])
        path_ordinals = {path: i for i, path in enumerate(mapping_paths)}
        for variable, path in config_entries:
            ordinal = path_ordinals.get(path)
            if ordinal is None:
                continue
            resolved = _parse_usage_json_preview(
                row[f"usage_mapping_{ordinal}"],
                row[f"usage_mapping_{ordinal}_length"],
            )
            if resolved is not None:
                mappings[str(variable)] = resolved
        omitted_fields: list[str] = []
        if config_record.get("oversized"):
            _append_usage_omission(omitted_fields, "input_variables.mapping_oversized")
        elif len(config_mapping) > _USAGE_MAPPING_ENTRY_LIMIT:
            _append_usage_omission(omitted_fields, "input_variables.additional_entries")
        if invalid_entries_by_config.get(config_id):
            _append_usage_omission(omitted_fields, "input_variables.invalid_entries")
        if _usage_preview_was_truncated(
            row["usage_input"], row["usage_input_length"]
        ) or _usage_preview_was_truncated(
            row["usage_input_value"], row["usage_input_value_length"]
        ):
            _append_usage_omission(omitted_fields, "span_input_tail")
        for variable, path in config_entries:
            ordinal = path_ordinals.get(path)
            if ordinal is None:
                _append_usage_omission(omitted_fields, f"input_variables.{variable}")
            elif _usage_preview_was_truncated(
                row[f"usage_mapping_{ordinal}"],
                row[f"usage_mapping_{ordinal}_length"],
            ):
                _append_usage_omission(
                    omitted_fields, f"input_variables.{variable}_tail"
                )
        contexts[str(log.id)] = {
            "name": row["name"],
            "trace_id": row["trace_id"],
            "input": input_value,
            "input_variables": mappings,
            "omitted_fields": omitted_fields,
        }
    return contexts


def _aggregate_usage_chart_rows(rows, bucket_delta):
    """Aggregate one finite usage page into chart buckets in memory."""

    buckets: defaultdict[datetime, dict[str, float]] = defaultdict(
        lambda: {
            "calls": 0,
            "pass_count": 0,
            "fail_count": 0,
            "score_sum": 0.0,
            "score_count": 0,
        }
    )
    for row in rows:
        if row.get("status") != EvalEntryStatus.COMPLETED:
            continue
        bucket = _floor_usage_bucket(row["created_at"], bucket_delta)
        values = buckets[bucket]
        values["calls"] += 1
        if row["output_bool"] is True:
            values["pass_count"] += 1
            values["score_sum"] += 1.0
            values["score_count"] += 1
        elif row["output_bool"] is False:
            values["fail_count"] += 1
            values["score_count"] += 1
        if row["output_float"] is not None:
            values["score_sum"] += float(row["output_float"])
            values["score_count"] += 1

    return [
        {
            "bucket": bucket,
            "calls": values["calls"],
            "pass_count": values["pass_count"],
            "fail_count": values["fail_count"],
            "avg_score": (
                values["score_sum"] / values["score_count"]
                if values["score_count"]
                else None
            ),
        }
        for bucket, values in sorted(buckets.items())
    ]


def _compute_eval_aggregation(rows):
    """Per-eval-config rollup for one eval task.

    Returns a dict keyed by ``CustomEvalConfig.name`` so the FE can render
    one row per configured eval. Value shape:

        {"id": str, "name": str, "output_type": str, "aggregated_score": ...}

    ``aggregated_score`` depends on the eval's ``output_type_normalized``:
      * ``percentage``    → ``Avg(output_float)``, rounded to 4 dp.
      * ``pass_fail``     → pass-rate as 0–100 pct, 2 dp (matches the
        ``pass_rate`` field on the legacy ``get_usage`` shape).
      * ``deterministic`` → ``{choice: pct}`` dict, 2 dp. Only choices that
        actually appeared in the data are included.

    The input is the finite newest-first page returned by
    :func:`_bounded_usage_aggregation_rows`; this function never evaluates a
    queryset or performs another database read.
    """
    grouped = defaultdict(list)
    config_metadata = {}
    for row in rows:
        if row.get("status") != EvalEntryStatus.COMPLETED or row.get("error") is True:
            continue
        config_id = row["custom_eval_config_id"]
        if config_id is None:
            continue
        grouped[config_id].append(row)
        config_metadata[config_id] = {
            "name": row["custom_eval_config__name"] or "Evaluation",
            "template_id": row["custom_eval_config__eval_template_id"],
            "output_type": row[
                "custom_eval_config__eval_template__output_type_normalized"
            ]
            or "pass_fail",
        }

    result = {}
    for config_id, config_rows in grouped.items():
        metadata = config_metadata[config_id]
        output_type = metadata["output_type"]
        aggregated_score = None
        if output_type == "percentage":
            scores = [
                float(row["output_float"])
                for row in config_rows
                if row["output_float"] is not None
            ]
            aggregated_score = round(sum(scores) / len(scores), 4) if scores else None
        elif output_type == "pass_fail":
            choices = [
                row["output_bool"]
                for row in config_rows
                if row["output_bool"] is not None
            ]
            aggregated_score = (
                round(sum(choice is True for choice in choices) / len(choices) * 100, 2)
                if choices
                else None
            )
        elif output_type == "deterministic":
            counter = Counter()
            tally = 0
            for choices in (row["output_str_list"] for row in config_rows):
                if not choices:
                    continue
                tally += 1
                counter.update(set(choices))
            aggregated_score = (
                {
                    choice: round(count / tally * 100, 2)
                    for choice, count in counter.items()
                }
                if tally
                else {}
            )

        name = metadata["name"]
        result[name] = {
            "id": str(config_id),
            "name": name,
            "output_type": output_type,
            "aggregated_score": aggregated_score,
        }
    return result


def _compute_span_aggregation(rows):
    """Per-span pivot of raw eval values for one eval task.

    Returns ``{span_id → {eval_name → {id, name, output_type, value}}}``.
    ``value`` is the raw column read for the eval's output type — no
    averaging. Session/trace-target rows (``observation_span_id IS NULL``)
    are filtered out.

    When the same ``(span, eval_config)`` has multiple rows (re-runs),
    the latest by ``created_at`` wins via the ORDER BY + first-seen set.
    """
    result: defaultdict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    seen = set()
    for row in rows:
        if row.get("status") != EvalEntryStatus.COMPLETED or row.get("error") is True:
            continue
        observation_span_id = row["observation_span_id"]
        config_id = row["custom_eval_config_id"]
        if observation_span_id is None or config_id is None:
            continue
        key = (observation_span_id, config_id)
        if key in seen:
            continue
        seen.add(key)

        output_type = (
            row["custom_eval_config__eval_template__output_type_normalized"]
            or "pass_fail"
        )
        if output_type == EvalTemplate.OutputTypeNormalized.PERCENTAGE:
            value = row["output_float"]
        elif output_type == EvalTemplate.OutputTypeNormalized.PASS_FAIL:
            value = row["output_bool"]
        elif output_type == EvalTemplate.OutputTypeNormalized.DETERMINISTIC:
            value = row["output_str_list"]
        else:
            value = None

        name = row["custom_eval_config__name"] or "Evaluation"
        result[str(observation_span_id)][name] = {
            "id": str(config_id),
            "name": name,
            "output_type": output_type,
            "value": value,
        }
    return dict(result)


_EVAL_TASK_LIST_NUMBER_FIELDS = {"sampling_rate": "sampling_rate"}
_EVAL_TASK_LIST_DATETIME_FIELDS = {
    "created_at": "created_at",
    "last_run": "last_run",
}
# Keep result-table text filters in ``FilterEngine`` (Python's Unicode
# ``str.lower`` differs from PostgreSQL ILIKE), while text sorts use
# ``COLLATE "C"`` byte order to match Python's UTF-8 code-point ordering.
_EVAL_TASK_LIST_SORT_FIELDS = {
    **_EVAL_TASK_LIST_NUMBER_FIELDS,
    **_EVAL_TASK_LIST_DATETIME_FIELDS,
}
_EVAL_TASK_LIST_TEXT_SORT_FIELDS = {"name": "name", "status": "status"}


def _eval_task_number_filter_q(field_name, filter_op, filter_value):
    """Compile FilterEngine's NORMAL numeric semantics for one model field."""

    if filter_op == "is_null":
        return Q(**{f"{field_name}__isnull": True})
    if filter_op == "is_not_null":
        return Q(**{f"{field_name}__isnull": False})

    if filter_op in ("between", "not_between"):
        if not (
            isinstance(filter_value, list)
            and len(filter_value) == 2
            and all(isinstance(value, int | float) for value in filter_value)
        ):
            return None
        lower, upper = filter_value
        inside = Q(**{f"{field_name}__gte": lower}) & Q(**{f"{field_name}__lte": upper})
        if filter_op == "not_between":
            return Q(**{f"{field_name}__isnull": False}) & ~inside
        return inside

    if not isinstance(filter_value, int | float):
        return None
    lookup = {
        "greater_than": "gt",
        "less_than": "lt",
        "equals": "exact",
        "greater_than_or_equal": "gte",
        "less_than_or_equal": "lte",
    }.get(filter_op)
    if filter_op == "not_equals":
        return Q(**{f"{field_name}__isnull": False}) & ~Q(**{field_name: filter_value})
    if lookup is None:
        return None
    return Q(**{f"{field_name}__{lookup}": filter_value})


def _eval_task_filter_datetime(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError:
        pass
    # The web app always sends milliseconds; other callers send any ISO time.
    try:
        parsed = parse_datetime(value)
    except ValueError:
        return None
    if parsed is None:
        return None
    return parsed if timezone.is_aware(parsed) else parsed.replace(tzinfo=UTC)


def _eval_task_datetime_filter_q(field_name, filter_op, filter_value):
    """Compile FilterEngine's strict UTC datetime operations."""

    if filter_op == "is_null":
        return Q(**{f"{field_name}__isnull": True})
    if filter_op == "is_not_null":
        return Q(**{f"{field_name}__isnull": False})

    if filter_op in ("between", "not_between"):
        if not isinstance(filter_value, list) or len(filter_value) != 2:
            return None
        bounds = [_eval_task_filter_datetime(value) for value in filter_value]
        if any(value is None for value in bounds):
            return None
        inside = Q(**{f"{field_name}__gte": bounds[0]}) & Q(
            **{f"{field_name}__lte": bounds[1]}
        )
        if filter_op == "not_between":
            return Q(**{f"{field_name}__isnull": False}) & ~inside
        return inside

    value = _eval_task_filter_datetime(filter_value)
    if value is None:
        return None
    if filter_op == "equals":
        return Q(**{f"{field_name}__date": value.date()})
    if filter_op == "not_equals":
        return Q(**{f"{field_name}__isnull": False}) & ~Q(
            **{f"{field_name}__date": value.date()}
        )
    lookup = {
        "greater_than": "gt",
        "less_than": "lt",
        "greater_than_or_equal": "gte",
        "less_than_or_equal": "lte",
    }.get(filter_op)
    if lookup is None:
        return None
    return Q(**{f"{field_name}__{lookup}": value})


def _eval_task_list_orm_queryset(
    queryset, *, filters, sort_params, include_project_name
):
    """Return an exactly translatable task-list queryset, or ``None``.

    ``FilterEngine`` accepts arbitrary result-dict fields. Only the scalar
    public task columns whose Python semantics can be reproduced in SQL take
    this path. Everything else deliberately falls back to the legacy engine.
    """

    sort_fields = dict(_EVAL_TASK_LIST_SORT_FIELDS)
    text_sort_fields = dict(_EVAL_TASK_LIST_TEXT_SORT_FIELDS)
    if include_project_name:
        text_sort_fields["project_name"] = "project__name"

    candidate = queryset
    for filter_item in filters:
        column_id, filter_config = FilterEngine._normalize_filter_params(filter_item)
        if not column_id or not filter_config:
            continue
        if filter_config.get("col_type") not in (None, "NORMAL"):
            return None

        filter_type = filter_config.get("filter_type")
        filter_op = filter_config.get("filter_op")
        filter_value = filter_config.get("filter_value")
        condition = None
        if filter_type == "number" and column_id in _EVAL_TASK_LIST_NUMBER_FIELDS:
            condition = _eval_task_number_filter_q(
                _EVAL_TASK_LIST_NUMBER_FIELDS[column_id], filter_op, filter_value
            )
        elif filter_type == "datetime" and column_id in _EVAL_TASK_LIST_DATETIME_FIELDS:
            condition = _eval_task_datetime_filter_q(
                _EVAL_TASK_LIST_DATETIME_FIELDS[column_id], filter_op, filter_value
            )
        else:
            return None
        if condition is None:
            return None
        candidate = candidate.filter(condition)

    if sort_params:
        ordering = []
        for sort_param in sort_params:
            column_id = sort_param.get("column_id")
            expression: F | Collate
            if column_id in sort_fields:
                expression = F(sort_fields[column_id])
            elif column_id in text_sort_fields:
                expression = Collate(F(text_sort_fields[column_id]), "C")
            elif column_id == "project_name":
                # Not present in list_eval_tasks rows; keep default ordering.
                continue
            else:
                return None
            if sort_param.get("direction", "asc") == "desc":
                ordering.append(expression.desc(nulls_first=True))
            else:
                ordering.append(expression.asc(nulls_last=True))
        # Preserve the legacy -created_at tie ordering, with ID as the final
        # deterministic cursor so adjacent numbered pages cannot overlap.
        ordering.append(F("created_at").desc())
        ordering.append(F("id").asc())
        candidate = candidate.order_by(*ordering)
    else:
        candidate = candidate.order_by("-created_at", "id")
    return candidate


# Saved filter keys a continuous task's selection reads, and the ones it
# ignores: it answers arrivals, so the editor's saved ``date_range`` and the
# display-only ``date_preset`` don't narrow it. Any other key is unknown here.
_CONTINUOUS_SCOPE_KEYS = frozenset(
    {
        "filters",
        "span_attributes_filters",
        "session_id",
        "trace_id",
        "span_id",
        "observation_type",
        "created_at",
    }
)
_CONTINUOUS_SCOPE_IGNORED_KEYS = frozenset({"project_id", "date_range", "date_preset"})
_LIVE_TASK_REUSE_BATCH = 100


def _continuous_scope_key(filters, row_type):
    """What a continuous task with these saved filters answers, as one value.

    Built from the predicates its selection applies, in any order, with JSON
    types kept: a filter on ``true`` and one on ``1`` select different rows.
    None when the filters hold a key it doesn't know or can't be read.
    """

    from tracer.selectors.eval_tasks.row_resolver import _task_ui_filters

    filters = {} if filters is None else filters
    if not isinstance(filters, dict) or (
        set(filters) - _CONTINUOUS_SCOPE_KEYS - _CONTINUOUS_SCOPE_IGNORED_KEYS
    ):
        return None
    try:
        items = _task_ui_filters(
            filters,
            row_type=row_type,
            bounded_trace_root=True,
            include_legacy_date_range=False,
        )
    except Exception:  # noqa: BLE001 - saved filters of any shape that cannot be read match nothing
        # Unreadable saved filters match nothing; a new task is saved instead.
        return None
    return tuple(
        sorted(json.dumps(item, sort_keys=True, default=str) for item in items)
    )


def _locked_matching_live_task(validated_data, *, can_see_project):
    """The live task that already answers this create request, as
    ``(id, status)``, or None.

    Called inside the create transaction. The project row is locked first, so
    two identical requests at once take turns: the second sees the first's
    committed task and gets it back instead of saving (and billing) another.
    Under that lock ``can_see_project`` checks again that the caller may use
    the project, which can have moved since the request was validated.

    A match has the same row type, evaluators and sampling, and its saved
    filters select the same rows. A paused match is still returned, with its
    status, so the caller can say so instead of saving a second task; a
    running or pending match is preferred to it, whichever is older.
    """

    if validated_data.get("run_type") != RunType.CONTINUOUS:
        return None
    if validated_data.get("sampling_policy"):
        return None
    if (
        validated_data.get("run_condition")
        or validated_data.get("webhook_url")
        or validated_data.get("webhook_condition")
    ):
        return None
    project_id = validated_data["project"].id
    # The base manager adds no workspace filter, so no outer join: Postgres
    # refuses to lock the nullable side of one.
    locked = list(
        Project._base_manager.using("default")
        .select_for_update(no_key=True)
        .filter(id=project_id, deleted=False)
        .values_list("id", flat=True)
    )
    if not locked or not can_see_project(project_id):
        raise ValidationError("Project not found")
    row_type = validated_data.get("row_type", RowType.SPANS)
    wanted = _continuous_scope_key(validated_data.get("filters"), row_type)
    if wanted is None:
        return None
    eval_ids = {config.id for config in validated_data["evals"]}
    # Only the requested sampling and exactly the requested evaluators reach
    # Python; their saved filters are compared in bounded batches.
    candidates = (
        EvalTask.objects.using("default")
        .filter(
            project_id=project_id,
            run_type=RunType.CONTINUOUS,
            row_type=row_type,
            sampling_rate=validated_data.get("sampling_rate"),
        )
        .filter(Q(sampling_policy__isnull=True) | Q(sampling_policy={}))
        .filter(Q(run_condition__isnull=True) | Q(run_condition={}))
        .filter(webhook_url="")
        .exclude(status__in=[EvalTaskStatus.DELETED, EvalTaskStatus.FAILED])
        .annotate(
            eval_total=Count("evals", filter=Q(evals__deleted=False), distinct=True),
            eval_wanted=Count(
                "evals",
                filter=Q(evals__deleted=False, evals__in=eval_ids),
                distinct=True,
            ),
        )
        .filter(eval_total=len(eval_ids), eval_wanted=len(eval_ids))
        # A task already answering (running or pending) comes before a paused
        # one, so a paused match is handed back only when none is answering.
        .annotate(
            reuse_rank=models.Case(
                models.When(
                    status__in=[EvalTaskStatus.RUNNING, EvalTaskStatus.PENDING],
                    then=Value(0),
                ),
                default=Value(1),
                output_field=models.IntegerField(),
            )
        )
        .order_by("reuse_rank", "created_at", "id")
        .values_list("id", "status", "filters")
    )
    offset = 0
    while True:
        batch = list(candidates[offset : offset + _LIVE_TASK_REUSE_BATCH])
        for task_id, task_status, task_filters in batch:
            if _continuous_scope_key(task_filters, row_type) == wanted:
                return task_id, task_status
        if len(batch) < _LIVE_TASK_REUSE_BATCH:
            return None
        offset += _LIVE_TASK_REUSE_BATCH


# An Ask run keeps every row it was handed by id (up to a run's whole read).
_RUN_IDS_KEY = "instant_ids"


def _listed_filters(filters):
    """A task's saved filters as the list shows them: the rows an Ask run was
    handed are counted, not named. A few such runs would otherwise take a page
    past what one response may hold, and the list would not load at all."""
    if not isinstance(filters, dict) or not filters.get(_RUN_IDS_KEY):
        return filters
    listed = {key: value for key, value in filters.items() if key != _RUN_IDS_KEY}
    return {**listed, f"{_RUN_IDS_KEY}_count": len(filters[_RUN_IDS_KEY])}


def _serialize_eval_task_list_page(tasks, *, include_project_name):
    datetime_field = DateTimeField()
    result = []
    for eval_task in tasks:
        row = {
            "id": str(eval_task.id),
            "name": eval_task.name,
            "status": eval_task.status,
            "failure_reason": eval_task.visible_failure_reason,
            "run_type": eval_task.run_type,
            "row_type": eval_task.row_type,
            "filters_applied": _listed_filters(eval_task.filters),
            "created_at": datetime_field.to_representation(eval_task.created_at),
            "evals_applied": [
                eval_config.name for eval_config in eval_task._list_evals
            ],
            "sampling_rate": eval_task.sampling_rate,
            "sampling_policy": eval_task.sampling_policy,
            "last_run": datetime_field.to_representation(eval_task.last_run)
            if eval_task.last_run is not None
            else None,
        }
        if include_project_name:
            row["project_name"] = eval_task.project.name
        result.append(row)
    return result


def _eval_task_progress_by_id(tasks):
    """Batch historical progress for a finite root-list page.

    ``EvalTaskSerializer.get_progress`` issues one grouped query per historical
    task.  The root route can return a large page, so serialize that field from
    one grouped query instead of allowing a page-sized N+1 query pattern.
    """
    from tracer.selectors.eval_tasks.progress import progress_block

    historical_ids = [
        str(task.id) for task in tasks if task.run_type == RunType.HISTORICAL
    ]
    if not historical_ids:
        return {}

    counts_by_task: defaultdict[str, Counter[str]] = defaultdict(Counter)
    rows = (
        EvalLogger.objects.filter(eval_task_id__in=historical_ids)
        .values("eval_task_id", "status")
        .annotate(n=Count("id"))
        .order_by()
    )
    for row in rows:
        counts_by_task[str(row["eval_task_id"])][row["status"]] = row["n"]

    # Same arithmetic as ``EvalTaskSerializer.get_progress``, from the shared
    # selector: this route drops the serializer's ``progress`` field and
    # refills it from here, so a second copy of the formula meant the two
    # endpoints answered differently about the same task. They did: this one
    # counted skipped rows as completed, so a task that skipped every row
    # reported 100 % on the route that renders the task table.
    return {
        task_id: progress_block(counts_by_task[task_id]) for task_id in historical_ids
    }


def _webhook_signing_secret(request, task):
    """The key of the task's deliveries, for a person who may edit the task.

    A support session may not edit the task, so it gets none.
    """
    from accounts.authentication import is_support_session
    from tracer.services.eval_tasks.webhook import signing_secret

    workspace = getattr(request, "workspace", None)
    if (
        not task.webhook_url
        or workspace is None
        or not request.user.can_write_to_workspace(workspace)
        or is_support_session(request)
    ):
        return None
    return signing_secret(task)


def _spend_limit_state(task):
    """What the task page says about the weekly spend limit, decided by the
    gate every run asks (``gates.spend_gate``)."""
    from tracer.selectors.eval_tasks.progress import rows_held_by_spend_limit
    from tracer.services.eval_tasks.gates import SPEND_UNKNOWN_REASON, spend_gate

    limit = task.weekly_spend_limit_usd
    if limit is None:
        return {
            "weekly_spend_limit_usd": None,
            "spend_limit_reached": False,
            "spend_limit_reason": None,
            "spend_limit_holds_rows": False,
        }
    held_back = spend_gate(task)
    reason = "spend_unknown" if held_back == SPEND_UNKNOWN_REASON else "limit_reached"
    return {
        # Plain digits: "12.5", never "12.500000" or "1E+1".
        "weekly_spend_limit_usd": f"{limit.normalize():f}",
        "spend_limit_reached": held_back is not None,
        "spend_limit_reason": reason if held_back else None,
        "spend_limit_holds_rows": rows_held_by_spend_limit(task).exists(),
    }


def _eval_task_view_context(request):
    # The contract check runs before the view body. Passing the view lets
    # EvalTaskSerializer resolve project and evaluator ids in the same caller
    # scope as the detail read, the create and the edit themselves.
    return {"view": request.parser_context["view"]}


def _eval_task_edit_preflight_context(request):
    return {**_eval_task_view_context(request), "sampling_edit_preflight": True}


class EvalTaskCreateRefused(Exception):
    """The app's 400 answer to an eval task create; ``detail`` is its body.

    ``task`` is the saved task when the refusal came after the save (its
    workflow did not start), else None.
    """

    def __init__(self, detail, task=None):
        super().__init__(detail)
        self.detail = detail
        self.task = task


def _unresolved_mapping_refusal(validated_data):
    """Why a new task's evaluators would read nothing on its spans, if they
    would. See ``tracer.services.eval_tasks.mapping_preflight``."""
    from tracer.services.eval_tasks.mapping_preflight import (
        unresolved_mapping_refusal,
    )

    return unresolved_mapping_refusal(
        project=validated_data.get("project"),
        evals=validated_data.get("evals") or [],
        filters=validated_data.get("filters"),
        run_type=validated_data.get("run_type"),
        row_type=validated_data.get("row_type"),
        sampling_policy=validated_data.get("sampling_policy"),
    )


def create_eval_task(view, data):
    """Validate, save and start an eval task as the app's create does.

    ``view`` is an ``EvalTaskView`` bound to the caller's request: it scopes
    the project and the eval configs to the caller. ``data`` is the app's
    create body and is changed in place. Returns the saved task, or raises
    ``EvalTaskCreateRefused`` with the message the app answers 400 with.
    """
    eval_task = None
    try:
        data["status"] = EvalTaskStatus.PENDING
        filters = dict(data.get("filters") or {})
        project_id = data.get("project")
        if (
            project_id
            and not view._scope_project_queryset(Project.objects.all())
            .filter(id=project_id)
            .exists()
        ):
            raise EvalTaskCreateRefused("Project not found")
        if project_id:
            filters["project_id"] = project_id

        source_type = data.pop("source_type", None) or filters.get("source_type")
        is_dataset_source = source_type == "dataset"
        if is_dataset_source:
            from tracer.services.eval_tasks.dataset_source import (
                SOURCE_TYPE_DATASET,
                DatasetSourceError,
                attach_dataset_source_to_filters,
                resolve_tenant_scoped_dataset,
                score_dataset_for_task,
                validate_dataset_source_config,
            )

            raw_dataset_source = {
                "source_type": SOURCE_TYPE_DATASET,
                "dataset_id": data.pop("dataset_id", None) or filters.get("dataset_id"),
                "dataset_name": data.pop("dataset_name", None)
                or filters.get("dataset_name"),
                "dataset_version_id": data.pop("dataset_version_id", None)
                or filters.get("dataset_version_id"),
                "row_ids": data.pop("row_ids", None)
                if "row_ids" in data
                else filters.get("row_ids"),
                "column_mapping": data.pop("column_mapping", None)
                or filters.get("column_mapping"),
            }
            organization = view._get_request_organization()
            workspace = getattr(view.request, "workspace", None)
            try:
                config = validate_dataset_source_config(raw_dataset_source)
                dataset = resolve_tenant_scoped_dataset(
                    config.dataset_id,
                    organization_id=getattr(organization, "id", None),
                    workspace_id=getattr(workspace, "id", None),
                    workspace_is_default=bool(getattr(workspace, "is_default", False)),
                )
                if not config.dataset_name and getattr(dataset, "name", None):
                    config = validate_dataset_source_config(
                        {**config.to_dict(), "dataset_name": dataset.name}
                    )
            except DatasetSourceError as exc:
                raise EvalTaskCreateRefused(str(exc)) from exc
            filters = attach_dataset_source_to_filters(filters, config)
        data["filters"] = filters

        data["last_run"] = timezone.now().strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        serializer = view.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        invalid_eval_ids = view._invalid_eval_ids_for_project(
            [eval_config.id for eval_config in serializer.validated_data["evals"]],
            project_id,
        )
        if invalid_eval_ids:
            raise EvalTaskCreateRefused(
                "Eval configs not found for project: " + ", ".join(invalid_eval_ids)
            )
        try:
            unmatchable_filter_eval_ids = view._unmatchable_filter_eval_ids(
                serializer.validated_data.get("filters"), project_id
            )
        except ValueError as exc:
            raise EvalTaskCreateRefused(
                "Task filters must be lists of objects."
            ) from exc
        if unmatchable_filter_eval_ids:
            raise EvalTaskCreateRefused(
                "Filter references evals not in this project: "
                + ", ".join(unmatchable_filter_eval_ids)
            )
        refusal = _unresolved_mapping_refusal(serializer.validated_data)
        if refusal:
            raise EvalTaskCreateRefused(refusal)
        eval_task = serializer.save()

        if is_dataset_source:
            organization = view._get_request_organization()
            workspace = getattr(view.request, "workspace", None)
            score_dataset_for_task(
                eval_task,
                organization_id=getattr(organization, "id", None),
                workspace_id=getattr(workspace, "id", None),
                workspace_is_default=bool(getattr(workspace, "is_default", False)),
            )
        else:
            start_eval_task_workflow_sync(eval_task)

        return eval_task

    except EvalTaskCreateRefused:
        raise
    except ValidationError as exc:
        raise EvalTaskCreateRefused(exc.detail) from exc
    except FilterPrincipalContextError as exc:
        raise EvalTaskCreateRefused(str(exc)) from exc
    except Exception as exc:
        logger.exception(
            "eval_task.create_failed",
            error_type=type(exc).__name__,
        )
        raise EvalTaskCreateRefused(
            "Evaluation task could not be created", task=eval_task
        ) from exc


class EvalTaskView(
    RefusesSupportWritesMixin, SamplingPreviewMixin, BaseModelViewSetMixin, ModelViewSet
):
    permission_classes = [IsAuthenticated]
    pagination_class = _EvalTaskPageNumberPagination
    _gm = GeneralMethods()
    serializer_class = EvalTaskSerializer

    @swagger_auto_schema(
        responses={
            400: ApiErrorResponseSerializer,
            422: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        }
    )
    @_bounded_eval_task_read
    def list(self, request, *args, **kwargs):
        """Return one finite page without per-task progress queries."""

        requested_page = request.query_params.get(
            self.pagination_class.page_query_param, 1
        )
        requested_limit = request.query_params.get(
            self.pagination_class.page_size_query_param,
            self.pagination_class.page_size,
        )
        if requested_page in self.pagination_class.last_page_strings:
            return self._eval_task_page_depth_response()
        try:
            # DRF's legacy ``page=last`` shortcut can turn a small request into
            # an arbitrary deep OFFSET, so the bounded route accepts only an
            # explicit finite numbered page.
            page_number = int(requested_page)
            page_size = min(int(requested_limit), _EVAL_TASK_ROOT_MAX_PAGE_SIZE)
            if page_number < 1 or page_size < 1:
                raise ValueError
            _validate_eval_task_page_depth(page_number - 1, page_size)
        except EvalTaskPageDepthExceeded:
            return self._eval_task_page_depth_response()
        except (TypeError, ValueError):
            return self._gm.bad_request(
                "page and limit must be positive integers for this bounded read."
            )

        queryset = self.filter_queryset(self.get_queryset())
        preflight_queryset = (
            queryset.select_related(None)
            .prefetch_related(None)
            .only("id")
            .annotate(
                _root_json_chars=(
                    Coalesce(
                        Length(Cast("filters", output_field=models.TextField())),
                        Value(0),
                    )
                    + Coalesce(
                        Length(Cast("evals_details", output_field=models.TextField())),
                        Value(0),
                    )
                    + Coalesce(
                        Length(Cast("failed_spans", output_field=models.TextField())),
                        Value(0),
                    )
                )
            )
        )
        page = self.paginate_queryset(preflight_queryset)
        page_refs = list(page if page is not None else preflight_queryset)
        if (
            sum(4 * int(task._root_json_chars or 0) for task in page_refs)
            > _EVAL_TASK_ROOT_JSON_PREFLIGHT_UNITS
        ):
            return self._eval_task_response_too_large()

        task_ids = [task.id for task in page_refs]
        tasks = (
            list(queryset.prefetch_related(None).filter(id__in=task_ids))
            if task_ids
            else []
        )
        try:
            self._attach_bounded_compatibility_evals(tasks)
        except EvalTaskCompatibilityScopeTooBroad:
            return self._eval_task_response_too_large()

        serializer = self.get_serializer(tasks, many=True)
        # This field is filled below from one grouped query. Serializer fields
        # are deep-copied per instance, so removing it here is request-local.
        serializer.child.fields.pop("progress", None)
        rows = list(serializer.data)
        progress_by_id = _eval_task_progress_by_id(tasks)
        for task, row in zip(tasks, rows, strict=True):
            row["progress"] = progress_by_id.get(str(task.id))

        try:
            _ensure_eval_task_response_bounded(rows)
        except EvalTaskResponseTooLarge:
            return self._eval_task_response_too_large()

        if page is not None:
            return self.get_paginated_response(rows)
        return self._gm.success_response(rows)

    @swagger_auto_schema(
        responses={
            200: EvalTaskSerializer,
            400: ApiErrorResponseSerializer,
            422: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        }
    )
    @_bounded_eval_task_read
    def retrieve(self, request, *args, **kwargs):
        """Return one task without unbounded JSON or relation hydration."""

        queryset = self.filter_queryset(self.get_queryset())
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        lookup_value = self.kwargs[lookup_url_kwarg]
        preflight_queryset = (
            queryset.select_related(None)
            .prefetch_related(None)
            .only("id")
            .annotate(
                _root_json_chars=(
                    Coalesce(
                        Length(Cast("filters", output_field=models.TextField())),
                        Value(0),
                    )
                    + Coalesce(
                        Length(Cast("evals_details", output_field=models.TextField())),
                        Value(0),
                    )
                    + Coalesce(
                        Length(Cast("failed_spans", output_field=models.TextField())),
                        Value(0),
                    )
                )
            )
        )
        preflight = get_object_or_404(
            preflight_queryset,
            **{self.lookup_field: lookup_value},
        )
        self.check_object_permissions(request, preflight)
        if (
            4 * int(preflight._root_json_chars or 0)
            > _EVAL_TASK_ROOT_JSON_PREFLIGHT_UNITS
        ):
            return self._eval_task_response_too_large()

        instance = queryset.prefetch_related(None).get(pk=preflight.pk)
        try:
            self._attach_bounded_compatibility_evals([instance])
        except EvalTaskCompatibilityScopeTooBroad:
            return self._eval_task_response_too_large()
        data = self.get_serializer(instance).data
        try:
            _ensure_eval_task_response_bounded(data)
        except EvalTaskResponseTooLarge:
            return self._eval_task_response_too_large()
        return Response(data)

    def _eval_task_page_depth_response(self):
        return self._gm.custom_error_response(
            drf_status.HTTP_422_UNPROCESSABLE_ENTITY,
            (
                "This page is too deep for an interactive read. Narrow the "
                "scope or request an earlier page."
            ),
            code="eval_task_page_depth_exceeded",
        )

    def _eval_task_response_too_large(self):
        return self._gm.custom_error_response(
            drf_status.HTTP_422_UNPROCESSABLE_ENTITY,
            (
                "This page is too large to render interactively. Request a "
                "smaller page or narrow the scope."
            ),
            code="eval_task_response_too_large",
        )

    def _get_request_organization(self):
        # Returns None for unauthenticated requests (e.g. drf-yasg's fake view
        # during OpenAPI generation) instead of raising on AnonymousUser, which
        # would otherwise silently drop request bodies from the generated schema.
        org = getattr(self.request, "organization", None)
        if org is not None:
            return org
        user = getattr(self.request, "user", None)
        if user is None or not user.is_authenticated:
            return None
        return getattr(user, "organization", None)

    def _reads_every_workspace_for_request(self, organization) -> bool:
        if organization is None:
            return False
        cache_key = (id(self.request), getattr(organization, "pk", None))
        cached = getattr(self, "_cached_reads_every_workspace", None)
        if cached is not None and cached[0] == cache_key:
            return bool(cached[1])
        allowed = reads_every_workspace_of(self.request, organization)
        self._cached_reads_every_workspace = (cache_key, allowed)
        return allowed

    def _project_workspace_scope_q(
        self, organization_id, *, organization=None, project_prefix="project__"
    ):
        workspace = getattr(self.request, "workspace", None)
        if workspace is None:
            target_org = (
                organization
                if organization is not None
                else getattr(self.request, "organization", None)
            )
            reads_all = (
                target_org is not None
                and getattr(target_org, "id", None) == organization_id
                and self._reads_every_workspace_for_request(target_org)
            )
        else:
            reads_all = False
        return project_workspace_scope_q(
            organization_id,
            workspace,
            reads_every_workspace=reads_all,
            project_prefix=project_prefix,
        )

    def _scope_eval_task_queryset(self, queryset):
        # Shared with the AI tool's Resume, so a task id resolves to the same
        # task, or to none, whichever surface asks.
        organization = getattr(self.request, "organization", None)
        if organization is None:
            return queryset.none()
        workspace = getattr(self.request, "workspace", None)
        reads_all = (
            self._reads_every_workspace_for_request(organization)
            if workspace is None
            else False
        )
        return eval_tasks_in_scope(
            queryset,
            organization=organization,
            workspace=workspace,
            reads_every_workspace=reads_all,
        )

    def _scope_project_queryset(self, queryset):
        organization = getattr(self.request, "organization", None)
        if organization is None:
            return queryset.none()
        organization_id = organization.id
        workspace = getattr(self.request, "workspace", None)
        reads_all = (
            self._reads_every_workspace_for_request(organization)
            if workspace is None
            else False
        )
        return queryset.filter(organization_id=organization_id, deleted=False).filter(
            project_workspace_scope_q(
                organization_id,
                workspace,
                reads_every_workspace=reads_all,
                project_prefix="",
            )
        )

    def _scope_custom_eval_config_queryset(self, queryset, project_id=None):
        organization = getattr(self.request, "organization", None)
        if organization is None:
            return queryset.none()
        organization_id = organization.id
        queryset = queryset.filter(
            public_eval_config_scope(self.request),
            deleted=False,
            project__deleted=False,
        ).filter(
            self._project_workspace_scope_q(
                organization_id, organization=organization, project_prefix="project__"
            )
        )
        if project_id:
            queryset = queryset.filter(project_id=project_id)
        return queryset

    def _invalid_eval_ids_for_project(self, eval_ids, project_id):
        requested_ids = {str(eval_id) for eval_id in (eval_ids or [])}
        if not requested_ids:
            return []
        # Primary: the configs are usually created just before the task that
        # uses them, and a lagging replica would report them missing.
        visible_ids = {
            str(eval_id)
            for eval_id in self._scope_custom_eval_config_queryset(
                CustomEvalConfig.objects.using("default"), project_id=project_id
            )
            .filter(id__in=requested_ids)
            .values_list("id", flat=True)
        }
        return sorted(requested_ids - visible_ids)

    def _unmatchable_filter_eval_ids(self, filters, project_id, known_filters=None):
        """EVAL_METRIC filter ids with no eval config in the project.

        Ids already in ``known_filters`` are skipped, so a saved task whose
        filter points at an eval deleted since can still be edited.
        Raises ValueError when ``filters`` has the wrong shape.
        """
        from tracer.selectors.eval_tasks.row_resolver import (
            _eval_filter_metadata_for_filters,
            _task_ui_filters,
            eval_metric_filter_ids,
        )

        ui_filters = _task_ui_filters(filters, include_legacy_date_range=False)
        metadata = _eval_filter_metadata_for_filters(str(project_id), ui_filters) or {}
        known: set[str] = set()
        if known_filters:
            try:
                known = set(
                    eval_metric_filter_ids(
                        _task_ui_filters(known_filters, include_legacy_date_range=False)
                    )
                )
            except ValueError:
                known = set()
        return sorted(
            eval_id
            for eval_id, meta in metadata.items()
            if not meta.config_ids and eval_id not in known
        )

    def _attach_visible_evals(self, task):
        """Show ``task`` with the evaluators visible in the caller's workspace.

        The answer lists the same evaluators as the detail read, so each listed
        id is one this request may see. Like the detail read, it reads at most
        the relation limit and refuses a task linked to more.
        """
        # Primary: the answer reflects the edit saved in this request.
        visible = list(
            self._scope_custom_eval_config_queryset(
                CustomEvalConfig.objects.using("default")
            )
            .filter(eval_tasks__id=task.pk)
            .only("id", "name", "project_id", "created_at")
            .order_by("-created_at", "id")[
                : _EVAL_TASK_LIST_COMPATIBILITY_RELATION_LIMIT + 1
            ]
        )
        if len(visible) > _EVAL_TASK_LIST_COMPATIBILITY_RELATION_LIMIT:
            raise EvalTaskCompatibilityScopeTooBroad
        task._prefetched_objects_cache = {
            **getattr(task, "_prefetched_objects_cache", {}),
            "evals": visible,
        }
        return task

    def scope_eval_task_relations(self, fields):
        """Resolve project and evaluator ids only within the caller's scope.

        EvalTaskSerializer calls this from ``get_fields`` whenever this view is
        in its context: every read and edit, and the edit's contract check.
        """
        if "project" in fields:
            fields["project"].queryset = self._scope_project_queryset(
                Project.objects.all()
            )
        if "evals" in fields:
            # many=True validates through the child, not ManyRelatedField itself.
            evals_field = fields["evals"].child_relation
            evals_field.queryset = self._scope_custom_eval_config_queryset(
                CustomEvalConfig.objects.using("default")
            )

    def get_queryset(self):
        eval_task_id = self.kwargs.get("pk")
        if eval_task_id:
            # The router also sends unknown action names here as a pk. This
            # queryset filters by id before DRF's object lookup can catch an
            # invalid UUID, so normalize it to a 404 before ORM coercion.
            try:
                eval_task_id = uuid_module.UUID(str(eval_task_id))
            except ValueError:
                raise NotFound() from None

        # Get base queryset with automatic filtering from mixin
        queryset = self._scope_eval_task_queryset(super().get_queryset())
        queryset = queryset.select_related("project")
        queryset = queryset.prefetch_related(
            Prefetch(
                "evals",
                queryset=self._scope_custom_eval_config_queryset(
                    CustomEvalConfig.objects.all()
                ).only("id", "name", "project_id"),
            )
        )

        if eval_task_id:
            queryset = queryset.filter(id=eval_task_id)
            if getattr(self, "_locking_detail_edit", False):
                queryset = queryset.select_for_update(of=("self",))

        project_id = self.request.query_params.get("project_id")
        if project_id:
            queryset = queryset.filter(project_id=project_id)

        search_name = self.request.query_params.get("name")
        if search_name:
            queryset = queryset.filter(name__icontains=search_name)

        # A stable tie-breaker is required for numbered read-more pages.
        return queryset.order_by("-created_at", "id")

    def _eval_task_orm_page(self, queryset, query_data, *, include_project_name):
        filters = query_data.get("filters", [])
        sort_params = query_data.get("sort_params", [])
        queryset = _eval_task_list_orm_queryset(
            queryset,
            filters=filters,
            sort_params=sort_params,
            include_project_name=include_project_name,
        )
        if queryset is None:
            return None

        # Both legacy list implementations discard tasks whose related manager
        # has no visible CustomEvalConfig. The related manager subclasses
        # CustomEvalConfig.objects, so deleted configs are invisible here too.
        active_eval = self._scope_custom_eval_config_queryset(
            CustomEvalConfig.objects.all()
        ).filter(eval_tasks=OuterRef("pk"))
        queryset = queryset.annotate(_has_active_eval=Exists(active_eval)).filter(
            _has_active_eval=True
        )
        page_number = query_data.get("page_number", 0)
        page_size = query_data.get("page_size", _EVAL_TASK_LIST_DEFAULT_PAGE_SIZE)
        start = _validate_eval_task_page_depth(page_number, page_size)
        total_rows = queryset.count()
        end = start + int(page_size)
        page_queryset = queryset.prefetch_related(None).select_related("project")[
            start:end
        ]
        tasks = self._attach_bounded_compatibility_evals(list(page_queryset))
        result = _serialize_eval_task_list_page(
            tasks, include_project_name=include_project_name
        )
        return result, total_rows

    def _attach_bounded_compatibility_evals(self, tasks):
        """Attach finite, tenant-scoped eval names without broad prefetches."""

        task_ids = [task.id for task in tasks]
        if not task_ids:
            return tasks

        eval_configs = list(
            self._scope_custom_eval_config_queryset(CustomEvalConfig.objects.all())
            .filter(eval_tasks__id__in=task_ids)
            .annotate(_prefetch_related_val_evaltask_id=F("eval_tasks__id"))
            .only("id", "name", "project_id", "created_at")
            .order_by("_prefetch_related_val_evaltask_id", "-created_at", "id")[
                : _EVAL_TASK_LIST_COMPATIBILITY_RELATION_LIMIT + 1
            ]
        )
        if len(eval_configs) > _EVAL_TASK_LIST_COMPATIBILITY_RELATION_LIMIT:
            raise EvalTaskCompatibilityScopeTooBroad

        evals_by_task = defaultdict(list)
        for config in eval_configs:
            evals_by_task[str(config._prefetch_related_val_evaltask_id)].append(config)
        for task in tasks:
            task._list_evals = evals_by_task[str(task.id)]
            task._prefetched_objects_cache = {
                **getattr(task, "_prefetched_objects_cache", {}),
                "evals": task._list_evals,
            }
        return tasks

    # Mutation contexts include contract validation, relation reads and response
    # serialization. Keep primary_required outside validated_request; browsing
    # deliberately retains replica-eligible prefetches.
    @primary_required
    @validated_request(
        request_serializer=EvalTaskSerializer,
        serializer_context=_eval_task_edit_preflight_context,
    )
    def update(self, request, *args, **kwargs):
        return self._locked_detail_edit(request, *args, **kwargs)

    def _locked_detail_edit(self, request, *args, **kwargs):
        # Validation resolves the pin and checks queued work against this exact
        # revision. A concurrent edit/freeze must not slip in before save.
        lock_cm: AbstractContextManager[Any] = nullcontext()
        if any(key in request.data for key in ("run_condition", "evals", "project")):
            lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
            lookup_value = kwargs.get(lookup_url_kwarg)
            unlocked_task = None
            if lookup_value is not None:
                try:
                    parsed_lookup = uuid_module.UUID(str(lookup_value))
                    unlocked_task = (
                        self.get_queryset()
                        .filter(**{self.lookup_field: parsed_lookup})
                        .first()
                    )
                except (TypeError, ValueError):
                    unlocked_task = None
            target_project = None
            raw_project = request.data.get("project")
            if raw_project:
                try:
                    parsed_project_id = uuid_module.UUID(str(raw_project))
                    target_project = (
                        self._scope_project_queryset(Project.objects.all())
                        .filter(id=parsed_project_id)
                        .first()
                    )
                except (TypeError, ValueError):
                    target_project = None
            if unlocked_task is not None:
                lock_cm = lock_task_graph(
                    instance=unlocked_task, project=target_project
                )
        try:
            with lock_cm, transaction.atomic():
                self._locking_detail_edit = True
                try:
                    return super().update(request, *args, **kwargs)
                finally:
                    self._locking_detail_edit = False
        except EvalTaskCompatibilityScopeTooBroad:
            # Raised by the answer read inside the block above: the edit rolls
            # back, so an edit that cannot be answered saves nothing.
            return self._eval_task_response_too_large()

    def _require_evals_in_task_project(self, serializer):
        """Accept only evaluators of the task's resulting project.

        Create and update_eval_task apply the same rule. Evaluators sent in the
        edit are checked. When the edit moves the task to another project, its
        live stored links are checked against that project too. An edit that
        keeps the project and leaves the evaluators alone keeps every link.
        """
        task = serializer.instance
        data = serializer.validated_data
        project = data.get("project")
        project_id = project.pk if project is not None else task.project_id
        project_changed = project_id != task.project_id
        if "evals" in data:
            eval_ids = [config.pk for config in data["evals"]]
        elif project_changed:
            eval_ids = list(
                task.evals.through.objects.using("default")
                .filter(evaltask_id=task.pk, customevalconfig__deleted=False)
                .values_list("customevalconfig_id", flat=True)
            )
        else:
            eval_ids = None
        if eval_ids is not None and self._invalid_eval_ids_for_project(
            eval_ids, project_id
        ):
            raise ValidationError(
                {"evals": "Evaluators must belong to the task project."}
            )
        if project_changed or "filters" in data:
            filters_to_check = data.get("filters", task.filters)
            known_filters = None if project_changed else task.filters
            try:
                unmatchable_filter_eval_ids = self._unmatchable_filter_eval_ids(
                    filters_to_check, project_id, known_filters=known_filters
                )
            except ValueError as exc:
                raise ValidationError(
                    {"filters": "Task filters must be lists of objects."}
                ) from exc
            if unmatchable_filter_eval_ids:
                raise ValidationError(
                    {
                        "filters": (
                            "Filter references evals not in this project: "
                            + ", ".join(unmatchable_filter_eval_ids)
                        )
                    }
                )

    def _record_sampling_audit(self, eval_task, before_rate, before_policy):
        if (
            before_rate == eval_task.sampling_rate
            and before_policy == eval_task.sampling_policy
        ):
            return
        project = getattr(eval_task, "project", None)
        org_id = getattr(project, "organization_id", None)
        if not org_id:
            return
        user = getattr(self.request, "user", None)
        actor = user if getattr(user, "is_authenticated", False) else None
        AuditLog.objects.create(
            organization_id=org_id,
            actor=actor,
            action=AuditAction.EVAL_TASK_SAMPLING_UPDATED,
            scope=AuditScope.WORKSPACE,
            target_id=eval_task.id,
            metadata={
                "task_id": str(eval_task.id),
                "task_name": eval_task.name,
                "project_id": (
                    str(eval_task.project_id) if eval_task.project_id else None
                ),
                "old_sampling_rate": before_rate,
                "new_sampling_rate": eval_task.sampling_rate,
                "old_sampling_policy": before_policy,
                "new_sampling_policy": eval_task.sampling_policy,
            },
        )

    def perform_update(self, serializer):
        # Runs under the task row lock taken by _locked_detail_edit.
        self._require_evals_in_task_project(serializer)
        before_rate = serializer.instance.sampling_rate
        before_policy = serializer.instance.sampling_policy
        super().perform_update(serializer)
        self._record_sampling_audit(serializer.instance, before_rate, before_policy)
        # The detail edit answers with the evaluators the detail read shows:
        # those visible in the caller's workspace. An edit that does not send
        # evaluators keeps every stored link, including links to evaluators of
        # other workspaces; an edit that sends them replaces the set.
        self._attach_visible_evals(serializer.instance)

    @primary_required
    @validated_request(
        request_serializer=EvalTaskSerializer,
        partial_request_validation=True,
        strict_request_validation=False,
        serializer_context=_eval_task_edit_preflight_context,
    )
    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self._locked_detail_edit(request, *args, **kwargs)

    @transaction.atomic
    def perform_destroy(self, instance):
        # Cascade soft-delete to the task's loggers and eval results so they
        # don't outlive the deleted task (mirrors bulk_delete and
        # mark_eval_tasks_deleted). Lock order: InstantEvalRun -> EvalTask ->
        # EvalLogger.
        end_instant_runs([instance.id])
        instance.delete()
        now = timezone.now()
        EvalTaskLogger.objects.filter(eval_task_id=instance.id).update(
            deleted=True, deleted_at=now
        )
        soft_delete_eval_results(EvalLogger.objects.filter(eval_task_id=instance.id))

    @primary_required
    @validated_request(
        request_serializer=EvalTaskSerializer,
        responses={
            200: EvalTaskCreateResponseSerializer,
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
        serializer_context=_eval_task_view_context,
    )
    def create(self, request, *args, **kwargs):
        try:
            with _normalize_eval_task_create_failure(preserve_validation_errors=True):
                data = request.data.copy()
                data["status"] = EvalTaskStatus.PENDING
                filters = data.get("filters") or {}
                project_id = data.get("project")
                if (
                    project_id
                    and not self._scope_project_queryset(Project.objects.all())
                    .filter(id=project_id)
                    .exists()
                ):
                    return self._gm.bad_request("Project not found")
                if project_id:
                    filters["project_id"] = project_id
                data["filters"] = filters

                data["last_run"] = timezone.now().strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                serializer = self.get_serializer(data=data)
                serializer.is_valid(raise_exception=True)
                reuse_existing = serializer.validated_data.pop("reuse_existing", False)
                invalid_eval_ids = self._invalid_eval_ids_for_project(
                    [
                        eval_config.id
                        for eval_config in serializer.validated_data["evals"]
                    ],
                    project_id,
                )
                if invalid_eval_ids:
                    return self._gm.bad_request(
                        "Eval configs not found for project: "
                        + ", ".join(invalid_eval_ids)
                    )
                try:
                    unmatchable_filter_eval_ids = self._unmatchable_filter_eval_ids(
                        serializer.validated_data.get("filters"), project_id
                    )
                except ValueError:
                    return self._gm.bad_request(
                        "Task filters must be lists of objects."
                    )
                if unmatchable_filter_eval_ids:
                    return self._gm.bad_request(
                        "Filter references evals not in this project: "
                        + ", ".join(unmatchable_filter_eval_ids)
                    )
                if not reuse_existing:
                    refusal = _unresolved_mapping_refusal(serializer.validated_data)
                    if refusal:
                        return self._gm.bad_request(refusal)

                def can_see_project(locked_id):
                    # Read again on the primary, under the project lock. A
                    # request with no workspace is handed no existing task
                    # unless its caller administers the organization.
                    organization = self._get_request_organization()
                    if organization is None:
                        return False
                    if not getattr(request, "workspace", None) and not (
                        OrganizationMembership.no_workspace_objects.using("default")
                        .filter(
                            organization_id=organization.id,
                            user_id=request.user.id,
                            is_active=True,
                        )
                        .filter(org_admin_q())
                        .exists()
                    ):
                        return False
                    return (
                        self._scope_project_queryset(Project.objects.using("default"))
                        .filter(id=locked_id)
                        .exists()
                    )

                # DRF saves the row before assigning its M2M relations. Both must
                # roll back together if any part of persistence fails.
                with transaction.atomic(using="default"):
                    # Opt-in: a matching live task is handed back with its
                    # status, not saved again, and its workflow is not started
                    # a second time.
                    existing = (
                        _locked_matching_live_task(
                            serializer.validated_data,
                            can_see_project=can_see_project,
                        )
                        if reuse_existing
                        else None
                    )
                    if existing is not None:
                        existing_id, existing_status = existing
                        return self._gm.success_response(
                            {"id": existing_id, "matched_status": existing_status}
                        )
                    if reuse_existing:
                        refusal = _unresolved_mapping_refusal(serializer.validated_data)
                        if refusal:
                            return self._gm.bad_request(refusal)
                    if serializer.validated_data.get("run_condition"):
                        with lock_task_graph(
                            project=serializer.validated_data["project"]
                        ):
                            validate_run_condition(serializer.validated_data)
                            eval_task = serializer.save()
                    else:
                        eval_task = serializer.save()

        except ValidationError as exc:
            return self._gm.bad_request(exc.detail)
        except FilterPrincipalContextError as exc:
            return self._gm.bad_request(str(exc))
        except _EvalTaskCreateFailure as failure:
            logger.warning(
                "eval_task.create_failed",
                error_type=failure.error_type,
                exc_info=False,
            )
            return self._gm.bad_request("Evaluation task could not be created")

        def dispatch_saved_task():
            try:
                with _normalize_eval_task_create_failure(
                    preserve_validation_errors=False
                ):
                    # Initial, non-replacing start only. An uncertain acknowledgement
                    # cannot justify a second start or any saved-state compensation.
                    start_eval_task_workflow_sync(eval_task)
            except _EvalTaskCreateFailure as failure:
                logger.warning(
                    "eval_task.create_start_unconfirmed",
                    error_type=failure.error_type,
                    exc_info=False,
                )

        # Outside the failed-create boundary: dispatch must see the actual
        # primary commit, including any outer transaction. An outer rollback
        # discards this callback. HTTP 200 acknowledges saving, not running.
        transaction.on_commit(dispatch_saved_task, using="default", robust=True)
        return self._gm.success_response({"id": eval_task.id})

    @action(detail=False, methods=["get"], pagination_class=None)
    @validated_request(
        query_serializer=_BoundedEvalTaskListQuerySerializer,
        responses={
            200: _EvalTaskListResponseSerializer,
            400: ApiErrorResponseSerializer,
            422: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
    )
    @_bounded_eval_task_read
    def list_eval_tasks(self, request, *args, **kwargs):
        """
        List Eval Tasks filtered
        """
        try:
            query_data = request.validated_query_data
            _validate_eval_task_page_depth(
                query_data.get("page_number", 0),
                query_data.get("page_size", _EVAL_TASK_LIST_DEFAULT_PAGE_SIZE),
            )

            queryset = self.get_queryset()
            if query_data.get("source_type") == SOURCE_TYPE_DATASET:
                queryset = queryset.filter(
                    filters__source_type=SOURCE_TYPE_DATASET
                ).exclude(run_type=RunType.CONTINUOUS)
            orm_page = self._eval_task_orm_page(
                queryset, query_data, include_project_name=False
            )
            if orm_page is not None:
                result, total_rows = orm_page
            else:
                # Compatibility path for arbitrary result-dict filters/sorts
                # whose FilterEngine behavior cannot be translated exactly.
                # Preserve those semantics for normal scopes, but never hydrate
                # an unbounded task population merely to return one page.
                compatibility_rows = self._attach_bounded_compatibility_evals(
                    _bounded_eval_task_compatibility_rows(queryset)
                )
                result = _serialize_eval_task_list_page(
                    [task for task in compatibility_rows if task._list_evals],
                    include_project_name=False,
                )

                filters = query_data.get("filters", [])
                if filters:
                    result = FilterEngine(result).apply_filters(filters)

                sort_params = query_data.get("sort_params", [])
                if sort_params:
                    for sort_param in reversed(sort_params):
                        sort_key = sort_param.get("column_id")
                        reverse = sort_param.get("direction", "asc") == "desc"

                        def sort_key_func(x):
                            value = x.get(sort_key)  # noqa: B023
                            return (value is None, value)

                        result.sort(key=sort_key_func, reverse=reverse)

                total_rows = len(result)
                page_number = query_data.get("page_number", 0)
                page_size = query_data.get(
                    "page_size", _EVAL_TASK_LIST_DEFAULT_PAGE_SIZE
                )
                start = int(page_number) * int(page_size)
                result = result[start : start + int(page_size)]

            # Update config to include project name
            config = get_default_eval_task_config()

            response = {
                "metadata": {
                    "total_rows": total_rows,
                },
                "table": result,
                "config": config,
            }

            _ensure_eval_task_response_bounded(response)

            return self._gm.success_response(response)

        except (ReadDeadlineExceeded, DatabaseError):
            raise
        except EvalTaskCompatibilityScopeTooBroad:
            return self._gm.custom_error_response(
                drf_status.HTTP_422_UNPROCESSABLE_ENTITY,
                (
                    "This filter or sort is too broad to evaluate exactly. "
                    "Select a project or enter a more specific name and retry."
                ),
                code="eval_task_filter_scope_too_large",
            )
        except EvalTaskPageDepthExceeded:
            return self._eval_task_page_depth_response()
        except EvalTaskResponseTooLarge:
            return self._eval_task_response_too_large()
        except Exception as exc:
            logger.exception(
                "eval_task.list_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation tasks could not be loaded")

    # Maximum number of distinct error groups returned per task. Most tasks
    # produce 1-5 distinct error types; this cap is a safety net for tasks
    # with many varied custom-eval failures and keeps the payload bounded.
    _ERROR_GROUPS_LIMIT = settings.EVAL_TASK_ERROR_GROUPS_LIMIT
    _WARNING_GROUPS_LIMIT = settings.EVAL_TASK_WARNING_GROUPS_LIMIT
    _WARNING_LOG_SCAN_LIMIT = settings.EVAL_TASK_WARNING_LOG_SCAN_LIMIT

    @validated_request(
        manual_parameters=[
            openapi.Parameter(
                "eval_task_id",
                openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                format=openapi.FORMAT_UUID,
                required=True,
            )
        ],
        responses={
            200: EvalTaskLogsResponseSerializer,
            400: ApiErrorResponseSerializer,
            422: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    @_bounded_eval_task_read(cap_statements=True)
    def get_eval_task_logs(self, request, *args, **kwargs):
        try:
            eval_task_id = self.request.query_params.get("eval_task_id")
            eval_task = (
                self._scope_eval_task_queryset(EvalTask.objects)
                .only(
                    "id",
                    "project_id",
                    "created_at",
                    "updated_at",
                    "start_time",
                    "end_time",
                    "status",
                    "failure_reason",
                    "run_type",
                    "row_type",
                )
                .get(id=eval_task_id)
            )

            # Progress counts — cheap aggregate, indexed COUNTs. Counted by the
            # entry's lifecycle ``status`` (not the ``error``/``skipped_reason``
            # result columns): a pending/running entry has error=False and
            # skipped_reason=null, so result-column counting would tally every
            # not-yet-run entry as a success. ``total_count`` is every
            # materialized entry (the manager already excludes soft-deleted),
            # so while a task is pending Total shows the full set and success/
            # errors start at 0 and climb as the drain executes.
            # The status above is read from the primary, so the counts, error
            # groups and warnings are too: a replica behind the drain would pair
            # "completed" with unfinished tallies, and the UI stops polling then.
            entries = EvalLogger.objects.using("default")
            # A continuous task never ends, so its counts, error groups and
            # warnings cover only its newest entries (``counts_sampled``).
            scope, counts_sampled = _eval_task_logs_scope(
                entries.filter(eval_task_id=eval_task_id, deleted=False),
                eval_task.run_type,
            )
            counts = scope.aggregate(
                total_count=Count("id"),
                # Distinct spans/traces/sessions/calls the entries cover; the
                # UI's "Total Spans" card reads this, not the per-eval total.
                target_count=Count(
                    _EVAL_TASK_TARGET_FIELD.get(
                        eval_task.row_type, "observation_span_id"
                    ),
                    distinct=True,
                ),
                success_count=Count("id", filter=Q(status=EvalEntryStatus.COMPLETED)),
                errors_count=Count("id", filter=Q(status=EvalEntryStatus.ERRORED)),
                # Skipped: the eval never ran (e.g. a mapped span attribute
                # was absent). Counted separately so it stays out of the
                # success and failure tallies.
                skipped_count=Count("id", filter=Q(status=EvalEntryStatus.SKIPPED)),
                # Rows carrying at least one warning. A row can carry more
                # than one, so this is not the sum of the group counts; the
                # UI labels it "runs with warnings" for that reason.
                warnings_count=Count(
                    "id",
                    filter=Q(
                        status=EvalEntryStatus.COMPLETED,
                        output_metadata__has_key="warnings",
                    ),
                ),
            )

            # ── Pre-aggregate error groups in SQL ──
            #
            # Previously this endpoint returned a raw ArrayAgg of every
            # error string — for tasks with thousands of failures that's
            # multi-MB of payload, slow to serialize, and forced the
            # frontend to walk every string just to count duplicates.
            #
            # Instead we normalize each error in the DB (strip the
            # uniform "Error during evaluation: " prefix and the trailing
            # " for span <uuid>" so duplicates collapse), GROUP BY the
            # normalized form, and return one row per distinct error type
            # with a count and one sample. The payload becomes ~100 bytes
            # per group instead of ~200 bytes per error row.
            #
            # The frontend's classifier (classifyTaskError.js) does a
            # second pattern-match pass on the sample to attach a title,
            # icon, severity, and "How to fix" hints. The normalization
            # rules here are kept in sync with that classifier — see
            # core-frontend/src/sections/common/EvalsTasks/classifyTaskError.js
            error_group_rows = list(
                _bounded_eval_task_error_groups_queryset(scope)[
                    : self._ERROR_GROUPS_LIMIT + 1
                ]
            )
            error_groups = [
                {
                    "normalized": row["normalized"] or "Unknown error",
                    "count": row["count"],
                    "sample": _bounded_usage_preview(
                        row["sample"], row["sample_length"]
                    ),
                }
                for row in error_group_rows[: self._ERROR_GROUPS_LIMIT]
            ]
            error_text_truncated = any(
                (row["sample_length"] or 0) > _EVAL_TASK_ERROR_TEXT_MAX_CHARS
                for row in error_group_rows[: self._ERROR_GROUPS_LIMIT]
            )

            warning_rows = list(
                _bounded_eval_task_warning_rows_queryset(scope)[
                    : self._WARNING_LOG_SCAN_LIMIT
                ]
            )
            (
                warning_groups,
                warning_group_count,
                warning_text_truncated,
            ) = _build_eval_task_warning_groups(
                warning_rows,
                group_limit=self._WARNING_GROUPS_LIMIT,
            )

            start_time = eval_task.start_time
            end_time = eval_task.end_time
            if eval_task.run_type != RunType.CONTINUOUS and eval_task.status in (
                EvalTaskStatus.COMPLETED,
                EvalTaskStatus.FAILED,
            ):
                if start_time is None:
                    start_time = eval_task.created_at
                if end_time is None:
                    end_time = eval_task.updated_at
                if (
                    start_time is not None
                    and end_time is not None
                    and end_time < start_time
                ):
                    end_time = start_time

            result = {
                "start_time": start_time,
                "end_time": end_time,
                # Task status travels with the counts (same response) so the
                # frontend can keep polling until it observes a terminal status,
                # and the fetch that first sees "completed" already carries the
                # final tallies — no off-by-one-tick stale count.
                "status": eval_task.status,
                "failure_reason": eval_task.visible_failure_reason,
                # Duration is only meaningful for historical runs (which finalize
                # with an end_time). Continuous tasks never end, so the frontend
                # hides the Duration card based on this.
                "run_type": eval_task.run_type,
                "errors_count": counts["errors_count"],
                "success_count": counts["success_count"],
                "skipped_count": counts["skipped_count"],
                "warnings_count": counts["warnings_count"],
                "total_count": counts["total_count"],
                "target_count": counts["target_count"],
                "counts_sampled": counts_sampled,
                "counts_row_limit": _EVAL_TASK_LOGS_COUNT_ROW_LIMIT,
                "error_groups": error_groups,
                "warning_groups": warning_groups,
                # Indicates whether we capped at _ERROR_GROUPS_LIMIT — the
                # frontend can show a "showing top 50 error types" hint.
                "error_groups_truncated": len(error_group_rows)
                > self._ERROR_GROUPS_LIMIT
                or error_text_truncated,
                "warning_groups_truncated": counts["warnings_count"]
                > self._WARNING_LOG_SCAN_LIMIT
                or warning_group_count > self._WARNING_GROUPS_LIMIT
                or warning_text_truncated,
                "row_type": eval_task.row_type,
            }

            _ensure_eval_task_response_bounded(result)
            return self._gm.success_response(result)

        except (ReadDeadlineExceeded, DatabaseError):
            raise
        except EvalTask.DoesNotExist:
            return self._gm.bad_request(f"EvalTask with id {eval_task_id} not found.")
        except EvalTaskResponseTooLarge:
            return self._eval_task_response_too_large()
        except Exception as exc:
            logger.exception(
                "eval_task.logs_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation task logs could not be loaded")

    # ──────────────────────────────────────────────────────────────────
    # GET /tracer/eval-task/get_usage/
    #
    # Stats row + time-series chart + paginated logs for one eval task.
    # Mirrors `EvalUsageStatsView`'s response shape so the frontend reuses
    # `UsageChart`, `DataTable` and `DataTablePagination` unchanged. The
    # computations use the bounded helpers above so this request cannot expand
    # into an unbounded task-history scan.
    # ──────────────────────────────────────────────────────────────────
    @validated_request(
        query_serializer=EvalTaskUsageQuerySerializer,
        responses={
            200: EvalTaskUsageResponseSerializer,
            400: ApiErrorResponseSerializer,
            422: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    @_bounded_eval_task_read
    def get_usage(self, request, *args, **kwargs):
        try:
            query_data = request.validated_query_data
            eval_task_id = str(query_data["eval_task_id"])
            is_aggregation = (
                query_data["eval_aggregation"] or query_data["span_aggregation"]
            )
            eval_task_qs = self._scope_eval_task_queryset(EvalTask.objects).only(
                "id", "project_id"
            )
            if query_data["include_summary"] and not is_aggregation:
                configured_evals_qs = self._scope_custom_eval_config_queryset(
                    CustomEvalConfig.objects.select_related("eval_template")
                ).only(
                    "id",
                    "name",
                    "model",
                    "eval_template_id",
                    "eval_template__id",
                    "eval_template__output_type_normalized",
                )
                eval_task_qs = eval_task_qs.prefetch_related(
                    Prefetch("evals", queryset=configured_evals_qs)
                )
            eval_task = eval_task_qs.filter(id=eval_task_id).first()
            if eval_task is None:
                return self._gm.bad_request(
                    f"EvalTask with id {eval_task_id} not found."
                )

            # ── Query params ──
            page_size = query_data["page_size"]
            period = query_data["period"]
            # Optional eval filter — tasks may run multiple evals; the UI
            # passes this when the user picks one from the dropdown.
            eval_id = query_data.get("eval_id")
            eval_id_filter = str(eval_id) if eval_id else None
            requested_start = query_data.get("start_date")
            requested_end = query_data.get("end_date")
            if requested_start is not None and requested_end is not None:
                start_date = requested_start
                end_date = requested_end
                period_requested = "custom"
                period_used = "custom"
            else:
                end_date = timezone.now()
                start_date = end_date - _USAGE_PERIOD_DELTAS[period]
                period_requested = period
                period_used = period

            # ── Aggregation short-circuit ──
            # When either flag is set, return ONLY the aggregated payload.
            # Soft-deleted rows are excluded (intentional departure from the
            # legacy path) so rollups reflect the user's current view of
            # the data. For compatibility, optional explicit bounds apply
            # inclusively to the linked span's created_at, or to the result's
            # own when the span has no Postgres row. With no explicit bounds
            # this stays task-wide and reads no span at all.
            #
            # Spans-only semantics: session-target rows (``observation_span_id
            # IS NULL``) are excluded from both aggregations so the row set
            # is consistent whether or not a date range is supplied.
            #
            # The finite newest-first aggregation page publishes explicit
            # completeness metadata instead of silently scanning all history.
            eval_aggregation = query_data["eval_aggregation"]
            span_aggregation = query_data["span_aggregation"]
            if is_aggregation:
                agg_base_qs = EvalLogger.objects.filter(
                    eval_task_id=str(eval_task_id),
                    deleted=False,
                )
                if eval_id_filter:
                    agg_base_qs = agg_base_qs.filter(
                        custom_eval_config_id=eval_id_filter
                    )
                aggregation_candidate_ids, aggregation_sampled = (
                    _bounded_usage_aggregation_rows(agg_base_qs)
                )
                aggregation_rows = _hydrate_usage_aggregation_rows(
                    aggregation_candidate_ids,
                    span_start=requested_start,
                    span_end=requested_end,
                )
                aggregation_metadata = _usage_aggregation_metadata(
                    candidate_count=len(aggregation_candidate_ids),
                    sampled=aggregation_sampled,
                    matched_count=len(aggregation_rows),
                )
                agg_response = {
                    "eval_task_id": str(eval_task_id),
                    "aggregation_metadata": aggregation_metadata,
                }
                if requested_start is not None or requested_end is not None:
                    agg_response.update(
                        period_requested="custom",
                        period_used="custom",
                    )
                if eval_aggregation:
                    agg_response["eval_aggregation"] = _compute_eval_aggregation(
                        aggregation_rows
                    )
                if span_aggregation:
                    agg_response["span_aggregation"] = _compute_span_aggregation(
                        aggregation_rows
                    )
                _ensure_eval_task_response_bounded(agg_response)
                return self._gm.success_response(agg_response)

            # ── Configured evals on this task (drives the filter dropdown) ──
            # Read the task's finite configured-eval relation. Deriving this
            # dropdown through all historical EvalLogger rows made an empty
            # selected period scan the task's entire history before paging.
            include_summary = query_data["include_summary"]
            evals_meta = []
            if include_summary:
                configured_eval_configs = list(eval_task.evals.all())
                evals_meta = [
                    {
                        "id": str(config.id),
                        "name": config.name or "Evaluation",
                        "output_type": (
                            config.eval_template.output_type_normalized
                            if config.eval_template
                            else "pass_fail"
                        ),
                        "template_id": (
                            str(config.eval_template_id)
                            if config.eval_template_id
                            else None
                        ),
                        "model": config.model,
                    }
                    for config in configured_eval_configs
                ]

            # ── Base queryset ──
            # Only successful runs are usage; get_eval_task_logs keeps
            # reporting every run. Soft-deleted predecessor work items are
            # excluded so re-evaluation never double-counts a superseded
            # result and the partial time index stays applicable.
            base_qs = _successful_usage_queryset(
                EvalLogger.objects.filter(
                    eval_task_id=str(eval_task_id),
                    deleted=False,
                )
            )
            if eval_id_filter:
                base_qs = base_qs.filter(custom_eval_config_id=eval_id_filter)

            period_qs = base_qs.filter(
                created_at__gte=start_date,
                created_at__lt=end_date,
            )
            total_runs = 0
            total_runs_is_lower_bound = False
            period_rows = []
            period_sampled = False
            if include_summary:
                total_runs, total_runs_is_lower_bound = _bounded_usage_count(base_qs)
                period_rows, period_sampled = _bounded_period_usage_rows(period_qs)
                runs_period = len(period_rows)
            else:
                runs_period, period_sampled = _bounded_usage_count(period_qs)

            # ── Chart data — bucket by period and aggregate ──
            chart_data = []
            if include_summary and runs_period > 0:
                bucket_delta = _usage_bucket_delta(
                    period,
                    start_date,
                    end_date,
                    custom=period_used == "custom",
                )
                aggregate_rows = _aggregate_usage_chart_rows(period_rows, bucket_delta)
                chart_data = _build_usage_chart(
                    aggregate_rows,
                    start_date,
                    end_date,
                    bucket_delta,
                )

            # ── Paginated logs ──
            # Load scalar log/config/session fields in one bounded page. Span
            # JSON is deliberately projected in one separate PK-IN query below,
            # so a page never transfers each span's unrestricted attribute map.
            logs_qs = _bounded_usage_logs_queryset(period_qs)
            show_ran_on = getattr(settings, "EVAL_RAN_ON_LABEL_ENABLED", True) is True
            if show_ran_on:
                logs_qs = logs_qs.annotate(
                    usage_ran_on_model=Left(
                        KT("output_metadata__ran_on_model"),
                        _USAGE_DETAIL_TEXT_MAX_CHARS,
                    ),
                    # The model an agent evaluator was given for this run.
                    usage_agent_model=Left(
                        KT("output_metadata__agent_metadata__model_used"),
                        _USAGE_DETAIL_TEXT_MAX_CHARS,
                    ),
                )

            page_number = query_data["page"]
            offset = (page_number - 1) * page_size
            logs_page = list(logs_qs[offset : offset + page_size + 1])
            if page_number > 1 and not logs_page:
                if period_sampled:
                    return self._gm.bad_request(
                        "Evaluation usage page is out of range."
                    )
                last_page = (
                    min(
                        max(1, math.ceil(runs_period / page_size)),
                        EVAL_TASK_USAGE_MAX_PAGE,
                    )
                    if runs_period > 0
                    else 1
                )
                page_number = min(page_number, last_page)
                offset = (page_number - 1) * page_size
                logs_page = (
                    list(logs_qs[offset : offset + page_size + 1])
                    if runs_period > 0
                    else []
                )
            more_rows_exist = len(logs_page) > page_size
            if more_rows_exist:
                logs_page = logs_page[:page_size]
            page_limit_reached = (
                more_rows_exist and page_number == EVAL_TASK_USAGE_MAX_PAGE
            )
            has_more = more_rows_exist and not page_limit_reached

            span_context_by_log = _bounded_usage_span_context(
                logs_page, project_id=eval_task.project_id
            )
            log_items = []
            for log in logs_page:
                # Derive a Pass/Fail label and a normalized 0-1 score from
                # the typed output columns. EvalLogger splits output across
                # output_bool / output_float / output_str depending on the
                # eval template's output type — see the model definition.
                if log.status != EvalEntryStatus.COMPLETED or log.error:
                    # The queryset is success-only. Keep this defense in depth
                    # so a future caller cannot render failed, in-flight or
                    # skipped work as a successful evaluation.
                    continue
                elif log.output_bool is True:
                    result_label = "Passed"
                    score = 1.0
                    status = "success"
                elif log.output_bool is False:
                    result_label = "Failed"
                    score = 0.0
                    status = "success"
                elif log.output_float is not None:
                    score = float(log.output_float)
                    result_label = "Passed" if score >= 0.5 else "Failed"
                    status = "success"
                elif log.usage_output_str_length:
                    result_label = log.usage_output_str[:50]
                    score = None
                    status = "success"
                else:
                    result_label = ""
                    score = None
                    status = "success"

                span_context = span_context_by_log.get(str(log.id))
                trace_session = log.trace_session
                config = log.custom_eval_config
                target_type = log.target_type

                # Build a short input summary. Span-target and trace-target
                # rows both have an observation_span (trace target = root
                # span); session-target rows fall back to the session name.
                input_str = ""
                if span_context:
                    input_value = span_context.get("input")
                    if isinstance(input_value, (dict, list)):
                        input_str = json.dumps(input_value, default=str)[:200]
                    elif input_value not in (None, ""):
                        input_str = str(input_value)[:200]
                    else:
                        input_str = (span_context.get("name") or "")[:200]
                elif trace_session:
                    input_str = (trace_session.name or "")[:200]

                reason = _bounded_usage_preview(
                    log.usage_reason,
                    log.usage_reason_length,
                )

                warnings = _parse_usage_json_preview(
                    log.usage_warnings,
                    log.usage_warnings_length,
                )
                if isinstance(warnings, dict):
                    warnings = [warnings]
                elif not isinstance(warnings, list):
                    warnings = []
                results_explanation = _parse_usage_json_preview(
                    log.usage_results_explanation,
                    log.usage_results_explanation_length,
                )
                omitted_fields = list((span_context or {}).get("omitted_fields") or [])
                if log.observation_span_id and not span_context:
                    omitted_fields.append("span_context")
                for field_name, value, original_length in (
                    ("reason_tail", log.usage_reason, log.usage_reason_length),
                    (
                        "output_str_tail",
                        log.usage_output_str,
                        log.usage_output_str_length,
                    ),
                    (
                        "error_message_tail",
                        log.usage_error_message,
                        log.usage_error_message_length,
                    ),
                    ("warnings_tail", log.usage_warnings, log.usage_warnings_length),
                    (
                        "results_explanation_tail",
                        log.usage_results_explanation,
                        log.usage_results_explanation_length,
                    ),
                ):
                    if _usage_preview_was_truncated(value, original_length):
                        omitted_fields.append(field_name)

                log_items.append(
                    {
                        "id": str(log.id),
                        "input": input_str,
                        "result": result_label,
                        "score": score,
                        "reason": reason,
                        "status": status,
                        "source": "eval_task",
                        "warnings": warnings or [],
                        "created_at": (
                            log.created_at.isoformat() if log.created_at else ""
                        ),
                        # Cross-references for the side panel — let users
                        # jump back to the source span/trace/session in the
                        # observe page. Span and trace rows expose span/trace
                        # IDs (trace target = root span); session rows expose
                        # session_id with both other IDs NULL.
                        "span_id": (
                            str(log.observation_span_id)
                            if log.observation_span_id
                            else None
                        ),
                        "trace_id": (
                            str(span_context.get("trace_id"))
                            if span_context and span_context.get("trace_id")
                            else str(log.trace_id)
                            if log.trace_id
                            else None
                        ),
                        # Off the row's own FK column: the target FKs are
                        # unconstrained, so a run can reference a session with
                        # no PG row and must still report what it evaluated.
                        "session_id": (
                            str(log.trace_session_id) if log.trace_session_id else None
                        ),
                        "eval_id": str(config.id) if config else None,
                        "eval_name": config.name if config else None,
                        "model": config.model if config else None,
                        "detail": {
                            "detail_complete": not omitted_fields,
                            "omitted_fields": omitted_fields,
                            "eval_name": config.name if config else None,
                            "model": config.model if config else None,
                            "warnings": warnings or [],
                            "output_type": (
                                config.eval_template.output_type_normalized
                                if config and config.eval_template
                                else None
                            ),
                            # PR3: target_type lets the FE side panel switch
                            # labels per row (Span ID vs Session ID etc.)
                            # without having to look up the parent EvalTask.
                            "target_type": target_type,
                            "span_name": (
                                span_context.get("name") if span_context else None
                            ),
                            "span_id": (
                                str(log.observation_span_id)
                                if log.observation_span_id
                                else None
                            ),
                            "trace_id": (
                                str(span_context.get("trace_id"))
                                if span_context and span_context.get("trace_id")
                                else str(log.trace_id)
                                if log.trace_id
                                else None
                            ),
                            "session_id": (
                                str(log.trace_session_id)
                                if log.trace_session_id
                                else None
                            ),
                            "session_name": (
                                trace_session.name if trace_session else None
                            ),
                            "output_bool": log.output_bool,
                            "output_float": log.output_float,
                            "output_str": _bounded_usage_preview(
                                log.usage_output_str,
                                log.usage_output_str_length,
                            ),
                            "results_explanation": results_explanation,
                            "error_message": _bounded_usage_preview(
                                log.usage_error_message,
                                log.usage_error_message_length,
                            ),
                            "input_variables": (
                                span_context.get("input_variables", {})
                                if span_context
                                else {}
                            ),
                        },
                    }
                )
                if show_ran_on:
                    run_detail = log_items[-1]["detail"]
                    # An agent run's own record wins: the eval's model may
                    # have been edited since the run.
                    run_detail["model"] = log.usage_agent_model or run_detail["model"]
                    run_detail["ran_on_label"] = ran_on_label(
                        log.usage_ran_on_model, run_detail["model"]
                    )

            next_url = (
                replace_query_param(
                    request.build_absolute_uri(), "page", page_number + 1
                )
                if has_more
                else None
            )
            previous_url = (
                replace_query_param(
                    request.build_absolute_uri(), "page", page_number - 1
                )
                if page_number > 1
                else None
            )
            logs_count, logs_total_pages, logs_count_is_lower_bound = (
                _usage_logs_page_metadata(
                    runs_period=runs_period,
                    period_sampled=period_sampled,
                    page_number=page_number,
                    page_size=page_size,
                    page_row_count=len(log_items),
                    more_rows_exist=more_rows_exist,
                    page_limit_reached=page_limit_reached,
                )
            )
            logs_result = {
                "count": logs_count,
                "next": next_url,
                "previous": previous_url,
                "results": log_items,
                "total_pages": logs_total_pages,
                "current_page": page_number,
                "has_more": has_more,
                "count_is_lower_bound": logs_count_is_lower_bound,
                "page_limit_reached": page_limit_reached,
            }
            response: dict[str, Any] = {
                "eval_task_id": str(eval_task_id),
                "logs": logs_result,
                # The selected window is never silently widened to all task
                # history. Empty periods remain bounded, honest empty charts.
                "period_requested": period_requested,
                "period_used": period_used,
            }
            if include_summary:
                summary_sampled = period_sampled or total_runs_is_lower_bound
                response.update(
                    stats={
                        "total_runs": total_runs,
                        "runs_period": runs_period,
                        # Usage is successful runs only, so these three are
                        # constant.
                        "success_count": runs_period,
                        "error_count": 0,
                        "pass_rate": 100.0 if runs_period else 0,
                        "total_runs_is_lower_bound": total_runs_is_lower_bound,
                        "runs_period_is_lower_bound": period_sampled,
                    },
                    evals=evals_meta,
                    chart=chart_data,
                    query_complete=not summary_sampled,
                    query_status="sampled" if summary_sampled else "complete",
                    query_sampled=summary_sampled,
                    provenance="newest_eval_task_rows",
                )
                if summary_sampled:
                    response["error"] = "sample_limit"
            _ensure_eval_task_response_bounded(response)
            return self._gm.success_response(response)

        except (ReadDeadlineExceeded, DatabaseError):
            raise
        except ValidationError as exc:
            return self._gm.bad_request(exc.detail)
        except EvalTaskResponseTooLarge:
            return self._eval_task_response_too_large()
        except Exception as exc:
            logger.exception(
                "eval_task.get_usage_failed",
                error_type=type(exc).__name__,
                eval_task_id=request.query_params.get("eval_task_id"),
            )
            return self._gm.bad_request("Evaluation task usage could not be loaded")

    @validated_request(
        request_serializer=EvalTaskDeleteRequestSerializer,
        responses={
            200: EvalTaskMessageResponseSerializer,
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["post"])
    def mark_eval_tasks_deleted(self, request, *args, **kwargs):
        try:
            eval_task_ids = self.request.data.get("eval_task_ids", [])
            if not eval_task_ids:
                return self._gm.bad_request("No eval task IDs provided")

            if not isinstance(eval_task_ids, list):
                return self._gm.bad_request("eval_task_ids must be a list")

            for eid in eval_task_ids:
                try:
                    uuid_module.UUID(str(eid))
                except (ValueError, AttributeError):
                    return self._gm.bad_request(f"Invalid UUID: {eid}")

            eval_tasks = self._scope_eval_task_queryset(EvalTask.objects).filter(
                id__in=eval_task_ids,
            )
            if not eval_tasks.exists():
                return self._gm.bad_request("No eval tasks found for the provided IDs")

            running_tasks = eval_tasks.filter(status=EvalTaskStatus.RUNNING)
            if running_tasks.exists():
                return self._gm.bad_request(
                    "Cannot delete running eval tasks. Pause them first."
                )

            # Only the tasks found in the caller's scope, read before the update
            # below hides them from this queryset.
            scoped_task_ids = [
                str(task_id) for task_id in eval_tasks.values_list("id", flat=True)
            ]

            with transaction.atomic():
                # Their Instant eval runs end with them; workflows pause on commit.
                end_instant_runs(scoped_task_ids)
                eval_tasks.update(
                    deleted=True,
                    deleted_at=timezone.now(),
                    status=EvalTaskStatus.DELETED,
                    failure_reason=None,
                )

                EvalTaskLogger.objects.filter(eval_task_id__in=scoped_task_ids).update(
                    deleted=True, deleted_at=timezone.now()
                )
                soft_delete_eval_results(
                    EvalLogger.objects.filter(eval_task_id__in=scoped_task_ids)
                )

            return self._gm.success_response(
                {"message": "Eval tasks marked as deleted successfully"}
            )

        except Exception as exc:
            logger.exception(
                "eval_task.delete_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation tasks could not be deleted")

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        query_serializer=EvalTaskIdQuerySerializer,
        responses={
            200: EvalTaskMessageResponseSerializer,
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["post"])
    def pause_eval_task(self, request, *args, **kwargs):
        try:
            eval_task_id = self.request.query_params.get("eval_task_id")
            if not eval_task_id:
                return self._gm.bad_request("Eval task ID is required")

            try:
                eval_task = self._scope_eval_task_queryset(EvalTask.objects).get(
                    id=eval_task_id,
                )
            except EvalTask.DoesNotExist:
                return self._gm.bad_request("Eval task not found")

            if eval_task.status != EvalTaskStatus.RUNNING:
                return self._gm.bad_request(
                    f"Cannot pause eval task with status '{eval_task.status}'. "
                    "Only running tasks can be paused."
                )

            eval_task.status = EvalTaskStatus.PAUSED
            eval_task.failure_reason = None
            eval_task.save(update_fields=["status", "failure_reason", "updated_at"])

            # Nudge the running workflow to stop launching new evals immediately.
            # Best-effort: the paused status above is the durable signal the
            # workflow also honours at its next batch boundary.
            signal_pause_eval_task_workflow(eval_task.id)

            return self._gm.success_response(
                {"message": "Eval task paused successfully"}
            )

        except Exception as exc:
            logger.exception(
                "eval_task.pause_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation task could not be paused")

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        query_serializer=EvalTaskResumeQuerySerializer,
        responses={
            200: EvalTaskMessageResponseSerializer,
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["post"])
    def unpause_eval_task(self, request, *args, **kwargs):
        try:
            eval_task_id = self.request.query_params.get("eval_task_id")
            if not eval_task_id:
                return self._gm.bad_request("Eval task ID is required")

            try:
                eval_task = self._scope_eval_task_queryset(EvalTask.objects).get(
                    id=eval_task_id,
                )
            except EvalTask.DoesNotExist:
                return self._gm.bad_request("Eval task not found")

            # PAUSED and FAILED; ``RESUMABLE_TASK_STATUSES`` says why failed is
            # in it. The AI tool and the task UIs accept the same set.
            if eval_task.status not in RESUMABLE_TASK_STATUSES:
                return self._gm.bad_request(
                    f"Cannot unpause eval task with status '{eval_task.status}'. "
                    "Only paused or failed tasks can be resumed."
                )

            from_now = (
                request.validated_query_data["from_now"]
                and eval_task.run_type == RunType.CONTINUOUS
            )
            if from_now and eval_task.sampling_policy:
                # Without a cursor a policy is read from its own start, which
                # goes back further than a plain resume does.
                return self._gm.bad_request(
                    "This task's sampling rule says from when it reads, so it "
                    "can't go on from now. Resume it without from_now."
                )

            recovered_from = eval_task.status
            undrained = EvalLogger.objects.filter(
                eval_task_id=str(eval_task.id),
                status__in=[EvalEntryStatus.PENDING, EvalEntryStatus.RUNNING],
            ).count()
            eval_task.status = EvalTaskStatus.PENDING
            eval_task.failure_reason = None
            fields = ["status", "failure_reason"]
            if getattr(request, "mcp_response", False):
                # An agent reads updated_at to see that its call took effect.
                fields.append("updated_at")
            if from_now:
                # As an explicit rerun does, coverage begins anew here: with no
                # cursor the next pass is a complete proof from this floor, so
                # it leaves out what came before and drops what was pending.
                eval_task.start_time = timezone.now()
                eval_task.continuous_cursor = None
                fields += ["start_time", "continuous_cursor"]
            eval_task.save(update_fields=fields)

            # Pause exits the workflow; resuming starts a fresh run that picks up
            # the remaining pending/running entries.
            start_eval_task_workflow_sync(eval_task, replace_existing=True)
            # Counts and the previous status only — never an entry payload or
            # any tenant-identifying value.
            logger.info(
                "eval_task_recovered",
                recovered_from=str(recovered_from),
                undrained_entries=undrained,
            )

            return self._gm.success_response(
                {"message": "Eval task unpaused successfully"}
            )

        except Exception as exc:
            logger.exception(
                "eval_task.unpause_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation task could not be resumed")

    @action(detail=False, methods=["get"], pagination_class=None)
    @validated_request(
        query_serializer=_BoundedEvalTaskListWithProjectNameQuerySerializer,
        responses={
            200: _EvalTaskListResponseSerializer,
            400: ApiErrorResponseSerializer,
            422: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
    )
    @_bounded_eval_task_read
    def list_eval_tasks_with_project_name(self, request, *args, **kwargs):
        """
        List Eval Tasks filtered
        """
        try:
            query_data = request.validated_query_data
            _validate_eval_task_page_depth(
                query_data.get("page_number", 0),
                query_data.get(
                    "page_size", _EVAL_TASK_LIST_WITH_PROJECT_DEFAULT_PAGE_SIZE
                ),
            )

            queryset = self.get_queryset()
            orm_page = self._eval_task_orm_page(
                queryset, query_data, include_project_name=True
            )
            if orm_page is not None:
                result, total_rows = orm_page
            else:
                # Preserve FilterEngine's arbitrary result-dict semantics when
                # a requested field/type/operator cannot be compiled to ORM.
                compatibility_rows = self._attach_bounded_compatibility_evals(
                    _bounded_eval_task_compatibility_rows(queryset)
                )
                result = _serialize_eval_task_list_page(
                    [task for task in compatibility_rows if task._list_evals],
                    include_project_name=True,
                )

                filters = query_data.get("filters", [])
                if filters:
                    result = FilterEngine(result).apply_filters(filters)

                sort_params = query_data.get("sort_params", [])
                if sort_params:
                    for sort_param in reversed(sort_params):
                        sort_key = sort_param.get("column_id")
                        reverse = sort_param.get("direction", "asc") == "desc"

                        def sort_key_func(x):
                            value = x.get(sort_key)  # noqa: B023
                            return (value is None, value)

                        result.sort(key=sort_key_func, reverse=reverse)

                total_rows = len(result)
                page_number = query_data.get("page_number", 0)
                page_size = query_data.get(
                    "page_size", _EVAL_TASK_LIST_WITH_PROJECT_DEFAULT_PAGE_SIZE
                )
                start = int(page_number) * int(page_size)
                result = result[start : start + int(page_size)]

            # Update config to include project name
            config = get_default_eval_task_config(is_project_name_visible=True)

            response = {
                "metadata": {
                    "total_rows": total_rows,
                },
                "table": result,
                "config": config,
            }

            _ensure_eval_task_response_bounded(response)

            return self._gm.success_response(response)

        except (ReadDeadlineExceeded, DatabaseError):
            raise
        except EvalTaskCompatibilityScopeTooBroad:
            return self._gm.custom_error_response(
                drf_status.HTTP_422_UNPROCESSABLE_ENTITY,
                (
                    "This filter or sort is too broad to evaluate exactly. "
                    "Select a project or enter a more specific name and retry."
                ),
                code="eval_task_filter_scope_too_large",
            )
        except EvalTaskPageDepthExceeded:
            return self._eval_task_page_depth_response()
        except EvalTaskResponseTooLarge:
            return self._eval_task_response_too_large()
        except Exception as exc:
            logger.exception(
                "eval_task.list_with_project_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation tasks could not be loaded")

    @primary_required
    @validated_request(
        request_serializer=EvalTaskUpdateRequestSerializer,
        responses={
            200: EvalTaskUpdateResponseSerializer,
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["patch"])
    def update_eval_task(self, request, *args, **kwargs):
        """
        Update an evaluation task with either fresh run or edit & re-run logic.

        Fresh Run: Deletes all previous results and starts completely fresh
        Edit & Re-run: Preserves existing results and only runs missing evaluations
        """
        try:
            eval_task_id = self.request.data.get("eval_task_id")
            if not eval_task_id:
                return self._gm.bad_request("Eval task ID is required")
            if (
                getattr(request, "mcp_response", False)
                and "status" in self.request.data
            ):
                # Every edit starts the task again, so an agent that sends a status
                # to stop it would start a billed run instead. Others keep the edit.
                return self._gm.bad_request(
                    "status cannot be changed here: an edit always reruns the "
                    "task. Pause or resume it instead. Nothing was changed."
                )

            # Validate input data
            serializer = EditEvalTaskSerializer(data=self.request.data)
            if not serializer.is_valid():
                logger.error(
                    f"Invalid data for eval task update {eval_task_id}: {serializer.errors}"
                )
                return self._gm.bad_request(serializer.errors)

            validated_data = serializer.validated_data
            edit_type = validated_data["edit_type"]

            # Get eval task with row-level locking to prevent concurrent modifications
            needs_graph_lock = (
                "run_condition" in validated_data or "evals" in validated_data
            )
            unlocked_task = (
                self._scope_eval_task_queryset(EvalTask.no_workspace_objects)
                .filter(id=eval_task_id)
                .first()
                if needs_graph_lock
                else None
            )
            graph_lock = (
                lock_task_graph(instance=unlocked_task)
                if unlocked_task is not None
                else nullcontext()
            )
            with graph_lock, transaction.atomic():
                try:
                    # Lock only the EvalTask row. Workspace scoping joins through
                    # nullable Project.workspace for legacy rows, and PostgreSQL
                    # rejects FOR UPDATE on the nullable side of that outer join.
                    eval_task = (
                        self._scope_eval_task_queryset(
                            EvalTask.no_workspace_objects.select_for_update(
                                of=("self",)
                            )
                        )
                        .prefetch_related("evals")
                        .get(id=eval_task_id)
                    )
                except EvalTask.DoesNotExist:
                    return self._gm.bad_request("Eval task not found")

                # Validate task state
                if eval_task.status == EvalTaskStatus.RUNNING:
                    return self._gm.bad_request(
                        "Cannot update a running evaluation task. Please pause it first."
                    )

                if eval_task.status == EvalTaskStatus.DELETED:
                    return self._gm.bad_request(
                        "Cannot update a deleted evaluation task."
                    )

                # Compare only the project's editable links. Preserve live
                # links outside that set only within the task's organization.
                original_evals = set(
                    CustomEvalConfig.objects.using("default")
                    .filter(
                        eval_tasks=eval_task,
                        deleted=False,
                        project__deleted=False,
                        project__organization_id=eval_task.project.organization_id,
                    )
                    .values_list("id", flat=True)
                )
                visible_original_evals = set(
                    self._scope_custom_eval_config_queryset(
                        CustomEvalConfig.objects.using("default"),
                        project_id=eval_task.project_id,
                    )
                    .filter(eval_tasks=eval_task)
                    .values_list("id", flat=True)
                )
                preserved_hidden_evals = original_evals - visible_original_evals
                original_run_type = eval_task.run_type
                update_fields = self._extract_update_fields(validated_data)
                if edit_type == "fresh_run":
                    # A fresh run deletes results even when the client sent no policy.
                    # Refuse semantics this binary cannot interpret before *any* write.
                    try:
                        validate_fresh_run(eval_task)
                    except InvalidSamplingPolicy as exc:
                        return self._gm.bad_request(str(exc))

                # Validate the requested evals belong to the task's project.
                requested_evals = validated_data.get("evals")
                if requested_evals is not None:
                    invalid_eval_ids = self._invalid_eval_ids_for_project(
                        requested_evals, eval_task.project_id
                    )
                    if invalid_eval_ids:
                        return self._gm.bad_request(
                            "Eval configs not found for task project: "
                            + ", ".join(invalid_eval_ids)
                        )

                if "filters" in validated_data:
                    try:
                        unmatchable_filter_eval_ids = self._unmatchable_filter_eval_ids(
                            validated_data.get("filters"),
                            eval_task.project_id,
                            known_filters=eval_task.filters,
                        )
                    except ValueError:
                        return self._gm.bad_request(
                            "Task filters must be lists of objects."
                        )
                    if unmatchable_filter_eval_ids:
                        return self._gm.bad_request(
                            "Filter references evals not in this project: "
                            + ", ".join(unmatchable_filter_eval_ids)
                        )

                new_evals = (
                    set(requested_evals)
                    if requested_evals is not None
                    else visible_original_evals
                )
                raw_config_updates = validated_data.get("eval_config_updates") or []
                pending_config_saves = []
                any_eval_config_changed = False
                seen_update_ids = set()
                seen_new_names: set[str] = set()
                for item in raw_config_updates:
                    item_id = item["id"]
                    if item_id in seen_update_ids:
                        return self._gm.bad_request(
                            f"Duplicate evaluator update for id {item_id}."
                        )
                    seen_update_ids.add(item_id)
                    if item_id not in new_evals:
                        return self._gm.bad_request(
                            f"Evaluator update id {item_id} is not in this "
                            "task's evals."
                        )

                for item in sorted(raw_config_updates, key=lambda x: str(x["id"])):
                    item_id = item["id"]
                    try:
                        cfg = (
                            CustomEvalConfig.objects.using("default")
                            .select_for_update(of=("self",))
                            .get(
                                id=item_id,
                                project_id=eval_task.project_id,
                                deleted=False,
                            )
                        )
                    except CustomEvalConfig.DoesNotExist:
                        return self._gm.bad_request(
                            f"Custom eval config with id {item_id} does not exist."
                        )

                    cfg_serializer, cfg_error = validated_config_update(
                        request, cfg, item
                    )
                    if cfg_error is not None or cfg_serializer is None:
                        return self._gm.bad_request(cfg_error)

                    before_hash = resolved_config_hash(cfg)
                    candidate = copy.copy(cfg)
                    candidate._state = copy.copy(cfg._state)
                    candidate._state.fields_cache = dict(cfg._state.fields_cache)
                    for (
                        field_name,
                        field_value,
                    ) in cfg_serializer.validated_data.items():
                        setattr(candidate, field_name, field_value)

                    fk_id_attrs = {
                        "eval_template": "eval_template_id",
                        "pinned_version": "pinned_version_id",
                    }
                    row_changed = any(
                        getattr(candidate, fk_id_attrs.get(field_name, field_name))
                        != getattr(cfg, fk_id_attrs.get(field_name, field_name))
                        for field_name in cfg_serializer.validated_data
                    )
                    if not row_changed:
                        continue

                    if live_linked_task_ids(
                        cfg.id, exclude_task_id=eval_task.id
                    ).exists():
                        return self._gm.bad_request(
                            "This evaluator is also used by another task. "
                            "To change it for this task only, add it as a new "
                            "evaluator with a different name."
                        )

                    if "name" in cfg_serializer.validated_data:
                        new_name = cfg_serializer.validated_data["name"]
                        if new_name != cfg.name:
                            if (
                                new_name in seen_new_names
                                or CustomEvalConfig.objects.using("default")
                                .filter(
                                    project_id=eval_task.project_id,
                                    name=new_name,
                                    deleted=False,
                                )
                                .exclude(id=cfg.id)
                                .exists()
                            ):
                                return self._gm.bad_request(
                                    f"An evaluator named '{new_name}' already exists "
                                    "in this project."
                                )
                            seen_new_names.add(new_name)

                    if resolved_config_hash(candidate) != before_hash:
                        any_eval_config_changed = True
                    pending_config_saves.append(cfg_serializer)

                evals_changed = (
                    requested_evals is not None and new_evals != visible_original_evals
                ) or any_eval_config_changed
                # Resolve against the locked task once. The guard and save must use
                # these very same values: a second wire parse can turn an implicit
                # integer rate of 100 into 100.0, changing the population hash.
                update_fields["status"] = EvalTaskStatus.PENDING
                update_fields["last_run"] = timezone.now()
                task_serializer = self.get_serializer(
                    eval_task, data=update_fields, partial=True
                )
                task_serializer.context["preserved_eval_ids"] = preserved_hidden_evals
                resolving_population = (
                    eval_task.sampling_policy is not None
                    or update_fields.get("sampling_policy") is not None
                )
                if resolving_population:
                    task_serializer.is_valid(raise_exception=True)
                    update_fields = task_serializer.validated_data
                if resolving_population and "filters" not in update_fields:
                    # Omitted filters keep the stored envelope. Like the
                    # preview, never rerun someone else's user-relative
                    # population under this requester's edit.
                    stored = eval_task.filters or {}
                    if bind_request_my_annotations_principal(request, stored) != stored:
                        return self._gm.bad_request(
                            "Re-select the annotation filter for the current user."
                        )
                comparison_filters = update_fields.get("filters")
                if not resolving_population and "filters" in update_fields:
                    # Compare as the model serializer will store it, without
                    # feeding a server-bound user_id back to its wire validator.
                    comparison_filters = bind_request_my_annotations_principal(
                        request, comparison_filters
                    )
                rows_changed = any(
                    field in update_fields
                    and (
                        comparison_filters
                        if field == "filters"
                        else update_fields[field]
                    )
                    != getattr(eval_task, field)
                    for field in (
                        "filters",
                        "sampling_rate",
                        "spans_limit",
                        "sampling_policy",
                    )
                )
                new_run_type = update_fields.get("run_type")

                # A new sampling population must not mix completed results from
                # the old cohort with newly selected rows under different p.
                sampling_changed = population_changed(eval_task, update_fields)
                if sampling_changed and edit_type != "fresh_run":
                    return self._gm.bad_request(
                        "Sampling population changes require Delete & rerun; duplicate the task to preserve the prior results."
                    )
                # Preserve historical action rules for unchanged/legacy populations.
                action_error = (
                    None
                    if sampling_changed
                    else validate_edit_action(
                        edit_type,
                        original_run_type=original_run_type,
                        new_run_type=new_run_type,
                        evals_changed=evals_changed,
                        rows_changed=rows_changed,
                    )
                )
                if action_error:
                    return self._gm.bad_request(action_error)

                # Switching continuous -> historical needs a row limit (continuous
                # never had one).
                if (
                    new_run_type == RunType.HISTORICAL
                    and original_run_type == RunType.CONTINUOUS
                    and not update_fields.get("spans_limit")
                    and not eval_task.spans_limit
                    and not update_fields.get(
                        "sampling_policy", eval_task.sampling_policy
                    )
                ):
                    return self._gm.bad_request(
                        "Switching to a historical task requires a row limit."
                    )

                if not resolving_population:
                    # Keep the legacy action/row-limit errors ahead of model
                    # validation on percentage-only tasks, as before.
                    task_serializer.is_valid(raise_exception=True)
                before_rate = eval_task.sampling_rate
                before_policy = eval_task.sampling_policy
                eval_task = task_serializer.save()
                for cfg_serializer in pending_config_saves:
                    cfg_serializer.save()
                self._record_sampling_audit(eval_task, before_rate, before_policy)
                if requested_evals is not None:
                    if preserved_hidden_evals and eval_task.sampling_policy:
                        # A sampling task may link only its own project's
                        # evaluators; keeping a legacy cross-project link
                        # would fail the serializer check on the next edit.
                        preserved_hidden_evals = set(
                            CustomEvalConfig.objects.using("default")
                            .filter(
                                id__in=preserved_hidden_evals,
                                project_id=eval_task.project_id,
                            )
                            .values_list("id", flat=True)
                        )
                    if preserved_hidden_evals:
                        eval_task.evals.add(*preserved_hidden_evals)
                    kept_eval_ids = new_evals | preserved_hidden_evals
                    EvalTask.evals.through.objects.using("default").filter(
                        evaltask_id=eval_task.id
                    ).exclude(customevalconfig_id__in=kept_eval_ids).delete()

                effective_run_type = update_fields.get("run_type", original_run_type)
                if effective_run_type == RunType.CONTINUOUS and (
                    rows_changed
                    or evals_changed
                    or original_run_type != effective_run_type
                    or edit_type == "fresh_run"
                ):
                    # A selection/eval-set edit invalidates an arrival delta:
                    # rows older than the overlap may newly match (or stop
                    # matching). Reset inside this locked transaction so the
                    # next reconcile performs a complete start-time proof.
                    reset = {"continuous_cursor": None}
                    if original_run_type == RunType.CONTINUOUS:
                        # This explicit rerun re-activates coverage now, so
                        # its proof starts here. Keeping the original floor
                        # would re-evaluate, and bill, every row since the
                        # task first activated. A conversion has already
                        # persisted its own new floor. This edit accepts the
                        # coverage, so it also stamps last_run, which the
                        # serializer keeps at the floor for edits that don't.
                        reset["start_time"] = reset["last_run"] = update_fields[
                            "last_run"
                        ]
                    EvalTask.objects.filter(id=eval_task.id).update(**reset)
                    for field, value in reset.items():
                        setattr(eval_task, field, value)

                # Delete & rerun wipes live entries first; the workflow then
                # reconciles (materialize/diff) and drains for both cases, so the
                # request returns without doing that work synchronously.
                if edit_type == "fresh_run":
                    soft_delete_live(eval_task)
                # Temporal must not see the rerun until the PENDING state and
                # all config/result changes are committed.  A fast worker can
                # otherwise attempt its guarded PENDING -> RUNNING transition
                # against the old row and leave an active workflow stranded
                # behind a PENDING task.  Keep callback failures non-robust so
                # the existing API error contract still surfaces dispatch
                # failures; the committed PENDING row is safe to retry.
                transaction.on_commit(
                    lambda: start_eval_task_workflow_sync(
                        eval_task, replace_existing=True
                    )
                )

                return self._gm.success_response(
                    {
                        "message": (
                            f"Evaluation task '{eval_task.name}' has been "
                            "updated successfully."
                        ),
                        "edit_type": edit_type,
                        "task_id": str(eval_task_id),
                    }
                )

        except ValidationError as exc:
            return self._gm.bad_request(exc.detail)
        except FilterPrincipalContextError as exc:
            return self._gm.bad_request(str(exc))
        except Exception as exc:
            logger.exception(
                "eval_task.update_failed",
                eval_task_id=eval_task_id,
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation task could not be updated")

    def _extract_update_fields(self, validated_data):
        """Extract valid update fields from validated data.

        ``row_type`` is intentionally absent from the allow-list — it's
        immutable after task creation (the serializer rejects it earlier,
        this is a belt-and-braces guard so any future code path that
        bypasses the serializer still can't write it through).
        """
        update_fields = {}
        allowed_fields = [
            "name",
            "filters",
            "sampling_rate",
            "sampling_policy",
            "weekly_spend_limit_usd",
            "run_condition",
            "webhook_url",
            "webhook_condition",
            "spans_limit",
            "evals",
            "run_type",
        ]
        # Null removes these; for the others it means "not sent".
        clearable = (
            "sampling_policy",
            "weekly_spend_limit_usd",
            "run_condition",
            "webhook_condition",
        )

        for field in allowed_fields:
            value = validated_data.get(field)
            if value is not None or (field in clearable and field in validated_data):
                update_fields[field] = value

        return update_fields

    @validated_request(
        query_serializer=EvalTaskDetailsQuerySerializer,
        responses={
            200: EvalTaskDetailsResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            422: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    @_bounded_eval_task_read
    def get_eval_details(self, request, *args, **kwargs):
        try:
            eval_id = str(request.validated_query_data["eval_id"])

            queryset = (
                self._scope_eval_task_queryset(EvalTask.objects)
                .select_related("project")
                .get(id=eval_id)
            )

            # Primary: the task page builds its edit form from this list right
            # after a task is created or saved, and a Save from a stale form
            # would write the old eval set back.
            eval_configs = list(
                self._scope_custom_eval_config_queryset(
                    CustomEvalConfig.objects.using("default").select_related(
                        "eval_template", "project"
                    )
                )
                .filter(eval_tasks=queryset)
                .order_by("-created_at", "id")[
                    : _EVAL_TASK_LIST_COMPATIBILITY_RELATION_LIMIT + 1
                ]
            )
            if len(eval_configs) > _EVAL_TASK_LIST_COMPATIBILITY_RELATION_LIMIT:
                return self._eval_task_response_too_large()

            # Build rich eval objects so the frontend can render eval cards
            # with name, mapping, model, template info — not just bare UUIDs.
            evals_rich = []
            for eval_config in eval_configs:
                template = eval_config.eval_template
                # The version a run uses, not merely the one stored: a pin to
                # a deleted version runs the default.
                version = eval_config.live_pinned_version()
                evals_rich.append(
                    {
                        "id": str(eval_config.id),
                        "name": eval_config.name,
                        "template_id": str(template.id) if template else None,
                        "templateId": str(template.id) if template else None,
                        "mapping": eval_config.mapping or {},
                        "model": eval_config.model,
                        "config": eval_config.config or {},
                        "error_localizer": eval_config.error_localizer,
                        "evalType": template.eval_type if template else None,
                        "templateType": (
                            template.template_type if template else "single"
                        ),
                        "outputType": (
                            template.output_type_normalized if template else None
                        ),
                        "pinned_version": str(version.id) if version else None,
                        "pinned_version_number": (
                            version.version_number if version else None
                        ),
                    }
                )

            result = {
                "id": str(queryset.id),
                "name": queryset.name,
                "project_id": queryset.project.id,
                "project_name": queryset.project.name,
                "status": queryset.status,
                "failure_reason": queryset.visible_failure_reason,
                "filters_applied": queryset.filters,
                "created_at": queryset.created_at,
                "evals_applied": evals_rich,
                "spans_limit": queryset.spans_limit,
                "sampling_rate": queryset.sampling_rate,
                "sampling_policy": queryset.sampling_policy,
                "last_run": queryset.last_run,
                "run_type": queryset.run_type,
                "row_type": queryset.row_type,
                **_spend_limit_state(queryset),
                "run_condition": queryset.run_condition,
                # The URL can hold a token, so it is never sent back.
                "webhook_configured": bool(queryset.webhook_url),
                "webhook_condition": queryset.webhook_condition,
                "webhook_signing_secret": _webhook_signing_secret(request, queryset),
            }

            _ensure_eval_task_response_bounded(result)
            return self._gm.success_response(result)

        except (ReadDeadlineExceeded, DatabaseError):
            raise
        except EvalTask.DoesNotExist:
            return self._gm.not_found("Eval task not found")
        except EvalTaskResponseTooLarge:
            return self._eval_task_response_too_large()
        except Exception as exc:
            logger.exception(
                "eval_task.details_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation task details could not be loaded")
