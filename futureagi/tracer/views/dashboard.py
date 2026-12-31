import json
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from difflib import get_close_matches
from functools import wraps
from hashlib import blake2b
from math import isfinite
from numbers import Real
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic, sleep
from typing import Any
from uuid import UUID

import structlog
from django.conf import settings
from django.db import (
    DatabaseError,
    close_old_connections,
    connection,
    transaction,
)
from django.db.models import F
from django.http import Http404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from tfc.routers import uses_db
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.api_serializers import (
    ApiErrorResponseSerializer,
)
from tfc.utils.base_viewset import BaseModelViewSetMixin, has_no_workspace_access
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tracer.constants.dashboard import eval_snapshot_semantics
from tracer.db_routing import DATABASE_FOR_DASHBOARD_LIST
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.dashboard import Dashboard, DashboardWidget
from tracer.models.project import Project
from tracer.serializers.dashboard import (
    DASHBOARD_EXPORT_SCHEMA_VERSION,
    DASHBOARD_GRANULARITIES,
    DASHBOARD_METRIC_SOURCES,
    DashboardCreateUpdateSerializer,
    DashboardDetailResponseSerializer,
    DashboardDetailSerializer,
    DashboardExportPayloadSerializer,
    DashboardExportResponseSerializer,
    DashboardFilterValuesQuerySerializer,
    DashboardFilterValuesResponseSerializer,
    DashboardMetricsCatalogQuerySerializer,
    DashboardMetricsCatalogResponseSerializer,
    DashboardPreviewQuerySerializer,
    DashboardQueryApiResponseSerializer,
    DashboardReadFilterQuerySerializer,
    DashboardRefreshQuerySerializer,
    DashboardResolveWorkspaceResponseSerializer,
    DashboardSampleOptInSerializer,
    DashboardSerializer,
    DashboardWidgetSerializer,
    stored_dashboard_query_for_read,
)
from tracer.serializers.filters import FILTER_ITEM_ALLOWED_KEYS
from tracer.services.annotation_label_source import (
    AnnotationLabelScoresProjectPG,
    AnnotationScoreReadUnavailable,
)
from tracer.services.clickhouse.attribute_cursor_state import (
    AttributeCursorStateError,
    load_attribute_cursor_seen_state,
    persist_attribute_cursor_seen_state,
)
from tracer.services.clickhouse.attribute_reads import (
    ATTRIBUTE_PROPERTY_PICKER_WALL_TIMEOUT_MS,
    ATTRIBUTE_READ_MAX_PROJECTS,
    ATTRIBUTE_READ_METADATA_TIMEOUT_MS,
    AttributeReadSelector,
    InvalidAttributeKey,
    ReservedAttributeKey,
)
from tracer.services.clickhouse.client import (
    get_clickhouse_client,
    is_clickhouse_enabled,
)
from tracer.services.clickhouse.dashboard_action_deadline import (
    DashboardActionUnavailable,
    bounded_dashboard_action_request,
    start_dashboard_action_deadline,
)
from tracer.services.clickhouse.dashboard_read_density import (
    density_scope_key,
    estimated_rows_for,
    exceeds_remaining_deadline,
    observe_completed_read,
    probe_candidate_estimates,
)
from tracer.services.clickhouse.filter_value_counts import (
    count_system_filter_values,
    with_value_counts,
)
from tracer.services.clickhouse.filter_value_reads import (
    SYSTEM_FILTER_VALUE_METRICS,
    gate_end_user_filter_values,
    gate_session_filter_options,
    read_end_user_filter_value_cursor_page,
    read_session_filter_value_cursor_page,
    read_span_system_filter_value_cursor_page,
    read_span_system_filter_values,
)
from tracer.services.clickhouse.list_cursor import (
    ListCursorError,
    cursor_scope_for_request,
    decode_list_cursor,
    encode_list_cursor,
)
from tracer.services.clickhouse.query_builders.base import long_window_interval
from tracer.services.clickhouse.query_builders.dashboard import (
    DISTRIBUTION_QUERY_MODE,
    EVAL_DATASET_DIMENSION,
    EVAL_SOURCE_DIMENSIONS,
    GRANULARITY_TO_CH,
    METRIC_UNITS,
    PRESENCE_SYSTEM_METRIC_FILTERS,
    SYSTEM_METRICS,
    DashboardQueryBuilder,
    InvalidMetricCombinationError,
    _generate_time_buckets,
    calendar_preset_day,
)
from tracer.services.clickhouse.query_builders.dataset_dashboard import (
    DATASET_BREAKDOWN_COLUMNS,
    DATASET_FILTER_COLUMNS,
    DATASET_METRIC_UNITS,
    DATASET_SYSTEM_METRICS,
    DatasetQueryBuilder,
    dataset_metric_filter_applies,
)
from tracer.services.clickhouse.query_builders.hourly_aggregate_states import (
    ERROR_RATE_MERGE_EXPRESSION,
    hourly_aggregate_state_source,
    trace_count_state_source,
)
from tracer.services.clickhouse.query_builders.simulation_dashboard import (
    _STRING_DIMENSION_METRICS,
    SIMULATION_BREAKDOWN_COLUMNS,
    SIMULATION_FILTER_COLUMNS,
    SIMULATION_METRIC_UNITS,
    SIMULATION_SYSTEM_METRICS,
    SimulationQueryBuilder,
)
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.read_budget import (
    ReadDeadline,
    ReadDeadlineExceeded,
    is_clickhouse_api_read_unavailable_error,
    is_clickhouse_query_error,
    is_read_budget_error,
)
from tracer.services.clickhouse.v2.property_catalog.cursor import (
    PropertyCatalogCursorError,
    decode_native_list_cursor,
)
from tracer.services.clickhouse.v2.property_catalog.reader import (
    PropertyCatalogReader,
    PropertyCatalogUnavailable,
)
from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
    CurrentDefinitionSource,
    eval_template_scope_q,
    system_property_value_adapter,
)
from tracer.services.clickhouse.v2.property_catalog.value_cursor import (
    PropertyCatalogValueCursorError,
)
from tracer.services.clickhouse.v2.property_catalog.value_reader import (
    PROPERTY_CATALOG_VALUE_ADAPTER,
    PropertyCatalogValueNotReady,
    PropertyCatalogValueReader,
    PropertyCatalogValueUnavailable,
)
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.clickhouse.value_recording_gate import value_holds_a_url
from tracer.services.configured_value_options import configured_value_options
from tracer.services.dashboard_metrics_catalog import (
    METRICS_CATALOG_TIMEOUT_MS,
    MetricsCatalogUnavailable,
    build_metrics_catalog_page,
    get_cached_metrics_catalog,
    resolve_property_catalog_agent_scope,
    resolve_property_catalog_project_scope,
)
from tracer.services.dashboard_result import with_series_shown
from tracer.services.dataset_choice_values import (
    InvalidChoiceCell,
    evaluation_choice_labels,
)
from tracer.services.dataset_filter_values import (
    DATASET_METADATA_METRICS,
    UNAVAILABLE_READ_ERRORS,
    DatasetValuesTooBroad,
    read_choice_column_values,
    read_column_values,
    read_dataset_metadata_values,
)
from tracer.services.exact_aggregation_cache import (
    GROUPED_FILTER_DASHBOARD_NAMESPACE,
    ORDERED_DASHBOARD_NAMESPACE,
    SOURCE_SCOPED_DASHBOARD_NAMESPACE,
    exact_refresh_workers_ready,
    read_or_schedule_exact_snapshot,
)
from tracer.services.postgres_read_policy import application_postgres_reads
from tracer.services.simulation_recordings import (
    request_organization as recording_organization,
)
from tracer.utils.agent_wait import place_to_wait
from tracer.utils.eval_helpers import resolve_eval_template_id
from tracer.utils.filter_operators import normalize_col_type
from tracer.utils.helper import get_annotation_labels_by_project
from tracer.utils.property_registry import (
    names_a_stored_definition,
    parse_property_registry_id,
)
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE, reserved_value_key
from tracer.utils.workspace_scope import (
    deleted_project_ids_for_stored_workspace,
    get_request_organization,
    project_queryset_for_request,
    project_queryset_for_stored_workspace,
    project_workspace_scope_q,
)
from tracer.views.span_attributes import (
    is_attribute_api_read_unavailable_error,
    retained_attribute_window_start,
)

logger = structlog.get_logger(__name__)


class _PropertyCatalogValueRequestError(ValueError):
    """A catalog value request failed authorization/input binding."""


class _FilterValueRecordingGateUnavailable(Exception):
    """URL-bearing filter values could not be verified against trace recordings."""


def _read_property_catalog_value_page(request, query_params, *, deadline):
    """Dispatch span observations after current project authorization."""
    property_id = query_params.get("property_id")
    kind = query_params.get("_property_kind")
    if (
        not property_id
        or kind not in {"custom_attribute", "system_attribute"}
        or query_params.get("page_size") is None
    ):
        raise PropertyCatalogValueNotReady("native_value_adapter")
    if kind == "system_attribute":
        decoded = parse_property_registry_id(property_id)
        if (
            system_property_value_adapter(
                decoded["definition_source"], decoded["metric_name"]
            )
            != PROPERTY_CATALOG_VALUE_ADAPTER
        ):
            raise PropertyCatalogValueNotReady("native_value_adapter")
    raw_projects = list(query_params.get("project_ids") or [])
    try:
        projects = resolve_property_catalog_project_scope(
            request.workspace,
            raw_projects,
            include_workspace_projects=not raw_projects,
            deadline=deadline,
        )
    except ValueError as exc:
        raise _PropertyCatalogValueRequestError(str(exc)) from exc
    except (DatabaseError, MetricsCatalogUnavailable) as exc:
        raise PropertyCatalogValueUnavailable("scope_unavailable") from exc
    scope = cursor_scope_for_request(request, project_ids=projects)
    scope.update(
        agent_definition_id="", dataset_id="", workspace_scope=not raw_projects
    )
    return PropertyCatalogValueReader(
        catalog_database=settings.PROPERTY_CATALOG_DATABASE,
        deadline=deadline,
        # A value holding a URL is served only where one of its source traces
        # keeps its recordings, decided in the request's organization.
        organization=recording_organization(request),
    ).read_page(
        scope=scope,
        query={
            "property_id": property_id,
            "source": query_params.get("source", "traces"),
            "attribute_type": query_params.get("attribute_type", ""),
            "search": query_params.get("search", ""),
        },
        page_size=query_params["page_size"],
        cursor_token=query_params.get("cursor"),
    )


def _catalog_value_counts(query_params, values, deadline) -> dict:
    """Each listed value's sessions this week, for a System field whose
    values the property catalog lists (Model); {} for any other property, a
    workspace-wide read, or when the count can't be read."""
    if query_params.get("_property_kind") != "system_attribute":
        return {}
    project_ids = [str(pid) for pid in query_params.get("project_ids") or []]
    if not project_ids or not values:
        return {}
    try:
        decoded = parse_property_registry_id(query_params.get("property_id"))
        return count_system_filter_values(
            V2AnalyticsQueryService(),
            project_ids=project_ids,
            metric_name=str(decoded.get("metric_name") or ""),
            values=[option.get("value") for option in values],
            deadline=deadline,
        )
    except Exception:  # noqa: BLE001 - counts are extra; the values stand
        return {}


class DashboardExactReadError(RuntimeError):
    """A dashboard refresh did not produce every requested exact metric."""

    def __init__(self, message: str, *, error_code: str = "query_failed") -> None:
        super().__init__(message)
        self.error_code = error_code


def _invalid_metric_combination_cause(
    exc: BaseException,
) -> InvalidMetricCombinationError | None:
    """Return the invalid metric/filter combination behind *exc*, if any.

    The exact-read lane wraps a per-metric combination failure in a
    ``DashboardExactReadError``, so the explicit ``raise ... from`` chain is
    walked rather than the outermost type alone.  Only ``__cause__`` is
    followed: an unrelated failure raised while one of these was being handled
    is not this failure.
    """

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, InvalidMetricCombinationError):
            return current
        seen.add(id(current))
        current = current.__cause__
    return None


def _dashboard_api_read_unavailable(exc: Exception) -> bool:
    return (
        getattr(exc, "error_code", None) == "read_budget_exceeded"
        or is_read_budget_error(exc)
        or is_clickhouse_query_error(exc)
    )


class DashboardQueryScopeError(ValueError):
    """A requested dashboard scope is outside the current workspace."""


class ReservedDashboardQueryError(ValueError):
    """A dashboard query names a skill file-read evidence key."""


# The system names each source's query builder reads, by their place in a query.
# The builders treat any other name as an attribute, or leave it out.
_SYSTEM_NAMES: dict[str, dict[str, frozenset[str]]] = {
    "traces": {
        "metric": frozenset(SYSTEM_METRICS),
        "breakdown": frozenset(
            {*SYSTEM_METRICS, "skill", "skill_version", "skill_agent", "skill_file"}
        ),
        "filter": frozenset({*SYSTEM_METRICS, *PRESENCE_SYSTEM_METRIC_FILTERS, "tags"}),
    },
    "datasets": {
        "metric": frozenset(DATASET_SYSTEM_METRICS),
        "breakdown": frozenset(DATASET_BREAKDOWN_COLUMNS),
        "filter": frozenset(DATASET_FILTER_COLUMNS),
    },
    "simulation": {
        "metric": frozenset(SIMULATION_SYSTEM_METRICS),
        "breakdown": frozenset(SIMULATION_BREAKDOWN_COLUMNS),
        "filter": frozenset(SIMULATION_FILTER_COLUMNS),
    },
    # What an eval metric can be split and filtered by besides trace names.
    "evals": {
        "metric": frozenset(),
        "breakdown": frozenset({*EVAL_SOURCE_DIMENSIONS, EVAL_DATASET_DIMENSION}),
        "filter": frozenset({*EVAL_SOURCE_DIMENSIONS, EVAL_DATASET_DIMENSION}),
    },
}


def _unknown_system_name(name, *, role: str, sources: set[str]) -> str | None:
    """Why ``name`` cannot be used in this place of a query, or None if it can."""
    name = str(name or "")
    allowed = frozenset().union(*(_SYSTEM_NAMES[item][role] for item in sources))
    if name in allowed or ("traces" in sources and name.lower() in allowed):
        return None
    close = get_close_matches(name.lower(), sorted(allowed))
    return f"Unknown {role} name {name!r}. " + (
        f"Closest valid names: {', '.join(close)}."
        if close
        else f"Valid names: {', '.join(sorted(allowed))}."
    )


def _mcp_metric_error(metric: dict, workspace) -> str | None:
    source = metric.get("source") or "traces"
    source = "traces" if source in ("all", "both") else source
    name, metric_id = metric.get("name"), metric.get("id")
    kind = metric.get("type")
    if kind == "custom_attribute" and not metric.get("attribute_key"):
        return (
            f"Metric {name!r} needs attribute_key: the attribute's exact name, "
            f"for example {name!r}."
        )
    if kind == "eval_metric" and source == "traces" and not metric.get("property_id"):
        # Names are looked up in the caller's organization only.
        eval_id = resolve_eval_template_id(
            metric.get("config_id") or name, organization_id=workspace.organization_id
        )
        try:
            UUID(str(eval_id))
        except ValueError:
            return (
                f"Unknown eval {name!r}. Use the name (an ID) and property_id of an "
                "eval_metric entry from list_dashboard_metrics."
            )
    if kind != "system_metric" or source not in ("traces", "datasets", "simulation"):
        return None
    # The builders read id first; name is then only the label of the series.
    error = _unknown_system_name(metric_id or name, role="metric", sources={source})
    if error is None:
        if (
            metric_id
            and str(metric_id).lower() != str(name).lower()
            and _unknown_system_name(name, role="metric", sources={source}) is None
        ):
            return (
                f"Metric id {metric_id!r} and name {name!r} are two different "
                "metrics. Send one name and leave id out."
            )
        return None
    if metric_id and not _unknown_system_name(name, role="metric", sources={source}):
        return f"Metric id {metric_id!r} is not a metric name. Leave id out."
    for other in ("traces", "datasets", "simulation"):
        if other != source and not _unknown_system_name(
            metric_id or name, role="metric", sources={other}
        ):
            return (
                f"{metric_id or name!r} is a metric of source {other!r}: add "
                f'"source": "{other}" to the metric.'
            )
    return error


def _mcp_dashboard_query_error(query_config: dict, workspace) -> str | None:
    """The first name in a query that its builder would misread or leave out.

    The web app picks names from the catalog and old widgets may hold any name,
    so only MCP callers, who type them, get this check.
    """
    metrics = [item for item in query_config.get("metrics") or () if item]
    sources = {
        {"dataset": "datasets", "simulation": "simulation"}.get(
            query_config.get("workflow") or "", "traces"
        )
    }
    for metric in metrics:
        error = _mcp_metric_error(metric, workspace)
        if error:
            return error
        if metric.get("source") in ("datasets", "simulation"):
            sources.add(metric["source"])
        if metric.get("type") == "eval_metric":
            sources.add("evals")

    def sources_of(item):
        own = "datasets" if item.get("source") == "dataset" else item.get("source")
        return sources | ({own} if own in _SYSTEM_NAMES else set())

    selections = list(query_config.get("filters") or ())
    for metric in metrics:
        selections.extend(metric.get("filters") or ())
    for item in selections:
        config = item.get("filter_config") or {}
        col_type = normalize_col_type(config.get("col_type"))
        if col_type not in ("", "SYSTEM_METRIC"):
            continue
        name = item.get("column_id")
        error = _unknown_system_name(name, role="filter", sources=sources_of(item))
        if error and not col_type:
            return (
                f"Filter {name!r} is missing col_type: SPAN_ATTRIBUTE for a trace "
                "attribute, SYSTEM_METRIC for a built-in name."
            )
        if error:
            return f"{error} For a trace attribute send col_type SPAN_ATTRIBUTE."
        if str(name).lower() == "project":
            # Rows hold the project's ID, so a name would match none of them.
            values = config.get("filter_value")
            for value in values if isinstance(values, (list, tuple)) else [values]:
                if value not in (None, "") and not _is_uuid(value):
                    return (
                        f"Filter 'project' compares project IDs, and {value!r} is "
                        "not one. Take the ID from list_projects, or leave this "
                        "filter out and send project_ids."
                    )
    for item in query_config.get("breakdowns") or ():
        if item.get("type", "system_metric") != "system_metric":
            continue
        error = _unknown_system_name(
            item.get("name"), role="breakdown", sources=sources_of(item)
        )
        if error:
            return f"{error} For a trace attribute send type custom_attribute."
    return None


def _is_uuid(value: Any) -> bool:
    try:
        UUID(str(value))
    except ValueError:
        return False
    return True


_COST_AND_TOKEN_METRICS = frozenset(
    {
        "cost",
        "tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
        "prompt_tokens",
        "completion_tokens",
    }
)


def _mcp_cost_by_attribute_note(query_config: dict) -> str | None:
    """What cost or tokens split or filtered by a trace attribute leave out.

    The attribute is often on the root span only and the cost on the model
    spans below it, so a complete answer can be 0 for every value.
    """
    if query_config.get("workflow") in ("dataset", "simulation"):
        return None

    def filtered_by(item):
        for entry in item.get("filters") or ():
            config = entry.get("filter_config") or {}
            if normalize_col_type(config.get("col_type")) == "SPAN_ATTRIBUTE":
                yield entry.get("column_id")

    keys = [
        item.get("name")
        for item in query_config.get("breakdowns") or ()
        if item.get("type") == "custom_attribute"
    ]
    group = query_config.get("group_by") or {}
    if group.get("type") == "attribute":
        keys.append(group.get("key"))
    keys.extend(filtered_by(query_config))
    for metric in query_config.get("metrics") or ():
        name = str(metric.get("id") or metric.get("name") or "").lower()
        if (
            name not in _COST_AND_TOKEN_METRICS
            or metric.get("type", "system_metric") != "system_metric"
            or metric.get("source") in ("datasets", "simulation")
        ):
            continue
        for key in (*keys, *filtered_by(metric)):
            return (
                "Cost and token numbers here cover only spans that carry the "
                f"attribute {key!r} themselves. It is often on a trace's first span "
                "only, and the cost on other spans, so these numbers can be too low "
                "or 0. For whole traces use run_sql and take the attribute from the "
                f"trace: max(attrs_string['{key}']) OVER (PARTITION BY trace_id)."
            )
    return None


# How long an MCP caller waits for a query that moved to the background.
MCP_PENDING_WAIT_SECONDS = 12.0


def _dashboard_pending(response) -> bool:
    data = getattr(response, "data", None)
    result = data.get("result") if isinstance(data, dict) else None
    return (
        isinstance(result, dict)
        and result.get("query_status") == "pending"
        and not result.get("metrics")
    )


def _mcp_waits_for_values(tool_name: str):
    """Answer an MCP caller with the values of a query that is still running.

    The browser polls a pending chart; a model reads the empty answer as "no
    data". This goes outside ``bounded_dashboard_action_request``, whose
    PostgreSQL transaction and time limit last as long as one read, so nothing
    is held between looks. A look only reads the state of the running query and
    never starts it again. When enough other calls of this process already wait,
    the pending answer is returned at once.
    """

    def decorate(view_method):
        @wraps(view_method)
        def wrapped(view, request, *args, **kwargs):
            response = view_method(view, request, *args, **kwargs)
            if not getattr(request, "mcp_response", False):
                return response
            if _dashboard_pending(response):
                with place_to_wait() as may_wait:
                    wait_until = monotonic() + (
                        MCP_PENDING_WAIT_SECONDS if may_wait else 0
                    )
                    while _dashboard_pending(response) and monotonic() < wait_until:
                        if not connection.in_atomic_block:
                            close_old_connections()
                        sleep(0.5)
                        response = view_method(
                            view, request, *args, **{**kwargs, "_poll_only": True}
                        )
            data = getattr(response, "data", None)
            result = data.get("result") if isinstance(data, dict) else None
            if isinstance(result, dict):
                if _dashboard_pending(response):
                    result["message"] = (
                        "The query is still running and has no values yet. Repeat "
                        f"the same {tool_name} call in a few seconds."
                    )
                elif result.get("query_status") == "degraded":
                    result["message"] = (
                        "The query did not finish, so this is not an empty result. "
                        "Use a shorter time_range or fewer projects and breakdowns."
                    )
                else:
                    note = _mcp_cost_by_attribute_note(
                        getattr(request, "mcp_query_config", {})
                    )
                    if note:
                        result["message"] = note
            return response

        wrapped.__wrapped__ = getattr(view_method, "__wrapped__", view_method)
        return wrapped

    return decorate


def _dashboard_query_attribute_keys(query_config: Any) -> Iterator[Any]:
    """Yield every attribute key a dashboard query groups, filters or measures.

    Reads both the public filter shape (``column_id``) and the flattened
    internal one (``metric_name``), so a persisted, validated or normalized
    config is judged by the same keys.
    """

    if not isinstance(query_config, dict):
        return
    breakdowns = query_config.get("breakdowns")
    for breakdown in breakdowns if isinstance(breakdowns, list) else ():
        if isinstance(breakdown, dict):
            yield breakdown.get("name")
            yield breakdown.get("attribute_key")
    group_by = query_config.get("group_by")
    if isinstance(group_by, dict) and group_by.get("type") == "attribute":
        yield group_by.get("key")
    filters: list[Any] = []
    top_level_filters = query_config.get("filters")
    if isinstance(top_level_filters, list):
        filters.extend(top_level_filters)
    metrics = query_config.get("metrics")
    for metric in metrics if isinstance(metrics, list) else ():
        if not isinstance(metric, dict):
            continue
        yield metric.get("attribute_key")
        if metric.get("type", "system_metric") == "system_metric":
            # An unknown system metric is read as the span attribute it names,
            # after the builder lowercases it.
            for name in (metric.get("id"), metric.get("name")):
                yield name
                if isinstance(name, str):
                    yield name.lower()
        metric_filters = metric.get("filters")
        if isinstance(metric_filters, list):
            filters.extend(metric_filters)
    for filter_item in filters:
        if isinstance(filter_item, dict):
            yield filter_item.get("column_id")
            yield filter_item.get("columnId")
            yield filter_item.get("metric_name")


def _refuse_reserved_dashboard_query(query_config: Any) -> None:
    """Refuse a query on the evidence namespace before any snapshot is read.

    A snapshot computed for such a query before the keys were refused still
    holds evidence values as series labels, so the refusal cannot wait for the
    query builders: it runs ahead of every snapshot read and refresh schedule.
    """

    keys = _dashboard_query_attribute_keys(query_config)
    if any(reserved_value_key(key) for key in keys):
        raise ReservedDashboardQueryError(RESERVED_KEY_MESSAGE)


class DashboardBoundedReadError(RuntimeError):
    """A dashboard fast read cannot safely produce chartable aggregate data."""

    def __init__(self, error_code: str):
        super().__init__(error_code)
        self.error_code = error_code


def _project_queryset_for_dashboard_scope(workspace):
    """Return the canonical project scope used by dashboard cache and worker reads."""

    return project_queryset_for_stored_workspace(workspace)


def _materialize_dashboard_query_scope(
    query_config,
    workspace,
    *,
    trace_metrics,
    dataset_metrics,
    expand_empty_scopes=True,
):
    """Freeze every implicit all-resource scope into the exact cache identity.

    Empty ``project_ids``/``dataset_ids`` mean "all current workspace rows" at
    the API boundary. Keeping that sentinel in a long-lived cache key can serve
    a project after it moves out of the workspace or omit a resource added
    later. Resolve, authorize, stringify, and sort the concrete IDs before any
    cache read or refresh is scheduled. Worker replay sets
    ``expand_empty_scopes=False`` because an empty list in the frozen identity
    is a concrete empty scope, not the public all-resources sentinel.
    """

    scoped = {**query_config}
    if trace_metrics:
        try:
            requested_project_ids = [
                str(UUID(str(value))) for value in scoped.get("project_ids") or []
            ]
        except (AttributeError, TypeError, ValueError) as exc:
            raise DashboardQueryScopeError(
                "One or more project_ids are invalid"
            ) from exc
        project_ids = []
        if requested_project_ids or expand_empty_scopes:
            project_queryset = _project_queryset_for_dashboard_scope(workspace)
            if requested_project_ids:
                project_queryset = project_queryset.filter(id__in=requested_project_ids)
            project_ids = sorted(
                str(value) for value in project_queryset.values_list("id", flat=True)
            )
        missing = set(requested_project_ids) - set(project_ids)
        if missing and missing - deleted_project_ids_for_stored_workspace(
            workspace, missing
        ):
            raise DashboardQueryScopeError(
                "One or more project_ids do not belong to this workspace"
            )
        scoped["project_ids"] = project_ids

    if dataset_metrics:
        from model_hub.utils.workspace_scope import (
            scoped_dataset_queryset_for_stored_workspace,
        )

        try:
            requested_dataset_ids = [
                str(UUID(str(value))) for value in scoped.get("dataset_ids") or []
            ]
        except (AttributeError, TypeError, ValueError) as exc:
            raise DashboardQueryScopeError(
                "Some dataset_ids are invalid or not in this workspace"
            ) from exc
        dataset_ids = []
        if requested_dataset_ids or expand_empty_scopes:
            dataset_queryset = scoped_dataset_queryset_for_stored_workspace(workspace)
            if requested_dataset_ids:
                dataset_queryset = dataset_queryset.filter(id__in=requested_dataset_ids)
            dataset_ids = sorted(
                str(value) for value in dataset_queryset.values_list("id", flat=True)
            )
        if requested_dataset_ids and len(dataset_ids) != len(requested_dataset_ids):
            raise DashboardQueryScopeError(
                "Some dataset_ids are invalid or not in this workspace"
            )
        scoped["dataset_ids"] = dataset_ids

    return scoped


# Exact dashboards may hydrate wide attribute Maps. Do not impose a row-count
# ceiling: wide but selective production reads can legitimately scan many
# compact rows. Bound the work by wall time, bytes, memory, result size, and
# concurrency instead so a read either completes or fails closed without
# monopolising the shared cluster.
_DASHBOARD_TRACE_READ_SETTINGS = {
    "max_threads": settings.DASHBOARD_TRACE_READ_MAX_THREADS,
    "max_bytes_to_read": settings.DASHBOARD_TRACE_READ_MAX_BYTES,
    "max_memory_usage": settings.DASHBOARD_TRACE_READ_MAX_MEMORY_BYTES,
    "read_overflow_mode": "throw",
    "max_result_rows": settings.DASHBOARD_TRACE_READ_MAX_RESULT_ROWS,
    "max_result_bytes": settings.DASHBOARD_TRACE_READ_MAX_RESULT_BYTES,
    "result_overflow_mode": "throw",
    "timeout_overflow_mode": "throw",
}
_DASHBOARD_TRACE_MAX_CONCURRENT_METRICS = (
    settings.DASHBOARD_TRACE_MAX_CONCURRENT_METRICS
)
_DASHBOARD_EXACT_QUERY_TIMEOUT_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS

# Property/value pickers use the reviewed environment-backed interaction wall.
# Begin that request-owned wall before project and cursor preparation.
# Exhaustion returns an advancing cursor over the same unconsumed interval, so
# changing the wall affects page density, never exactness or retained reach.
_FILTER_VALUES_INTERACTIVE_TIMEOUT_MS = settings.DASHBOARD_FILTER_VALUE_WALL_MS
_FILTER_VALUE_BATCH_CURSOR_RESOURCE = "dashboard_filter_value_project_batches"
_FILTER_VALUE_BATCH_CURSOR_MARKER = "project_batches_v1"
_FILTER_VALUE_RETAINED_START = datetime(1970, 1, 1, tzinfo=UTC)
_FINITE_NATIVE_FILTER_VALUE_MAX = settings.DASHBOARD_FILTER_VALUE_FINITE_MAX
_LEGACY_NATIVE_FILTER_VALUE_MAX = settings.DASHBOARD_FILTER_VALUE_LEGACY_MAX
_FINITE_NATIVE_FILTER_VALUE_MAX_RESULT_BYTES = (
    settings.DASHBOARD_FILTER_VALUE_MAX_RESULT_BYTES
)


def _run_filter_value_pg_read(deadline, read):
    """Read picker metadata with cooperative checks, not a statement timer."""
    with application_postgres_reads(
        connection=connection,
        atomic=transaction.atomic,
        check_request=lambda: deadline.remaining_ms(
            _FILTER_VALUES_INTERACTIVE_TIMEOUT_MS
        ),
        read_only=True,
    ):
        return read()


def _session_overlay_filter_value_ids(
    *,
    project_ids,
    search: str,
    value_after: str | None,
    limit: int,
    deadline,
) -> tuple[str, ...]:
    """Return a bounded keyset of session ids matching editable UI labels."""

    if not search:
        return ()
    from tracer.models.trace_session import TraceSessionOverlay

    def read_overlay_ids():
        queryset = TraceSessionOverlay.objects.filter(
            project_id__in=project_ids,
            display_name__icontains=search,
        )
        if value_after is not None:
            queryset = queryset.filter(trace_session_id__gt=value_after)
        return list(
            queryset.order_by("trace_session_id").values_list(
                "trace_session_id", flat=True
            )[:limit]
        )

    return tuple(
        str(value) for value in _run_filter_value_pg_read(deadline, read_overlay_ids)
    )


def _filter_value_digest(value: str) -> str:
    """Match the exact string-value digest used by the CH value selectors."""

    return blake2b(str(value).encode("utf-8"), digest_size=16).hexdigest()


def _valid_filter_value_project_ids(raw_project_ids) -> tuple[str, ...]:
    """Canonicalize request-owned project ids without consulting tenancy data."""

    valid: set[str] = set()
    for raw_project_id in raw_project_ids or ():
        try:
            valid.add(str(UUID(str(raw_project_id))))
        except (AttributeError, TypeError, ValueError):
            # Preserve the historical endpoint behavior: malformed and foreign
            # ids contribute no data. They also must not become a physical
            # project boundary in a signed continuation.
            continue
    return tuple(sorted(valid))


def _bounded_authorized_filter_value_projects(
    request,
    project_ids: tuple[str, ...],
    *,
    deadline,
) -> tuple[str, ...]:
    """Authorize at most one selector-sized project batch under the request wall."""

    if len(project_ids) > ATTRIBUTE_READ_MAX_PROJECTS:
        raise ValueError("filter-value project authorization batch is too large")
    if not project_ids:
        return ()
    rows = _run_filter_value_pg_read(
        deadline,
        lambda: list(
            project_queryset_for_request(request)
            .filter(id__in=project_ids)
            .order_by("id")
            .values_list("id", flat=True)[: ATTRIBUTE_READ_MAX_PROJECTS + 1]
        ),
    )
    return tuple(str(project_id) for project_id in rows)


@dataclass(frozen=True)
class _FilterValueProjectScope:
    """One authorized physical project batch and its resumable logical scope."""

    mode: str
    requested_project_ids: tuple[str, ...]
    project_ids: tuple[str, ...] = ()
    batch_end_project_id: str = ""
    explicit_scan_offset: int = 0
    has_later_projects: bool = False

    @property
    def batched(self) -> bool:
        return self.mode != "fixed"

    def cursor_identity(self) -> dict:
        return {
            "mode": self.mode,
            **(
                {"requested_project_ids": self.requested_project_ids}
                if self.mode == "explicit"
                else {}
            ),
        }


def _next_filter_value_project_batch(
    request,
    scope: _FilterValueProjectScope,
    *,
    deadline,
) -> _FilterValueProjectScope:
    """Resolve one bounded next batch without materializing a workspace scope."""

    if scope.mode == "workspace":
        projects = project_queryset_for_request(request).order_by("id")
        if scope.batch_end_project_id:
            projects = projects.filter(id__gt=scope.batch_end_project_id)
        rows = _run_filter_value_pg_read(
            deadline,
            lambda: list(
                projects.values_list("id", flat=True)[: ATTRIBUTE_READ_MAX_PROJECTS + 1]
            ),
        )
        project_ids = tuple(
            str(project_id) for project_id in rows[:ATTRIBUTE_READ_MAX_PROJECTS]
        )
        return replace(
            scope,
            project_ids=project_ids,
            batch_end_project_id=(
                project_ids[-1] if project_ids else scope.batch_end_project_id
            ),
            has_later_projects=len(rows) > ATTRIBUTE_READ_MAX_PROJECTS,
        )

    if scope.mode != "explicit":
        return scope

    offset = int(scope.explicit_scan_offset)
    candidates = scope.requested_project_ids
    # Process exactly one finite candidate chunk per gesture. A foreign-heavy
    # explicit list must not issue O(N/64) PostgreSQL statements while trying
    # to fill one authorized batch; an empty authorized chunk is itself signed
    # progress and the next gesture resumes at this candidate offset.
    candidate_chunk = candidates[offset : offset + ATTRIBUTE_READ_MAX_PROJECTS]
    offset += len(candidate_chunk)
    authorized = _bounded_authorized_filter_value_projects(
        request,
        candidate_chunk,
        deadline=deadline,
    )
    project_ids = tuple(authorized)
    return replace(
        scope,
        project_ids=project_ids,
        batch_end_project_id=(
            project_ids[-1] if project_ids else scope.batch_end_project_id
        ),
        explicit_scan_offset=offset,
        has_later_projects=offset < len(candidates),
    )


def _prepare_filter_value_project_scope(
    request,
    raw_project_ids,
    *,
    deadline,
    cursor_token: str | None,
) -> _FilterValueProjectScope:
    """Choose the compatibility or bounded-batch project-scope contract."""

    requested = _valid_filter_value_project_ids(raw_project_ids)
    if raw_project_ids:
        if len(requested) <= ATTRIBUTE_READ_MAX_PROJECTS:
            authorized = _bounded_authorized_filter_value_projects(
                request,
                requested,
                deadline=deadline,
            )
            return _FilterValueProjectScope(
                mode="fixed",
                requested_project_ids=requested,
                project_ids=authorized,
                batch_end_project_id=authorized[-1] if authorized else "",
            )
        scope = _FilterValueProjectScope(
            mode="explicit",
            requested_project_ids=requested,
            has_later_projects=True,
        )
    else:
        scope = _FilterValueProjectScope(
            mode="workspace",
            requested_project_ids=(),
            has_later_projects=True,
        )
    # A resumed batch cursor carries (and re-authorizes) its own finite batch.
    # Avoid querying the first workspace page merely to throw it away.
    if cursor_token:
        return scope
    return _next_filter_value_project_batch(request, scope, deadline=deadline)


def _reauthorize_filter_value_cursor_batch(
    request,
    project_ids: tuple[str, ...],
    *,
    deadline,
) -> None:
    authorized = _bounded_authorized_filter_value_projects(
        request,
        project_ids,
        deadline=deadline,
    )
    if authorized != project_ids:
        raise ListCursorError(
            "cursor_mismatch",
            "The continuation cursor no longer matches this workspace.",
        )


@dataclass(frozen=True)
class _BatchedFilterValueCursor:
    scope: _FilterValueProjectScope
    cursor_scope: dict
    cursor_query: dict
    cursor_state: object | None
    physical_order: tuple
    seen_reference: tuple
    new_project_batch: bool


# Socket timeouts bound individual I/O, not the lifetime of a native call.
# Never queue optional work or wait for a late driver during request cleanup.
_RETAINED_LOOKUP_SLOT = BoundedSemaphore(1)
_RETAINED_PAGE_RESERVE_MS = 1_000
_RETAINED_PAGE_HANDOFF_MS = 100


@dataclass(frozen=True)
class _RetainedLookup:
    """The one in-flight lookup that concurrent first pages may join."""

    future: Future
    window_end: datetime
    deadline: ReadDeadline


class _RetainedLookupInFlight:
    """Process-wide holder for the one in-flight lookup pages may join."""

    def __init__(self) -> None:
        # Guards ``current`` and the slot hand-over, never a ClickHouse read.
        self.lock = Lock()
        self.current: _RetainedLookup | None = None


_RETAINED = _RetainedLookupInFlight()


def _retained_lookup_refused_reason() -> str | None:
    """Name a lane that would refuse the optional lookup, before any slot.

    A server profile locked at readonly=1 accepts no client settings, and the
    optional metadata read is never sent without its server-side time cap.
    """
    # Resolve at call time; the selector uses this same process-wide client.
    from tracer.services.clickhouse.v2 import query_service

    client = query_service.get_v2_query_client()
    if getattr(client, "server_enforced_readonly", False) and not getattr(
        client, "allow_query_settings_with_server_readonly", False
    ):
        return "server_enforced_readonly"
    return None


def _joined_retained_start(
    lookup: _RetainedLookup,
    retained_start: datetime | None,
    *,
    window_end: datetime,
) -> datetime | None:
    """Reuse another page's global part minimum only where it is exact here.

    A minimum earlier than this window's end belongs to a part inside it too.
    ``None`` (or a minimum at or after this end) proves an empty window only if
    the other lookup covered at least this window; otherwise stay lossless.
    """

    if retained_start is not None and retained_start < window_end:
        return retained_start
    if lookup.window_end >= window_end:
        return None
    return _FILTER_VALUE_RETAINED_START


def _batched_span_system_retained_window_start(
    project_ids,
    *,
    window_end: datetime,
    deadline,
) -> datetime:
    """Reserve the page and its handoff before allocating any metadata wait.

    Budget for wakeup, seen-state preparation and page admission, then spend
    at most half of what remains. This caps our requested wait; scheduling and
    queue delays can still reduce the time left at page entry. Every span-table
    first page (fixed-scope and workspace lanes) uses this bounded path.
    """
    # Anchor before sampling the parent so setup cannot renew either wall.
    lookup_deadline = ReadDeadline.start(ATTRIBUTE_READ_METADATA_TIMEOUT_MS)
    try:
        budget = (
            deadline.remaining_ms()
            - _RETAINED_PAGE_RESERVE_MS
            - _RETAINED_PAGE_HANDOFF_MS
        ) // 2
    except ReadDeadlineExceeded:
        return _FILTER_VALUE_RETAINED_START
    if budget < 25:
        return _FILTER_VALUE_RETAINED_START
    try:
        refused_reason = _retained_lookup_refused_reason()
    except Exception as exc:  # noqa: BLE001 - optional metadata; epoch is lossless
        logger.warning(
            "dashboard_filter_value_retained_window_lookup_failed",
            error_class=type(exc).__name__,
        )
        return _FILTER_VALUE_RETAINED_START
    if refused_reason is not None:
        logger.info(
            "dashboard_filter_value_retained_window_lookup_skipped",
            reason=refused_reason,
        )
        return _FILTER_VALUE_RETAINED_START
    lookup_deadline = replace(
        lookup_deadline, total_ms=min(budget, lookup_deadline.total_ms)
    )

    with _RETAINED.lock:
        joined = _RETAINED.current
        if joined is None:
            if not _RETAINED_LOOKUP_SLOT.acquire(blocking=False):
                return _FILTER_VALUE_RETAINED_START
            leader = _RetainedLookup(Future(), window_end, lookup_deadline)
            _RETAINED.current = leader

    if joined is not None:
        # Concurrent first pages share the in-flight read instead of skipping
        # the floor. Never wait past the leader's own waiter: a stalled driver
        # must not add its allowance to every later first page.
        try:
            wait_ms = min(
                lookup_deadline.remaining_ms(), joined.deadline.remaining_ms()
            )
        except ReadDeadlineExceeded:
            logger.info(
                "dashboard_filter_value_retained_window_lookup_skipped",
                reason="expired_lookup_in_flight",
            )
            return _FILTER_VALUE_RETAINED_START
        try:
            retained_start = _joined_retained_start(
                joined,
                joined.future.result(timeout=wait_ms / 1000),
                window_end=window_end,
            )
            return retained_attribute_window_start(
                retained_start, window_end=window_end
            )
        except Exception as exc:  # noqa: BLE001 - optional metadata; epoch is lossless
            logger.warning(
                "dashboard_filter_value_retained_window_lookup_failed",
                error_class=type(exc).__name__,
            )
            return _FILTER_VALUE_RETAINED_START

    future = leader.future

    def finish():
        with _RETAINED.lock:
            if _RETAINED.current is leader:
                _RETAINED.current = None
            _RETAINED_LOOKUP_SLOT.release()

    def lookup():
        try:
            selector = AttributeReadSelector(
                typed_only=True,
                json_attribute_mode="arrays",
                wall_timeout_ms=lookup_deadline.remaining_ms(),
                retained_lookup_deadline=lookup_deadline,
            )
            return selector.retained_window_start(project_ids, window_end=window_end)
        finally:
            finish()

    def run():
        try:
            future.set_result(lookup())
        except Exception as exc:  # noqa: BLE001 - deliver worker failure to the waiter
            future.set_exception(exc)

    try:
        # Executor workers are joined at interpreter shutdown, even after the
        # request timed out. A late optional read must not hold the process open.
        Thread(target=run, name="retained-window", daemon=True).start()
    except RuntimeError as exc:  # Thread did not start: no worker owns the slot.
        future.set_exception(exc)
        finish()
        return _FILTER_VALUE_RETAINED_START
    try:
        retained_start = future.result(timeout=lookup_deadline.remaining_ms() / 1000)
        return retained_attribute_window_start(retained_start, window_end=window_end)
    except Exception as exc:  # noqa: BLE001 - optional metadata; epoch is lossless
        logger.warning(
            "dashboard_filter_value_retained_window_lookup_failed",
            error_class=type(exc).__name__,
        )
        return _FILTER_VALUE_RETAINED_START


def _batched_filter_value_cursor(
    request,
    scope: _FilterValueProjectScope,
    *,
    deadline,
    cursor_token: str | None,
    page_size: int,
    lane: str,
    query: dict,
) -> _BatchedFilterValueCursor:
    """Decode one tenant-bound cursor and re-authorize its finite project batch."""

    cursor_scope = cursor_scope_for_request(request, project_ids=[])
    cursor_query = {
        **query,
        "project_scope": scope.cursor_identity(),
    }
    if not cursor_token:
        return _BatchedFilterValueCursor(
            scope,
            cursor_scope,
            cursor_query,
            None,
            (),
            (),
            True,
        )

    cursor_state, cursor_window_mode = decode_native_list_cursor(
        cursor_token,
        resource=_FILTER_VALUE_BATCH_CURSOR_RESOURCE,
        scope=cursor_scope,
        query=cursor_query,
        page_size=page_size,
    )
    cursor_query.pop("query_window_mode", None)

    if len(cursor_state.order) != 8:
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    (
        marker,
        batch_end_project_id,
        raw_project_ids,
        has_later_projects,
        explicit_scan_offset,
        stored_lane,
        physical_order,
        seen_reference,
    ) = cursor_state.order
    if (
        marker != _FILTER_VALUE_BATCH_CURSOR_MARKER
        or stored_lane != lane
        or not isinstance(batch_end_project_id, str)
        or not isinstance(raw_project_ids, tuple)
        or len(raw_project_ids) > ATTRIBUTE_READ_MAX_PROJECTS
        or tuple(sorted(set(raw_project_ids))) != raw_project_ids
        or any(not isinstance(project_id, str) for project_id in raw_project_ids)
        or not isinstance(has_later_projects, bool)
        or not isinstance(explicit_scan_offset, int)
        or explicit_scan_offset < 0
        or not isinstance(physical_order, tuple)
        or not isinstance(seen_reference, tuple)
        or (
            scope.mode == "explicit"
            and explicit_scan_offset > len(scope.requested_project_ids)
        )
        or (scope.mode == "workspace" and explicit_scan_offset != 0)
        or (raw_project_ids and batch_end_project_id != raw_project_ids[-1])
        or (
            scope.mode == "explicit"
            and any(
                project_id
                not in scope.requested_project_ids[
                    max(
                        0, explicit_scan_offset - ATTRIBUTE_READ_MAX_PROJECTS
                    ) : explicit_scan_offset
                ]
                for project_id in raw_project_ids
            )
        )
        or (not raw_project_ids and not has_later_projects)
    ):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")

    resumed_scope = replace(
        scope,
        project_ids=raw_project_ids,
        batch_end_project_id=batch_end_project_id,
        explicit_scan_offset=explicit_scan_offset,
        has_later_projects=has_later_projects,
    )
    new_project_batch = not raw_project_ids
    if raw_project_ids:
        _reauthorize_filter_value_cursor_batch(
            request,
            raw_project_ids,
            deadline=deadline,
        )
    else:
        resumed_scope = _next_filter_value_project_batch(
            request,
            resumed_scope,
            deadline=deadline,
        )
    return _BatchedFilterValueCursor(
        resumed_scope,
        cursor_scope,
        cursor_query,
        cursor_state,
        physical_order,
        seen_reference,
        new_project_batch,
    )


def _load_batched_filter_value_seen_state(
    cursor: _BatchedFilterValueCursor,
    *,
    page_size: int,
    window_start: datetime,
    window_end: datetime,
):
    binding = {
        "scope": cursor.cursor_scope,
        "query": cursor.cursor_query,
        "page_size": page_size,
        "window_start": window_start,
        "window_end": window_end,
    }
    seen_state = load_attribute_cursor_seen_state(
        cursor.seen_reference,
        resource=_FILTER_VALUE_BATCH_CURSOR_RESOURCE,
        binding=binding,
        validate_digest=lambda value: (
            len(value) == 32
            and all(character in "0123456789abcdef" for character in value)
        ),
    )
    if cursor.cursor_state is not None and (
        cursor.cursor_state.seen_rows != seen_state.seen_count
    ):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    return seen_state, binding


def _encode_batched_filter_value_cursor(
    cursor: _BatchedFilterValueCursor,
    *,
    page_size: int,
    window_start: datetime,
    window_end: datetime,
    seen_state,
    state_binding: dict,
    appended_digests,
    lane: str,
    physical_order: tuple,
    physical_has_more: bool,
) -> tuple[bool, str, str | None]:
    """Persist global de-duplication and encode the next physical/batch step."""

    advance_project_batch = not physical_has_more and cursor.scope.has_later_projects
    has_more = physical_has_more or advance_project_batch
    if not has_more:
        return False, "exhausted", None
    appended = tuple(appended_digests)
    seen_reference = persist_attribute_cursor_seen_state(
        seen_state,
        appended,
        resource=_FILTER_VALUE_BATCH_CURSOR_RESOURCE,
        binding=state_binding,
        validate_digest=lambda value: (
            len(value) == 32
            and all(character in "0123456789abcdef" for character in value)
        ),
    )
    next_order = (
        _FILTER_VALUE_BATCH_CURSOR_MARKER,
        cursor.scope.batch_end_project_id,
        () if advance_project_batch else cursor.scope.project_ids,
        cursor.scope.has_later_projects,
        cursor.scope.explicit_scan_offset,
        lane,
        physical_order,
        seen_reference,
    )
    next_cursor = encode_list_cursor(
        resource=_FILTER_VALUE_BATCH_CURSOR_RESOURCE,
        scope=cursor.cursor_scope,
        query=cursor.cursor_query,
        page_size=page_size,
        window_start=window_start,
        window_end=window_end,
        order=next_order,
        seen_rows=seen_state.seen_count + len(appended),
    )
    return True, "continuation", next_cursor


def _empty_batched_filter_value_payload(
    cursor: _BatchedFilterValueCursor,
    *,
    page_size: int,
    lane: str,
    window_start: datetime,
    window_end: datetime,
    extra: dict | None = None,
) -> dict:
    """Return an exact no-read batch transition or a terminal empty result."""

    seen_state, state_binding = _load_batched_filter_value_seen_state(
        cursor,
        page_size=page_size,
        window_start=window_start,
        window_end=window_end,
    )
    has_more, browse_status, next_cursor = _encode_batched_filter_value_cursor(
        cursor,
        page_size=page_size,
        window_start=window_start,
        window_end=window_end,
        seen_state=seen_state,
        state_binding=state_binding,
        appended_digests=(),
        lane=lane,
        physical_order=(),
        physical_has_more=False,
    )
    return {
        "values": [],
        "query_complete": True,
        "query_status": "complete",
        "query_window_start": window_start,
        "query_window_end": window_end,
        "has_more": has_more,
        "browse_status": browse_status,
        "next_cursor": next_cursor,
        **(extra or {}),
    }


def _batched_configured_filter_value_page(
    cursor: _BatchedFilterValueCursor,
    *,
    page_size: int,
    lane: str,
    window_start: datetime,
    window_end: datetime,
    values: list[dict],
    search: str,
) -> dict:
    """Page one stable configured vocabulary after batched target authorization."""

    filtered_values = _filter_value_options_for_search(values, search)
    physical_order = cursor.physical_order
    if cursor.new_project_batch:
        offset = 0
    elif (
        len(physical_order) != 1
        or not isinstance(physical_order[0], int)
        or physical_order[0] < 0
        or physical_order[0] > len(filtered_values)
    ):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    else:
        offset = physical_order[0]
    page_values = filtered_values[offset : offset + page_size]
    next_offset = offset + len(page_values)
    physical_has_more = next_offset < len(filtered_values)
    # Once any authorized config for this exact template has been found, every
    # option comes from that one stable template. Scanning later projects would
    # only rediscover the same vocabulary, so terminate the project walk after
    # the configured ordinal page finishes.
    found_cursor = replace(
        cursor,
        scope=replace(cursor.scope, has_later_projects=False),
    )
    seen_state, state_binding = _load_batched_filter_value_seen_state(
        found_cursor,
        page_size=page_size,
        window_start=window_start,
        window_end=window_end,
    )
    has_more, browse_status, next_cursor = _encode_batched_filter_value_cursor(
        found_cursor,
        page_size=page_size,
        window_start=window_start,
        window_end=window_end,
        seen_state=seen_state,
        state_binding=state_binding,
        appended_digests=(),
        lane=lane,
        physical_order=(next_offset,),
        physical_has_more=physical_has_more,
    )
    return {
        "values": page_values,
        "query_complete": True,
        "query_status": "complete",
        "has_more": has_more,
        "browse_status": browse_status,
        "next_cursor": next_cursor,
    }


def _legacy_filter_value_scope_metadata(
    payload: dict,
    scope: _FilterValueProjectScope,
) -> dict:
    """Label a no-cursor first-batch response truthfully when scope remains."""

    if not scope.has_later_projects:
        return payload
    return {
        **payload,
        "query_complete": False,
        "query_status": "sampled",
        "query_error_code": "sample_limit",
        "has_more": False,
        "browse_status": "limit_reached",
        "next_cursor": None,
    }


def _filter_value_options_for_search(values, search):
    """Apply one Unicode-aware, case-insensitive picker search on the server."""

    needle = str(search or "").strip().casefold()
    if not needle:
        return list(values)
    searchable_fields = ("value", "label", "name", "email", "description")
    return [
        option
        for option in values
        if any(
            needle
            in str("" if option.get(field) is None else option.get(field)).casefold()
            for field in searchable_fields
        )
    ]


def _configured_eval_template_filter_values(eval_template):
    """Return the exact finite picker vocabulary declared by an eval template."""

    template_config = eval_template.config or {}
    output_type = "SCORE"
    if isinstance(template_config, dict):
        normalized_output = (
            (template_config.get("output") or "")
            .upper()
            .replace("/", "_")
            .replace(" ", "_")
        )
        if normalized_output in {"PASS_FAIL", "CHOICE", "CHOICES", "SCORE"}:
            output_type = normalized_output

    if output_type == "PASS_FAIL":
        return [
            {"value": "Passed", "label": "Passed"},
            {"value": "Failed", "label": "Failed"},
        ]
    if output_type in {"CHOICE", "CHOICES"}:
        return list(configured_value_options(eval_template.choices))
    # Score evals use numeric entry rather than a misleading categorical
    # vocabulary.
    return []


def _filter_value_content_digest(values) -> str:
    """Bind an ordinal continuation to its complete exact vocabulary."""

    return _filter_value_digest(
        json.dumps(
            values,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    )


def _finite_filter_value_cursor_page(
    request,
    *,
    project_ids,
    query,
    values,
    search,
    page_size,
    cursor_token,
    query_complete=True,
    content_identity=None,
):
    """Return an exact signed ordinal page over a finite server-held vocabulary.

    The full finite vocabulary is bound into the cursor query identity.  This
    helper must never receive a changing database sample: ordinal continuation
    is safe only for configuration/static values with a stable order.
    """

    filtered_values = _filter_value_options_for_search(values, search)
    cursor_scope = cursor_scope_for_request(request, project_ids=project_ids)
    cursor_query = {
        **query,
        "search": search,
        "content_identity": (
            list(values) if content_identity is None else content_identity
        ),
    }
    cursor_resource = "dashboard_configured_filter_values"
    if cursor_token:
        cursor_state = decode_list_cursor(
            cursor_token,
            resource=cursor_resource,
            scope=cursor_scope,
            query=cursor_query,
            page_size=page_size,
        )
        if (
            len(cursor_state.order) != 1
            or not isinstance(cursor_state.order[0], int)
            or cursor_state.order[0] < 0
            or cursor_state.order[0] > len(filtered_values)
        ):
            raise ListCursorError(
                "invalid_cursor",
                "The continuation cursor is invalid.",
            )
        offset = cursor_state.order[0]
        window_start = cursor_state.window_start
        window_end = cursor_state.window_end
    else:
        offset = 0
        window_start = datetime(1970, 1, 1, tzinfo=UTC)
        window_end = datetime.now(UTC)

    page_values = filtered_values[offset : offset + page_size]
    next_offset = offset + len(page_values)
    has_more = next_offset < len(filtered_values)
    next_cursor = None
    if has_more:
        next_cursor = encode_list_cursor(
            resource=cursor_resource,
            scope=cursor_scope,
            query=cursor_query,
            page_size=page_size,
            window_start=window_start,
            window_end=window_end,
            order=(next_offset,),
            seen_rows=next_offset,
        )

    payload = {
        "values": page_values,
        "query_complete": bool(query_complete),
        "query_status": "complete" if query_complete else "sampled",
        "has_more": has_more,
        "browse_status": (
            "continuation"
            if has_more
            else "exhausted"
            if query_complete
            else "limit_reached"
        ),
        "next_cursor": next_cursor,
    }
    if not query_complete:
        payload["query_error_code"] = "sample_limit"
    return payload


# Public dashboard misses must return in the same wall budget as the rest of
# the interactive analytics surface. The rollup route issues at most two
# statements (span states plus the independently keyed trace-count states),
# and both consume one request-owned deadline.
_DASHBOARD_INTERACTIVE_TIMEOUT_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
_DASHBOARD_ROLLUP_MAX_QUERIES = settings.DASHBOARD_ROLLUP_MAX_QUERIES
_DASHBOARD_ROLLUP_MAX_POINTS = settings.DASHBOARD_ROLLUP_MAX_POINTS
_DASHBOARD_ROLLUP_READ_SETTINGS = {
    "max_threads": settings.DASHBOARD_TRACE_READ_MAX_THREADS,
    "max_bytes_to_read": settings.DASHBOARD_TRACE_READ_MAX_BYTES,
    "max_memory_usage": settings.DASHBOARD_TRACE_READ_MAX_MEMORY_BYTES,
    "read_overflow_mode": "throw",
    "max_result_rows": _DASHBOARD_ROLLUP_MAX_POINTS + 1,
    "max_result_bytes": settings.DASHBOARD_ROLLUP_MAX_RESULT_BYTES,
    "result_overflow_mode": "throw",
    "timeout_overflow_mode": "throw",
}

# Token of the physical source that answers span metrics: ``spans``'s own
# hourly aggregate states, merged from the projections maintained inside the
# table. It replaced ``spans_hourly_rollup``, a separate materialized view
# that counted insert deliveries the ReplacingMergeTree base had already
# collapsed, so unfiltered widgets read a multiple of the filtered truth.
_DASHBOARD_SPAN_STATE_SOURCE = "spans_hourly_states"

_DASHBOARD_ROLLUP_SUM_COLUMNS = {
    "tokens": "total_tokens_sum",
    "total_tokens": "total_tokens_sum",
    "input_tokens": "prompt_tokens_sum",
    "output_tokens": "completion_tokens_sum",
    "cost": "cost_sum",
}
_DASHBOARD_ROLLUP_LATENCY_INDEX = {
    "avg": 1,
    "median": 1,
    "p50": 1,
    "p95": 2,
    "p99": 3,
}


def _fetch_exact_dashboard_rows(
    *,
    analytics,
    sql,
    params,
    timeout_ms,
    settings,
    on_result=None,
):
    """Run one exact full-window statement without rewriting query semantics.

    ``start_date`` and ``end_date`` can scope window-global latest-state,
    deduplication, evaluation, and filter relations in addition to the final
    output buckets. Replaying the SQL with narrower values is therefore not an
    equivalent partition. The executor sends the builder's SQL and parameters
    through unchanged and relies on finite ClickHouse read/result settings plus
    the worker timeout to fail closed.
    """

    result = analytics.execute_ch_query(
        sql,
        params=params,
        timeout_ms=timeout_ms,
        settings=settings,
    )
    if on_result is not None:
        on_result(result)
    return list(result.data or [])


def _pending_dashboard_payload(query_config):
    """Return a structurally valid response with no chartable aggregate data."""

    now = datetime.now(UTC).isoformat()
    return {
        "metrics": [],
        "time_range": {"start": now, "end": now},
        "granularity": query_config.get("granularity", "day"),
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
        "query_refreshing": True,
    }


def _dashboard_metric_key(metric):
    return str(metric.get("id") or metric.get("name") or "").strip().lower()


def _dashboard_rollup_expression(metric):
    """Return (physical source, aggregate expression, estimate strategy).

    Expressions are selected only from this code-owned whitelist. No request
    value is interpolated as a table, column, function, or alias.
    """

    if metric.get("type", "system_metric") != "system_metric":
        return None
    metric_name = _dashboard_metric_key(metric)
    aggregation = str(metric.get("aggregation") or "avg").lower()

    if metric_name == "latency":
        quantile_index = _DASHBOARD_ROLLUP_LATENCY_INDEX.get(aggregation)
        if quantile_index is None:
            return None
        strategy = (
            "hourly_tdigest_p50_proxy_for_average"
            if aggregation == "avg"
            else "hourly_tdigest"
        )
        return (
            _DASHBOARD_SPAN_STATE_SOURCE,
            f"(quantilesTDigestMerge(0.5, 0.95, 0.99)(latency_q))[{quantile_index}]",
            strategy,
        )

    if metric_name in _DASHBOARD_ROLLUP_SUM_COLUMNS:
        column = _DASHBOARD_ROLLUP_SUM_COLUMNS[metric_name]
        if aggregation == "sum":
            expression = f"sumMerge({column})"
        elif aggregation == "avg":
            expression = f"sumMerge({column}) / greatest(countMerge(n), 1)"
        elif aggregation == "count":
            expression = "countMerge(n)"
        else:
            return None
        return (
            _DASHBOARD_SPAN_STATE_SOURCE,
            expression,
            "hourly_aggregate_states",
        )

    if metric_name == "error_rate":
        if aggregation == "avg":
            expression = ERROR_RATE_MERGE_EXPRESSION
        elif aggregation == "sum":
            expression = "countMergeIf(n, status = 'ERROR')"
        elif aggregation == "count":
            expression = "countMerge(n)"
        else:
            return None
        return (
            _DASHBOARD_SPAN_STATE_SOURCE,
            expression,
            "hourly_aggregate_states",
        )

    if metric_name in {"span_count", "traffic"} and aggregation in {
        "count",
        "count_distinct",
        "sum",
    }:
        return (
            _DASHBOARD_SPAN_STATE_SOURCE,
            "countMerge(n)",
            "hourly_aggregate_states",
        )

    if metric_name == "project" and aggregation in {"count", "count_distinct"}:
        return (
            _DASHBOARD_SPAN_STATE_SOURCE,
            "uniqExact(project_id)",
            "hourly_state_keys",
        )

    if metric_name == "trace_count" and aggregation in {
        "count",
        "count_distinct",
    }:
        return (
            "trace_count_rollup",
            "uniqExactMerge(uniq_traces_state)",
            "hourly_exact_trace_states",
        )
    return None


# Widest window the widget editor offers at minute (7 days); an unaligned 7-day
# window spans one extra partial minute bucket.
_DASHBOARD_MAX_TIME_BUCKETS = int(timedelta(days=7) / timedelta(minutes=1)) + 1
_DASHBOARD_GRANULARITY_ORDER = DASHBOARD_GRANULARITIES  # minute..month


def _dashboard_bounded_granularity(
    granularity: str, window_start: datetime, window_end: datetime
) -> str | None:
    """Finest allowed granularity at or above the requested one within the ceiling."""
    order = _DASHBOARD_GRANULARITY_ORDER
    start = order.index(granularity) if granularity in order else order.index("day")
    for candidate in order[start:]:
        buckets = _generate_time_buckets(
            window_start, window_end, candidate, limit=_DASHBOARD_MAX_TIME_BUCKETS
        )
        if len(buckets) <= _DASHBOARD_MAX_TIME_BUCKETS:
            return candidate
    return None


def _dashboard_resolved_config(query_config):
    """Freeze a rolling preset once and enforce the public point ceiling."""

    window_builder = DatasetQueryBuilder(query_config)
    window_start, window_end = window_builder.parse_time_range()
    if window_start >= window_end:
        raise DashboardBoundedReadError("invalid_window")
    buckets = _generate_time_buckets(
        window_start,
        window_end,
        query_config.get("granularity", "day"),
    )
    if len(buckets) > _DASHBOARD_ROLLUP_MAX_POINTS:
        raise DashboardBoundedReadError("sample_limit")
    return (
        {
            **query_config,
            "time_range": {
                "custom_start": window_start.isoformat(),
                "custom_end": window_end.isoformat(),
            },
        },
        window_start,
        window_end,
    )


def _dashboard_degraded_payload(
    query_config,
    *,
    error_code,
    refresh_state=None,
):
    """Return typed unavailability without chartable zero or empty-bucket data."""

    try:
        window_start, window_end = DatasetQueryBuilder(query_config).parse_time_range()
    except (TypeError, ValueError):
        window_start = window_end = datetime.now(UTC)
    metrics = []
    for metric in query_config.get("metrics", []):
        metric_key = _dashboard_metric_key(metric)
        metrics.append(
            {
                "id": str(metric.get("id") or ""),
                "name": str(
                    metric.get("display_name")
                    or metric.get("displayName")
                    or metric.get("name")
                    or ""
                ),
                "aggregation": metric.get("aggregation", "avg"),
                "unit": metric.get("unit") or METRIC_UNITS.get(metric_key, ""),
                "series": [],
                "query_complete": False,
                "query_status": "degraded",
                "query_sampled": False,
                "query_exact": False,
                "query_provenance": "bounded_unavailable",
                "query_error_code": error_code,
            }
        )
    payload = {
        "metrics": metrics,
        "time_range": {
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
        },
        "granularity": query_config.get("granularity", "day"),
        "query_complete": False,
        "query_status": "degraded",
        "query_sampled": False,
        "query_exact": False,
        "query_provenance": "bounded_unavailable",
        "query_error_code": error_code,
    }
    if isinstance(refresh_state, dict):
        for key in ("query_refreshing", "query_refresh_failed"):
            if key in refresh_state:
                payload[key] = refresh_state[key]
    return payload


def _dashboard_refresh_is_running(refresh_state):
    """Report whether an exact refresh is actually computing this identity.

    ``read_or_schedule_exact_snapshot`` answers every cold identity with the
    pending envelope, including the ones whose refresh failed or was never
    enqueued; only the decorated ``query_refreshing`` flag distinguishes them.
    """

    return (
        isinstance(refresh_state, dict)
        and refresh_state.get("query_refreshing") is True
    )


def _dashboard_refresh_or_degraded(query_config, *, refresh_state, error_code):
    """Keep polling an exact refresh; expose unavailability only without one."""

    if (
        _dashboard_refresh_is_running(refresh_state)
        and refresh_state.get("query_status") == "pending"
    ):
        return deepcopy(refresh_state)
    return _dashboard_degraded_payload(
        query_config,
        error_code=error_code,
        refresh_state=refresh_state,
    )


def _validate_dashboard_rollup_result(result, expected_columns):
    columns = list(getattr(result, "columns", None) or [])
    rows = getattr(result, "data", None)
    if not isinstance(rows, list) or not set(expected_columns).issubset(columns):
        raise DashboardBoundedReadError("malformed_result")
    if len(rows) > _DASHBOARD_ROLLUP_MAX_POINTS:
        raise DashboardBoundedReadError("sample_limit")
    for row in rows:
        if not isinstance(row, dict):
            raise DashboardBoundedReadError("malformed_result")
        time_bucket = row.get("time_bucket")
        if not isinstance(time_bucket, (str, date, datetime)):
            raise DashboardBoundedReadError("malformed_result")
        for column in expected_columns:
            if column == "time_bucket":
                continue
            if column not in row:
                raise DashboardBoundedReadError("malformed_result")
            value = row.get(column)
            if value is not None and not isinstance(value, (Real, Decimal)):
                raise DashboardBoundedReadError("malformed_result")
            if isinstance(value, Decimal) and not value.is_finite():
                raise DashboardBoundedReadError("malformed_result")
            if isinstance(value, Real) and not isfinite(float(value)):
                raise DashboardBoundedReadError("malformed_result")
    return rows


def _read_dashboard_snapshot(
    query_config,
    cache_identity,
    *,
    namespace,
    refresh,
    schedule_on_miss=True,
    follow_admission_queue: bool = True,
):
    expected = cache_identity.get("eval_snapshot_semantics")
    requested_granularity = None
    if cache_identity.get("trace_snapshot_semantics") is not None:
        raw_gran = (cache_identity.get("query_config") or {}).get("granularity")
        if raw_gran in {"week", "month"}:
            requested_granularity = raw_gran

    def accepts_version(payload):
        if not isinstance(payload, dict):
            return False
        if expected is not None and payload.get("eval_snapshot_semantics") != expected:
            return False
        if (
            requested_granularity is not None
            and payload.get("granularity") != requested_granularity
        ):
            return False
        return True

    needs_guard = expected is not None or requested_granularity is not None
    return read_or_schedule_exact_snapshot(
        namespace,
        cache_identity,
        refresh=refresh,
        pending_payload=_pending_dashboard_payload(query_config),
        schedule_on_miss=schedule_on_miss,
        accept_snapshot=accepts_version if needs_guard else None,
        follow_admission_queue=follow_admission_queue,
    )


def _decorate_dashboard_exact_payload(payload):
    """Copy a completed cached payload without rewriting its provenance."""

    public_payload = deepcopy(payload)
    public_payload.pop("eval_snapshot_semantics", None)
    return public_payload


def _dashboard_snapshot_is_renderable(payload):
    return bool(
        isinstance(payload, dict)
        and payload.get("query_complete") is True
        and payload.get("query_status") == "complete"
        and payload.get("query_sampled") is False
        and isinstance(payload.get("metrics"), list)
        and all(
            isinstance(metric, dict)
            and metric.get("query_complete") is True
            and metric.get("query_status") == "complete"
            and metric.get("query_sampled") is False
            for metric in payload["metrics"]
        )
    )


def _read_dashboard_rollup_fast_path(
    query_config,
    *,
    refresh_state=None,
    deadline=None,
):
    """Read simple trace metrics from bounded materialized hourly states."""

    if (
        query_config.get("filters")
        or query_config.get("breakdowns")
        or query_config.get("granularity") == "minute"
    ):
        return _dashboard_refresh_or_degraded(
            query_config,
            refresh_state=refresh_state,
            error_code="bounded_shape_unavailable",
        )

    metrics = query_config.get("metrics", [])
    prepared = []
    for index, metric in enumerate(metrics):
        if metric.get("source", "traces") not in {"traces", "both", "all"}:
            return _dashboard_refresh_or_degraded(
                query_config,
                refresh_state=refresh_state,
                error_code="bounded_shape_unavailable",
            )
        if metric.get("filters"):
            return _dashboard_refresh_or_degraded(
                query_config,
                refresh_state=refresh_state,
                error_code="bounded_shape_unavailable",
            )
        expression = _dashboard_rollup_expression(metric)
        if expression is None:
            return _dashboard_refresh_or_degraded(
                query_config,
                refresh_state=refresh_state,
                error_code="bounded_shape_unavailable",
            )
        source, aggregate_expression, strategy = expression
        prepared.append(
            {
                "index": index,
                "metric": metric,
                "source": source,
                "alias": f"metric_{index}",
                "expression": aggregate_expression,
                "strategy": strategy,
            }
        )

    try:
        frozen_config, window_start, window_end = _dashboard_resolved_config(
            query_config
        )
    except DashboardBoundedReadError as exc:
        return _dashboard_refresh_or_degraded(
            query_config,
            error_code=exc.error_code,
            refresh_state=refresh_state,
        )

    project_ids = frozen_config.get("project_ids", [])
    builder = DashboardQueryBuilderV2(frozen_config)
    if not project_ids:
        metric_results: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for item in prepared:
            metric_info = builder.metric_info(item["metric"])
            metric_info.update(
                {
                    "source": "traces",
                    "query_complete": True,
                    "query_status": "complete",
                    "query_sampled": False,
                }
            )
            metric_results.append((metric_info, []))
        formatted = builder.format_results(metric_results)
        formatted.update(
            {
                "query_complete": True,
                "query_status": "complete",
                "query_sampled": False,
                "query_exact": True,
                "query_provenance": "authorized_empty_scope",
                "query_count": 0,
            }
        )
        for metric in formatted["metrics"]:
            metric.update(
                {
                    "query_exact": True,
                    "query_provenance": "authorized_empty_scope",
                }
            )
        if isinstance(refresh_state, dict):
            for key in ("query_refreshing", "query_refresh_failed"):
                if key in refresh_state:
                    formatted[key] = refresh_state[key]
        return formatted

    bucket_fn = GRANULARITY_TO_CH.get(frozen_config.get("granularity"))
    if bucket_fn is None:
        return _dashboard_refresh_or_degraded(
            frozen_config,
            error_code="bounded_shape_unavailable",
            refresh_state=refresh_state,
        )

    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in prepared:
        grouped.setdefault(item["source"], []).append(item)
    if len(grouped) > _DASHBOARD_ROLLUP_MAX_QUERIES:
        return _dashboard_refresh_or_degraded(
            frozen_config,
            error_code="bounded_shape_unavailable",
            refresh_state=refresh_state,
        )

    if deadline is None:
        deadline = ReadDeadline.start(_DASHBOARD_INTERACTIVE_TIMEOUT_MS)
    try:
        deadline.remaining_ms(_DASHBOARD_INTERACTIVE_TIMEOUT_MS)
    except ReadDeadlineExceeded:
        return _dashboard_refresh_or_degraded(
            frozen_config,
            error_code="read_budget_exceeded",
            refresh_state=refresh_state,
        )
    rows_by_index: dict[int, list[dict[str, Any]]] = {
        item["index"]: [] for item in prepared
    }
    started = monotonic()
    query_count = 0
    rows_returned = 0
    try:
        # Span metrics come from `spans`'s own hourly aggregate states and
        # trace counts from a materialized view over the same direct-write
        # table; bind both to that physical generation explicitly.
        analytics = V2AnalyticsQueryService()
        if not bool(getattr(analytics, "supports_per_query_read_settings", True)):
            return _dashboard_refresh_or_degraded(
                frozen_config,
                error_code="read_settings_unavailable",
                refresh_state=refresh_state,
            )
        for source, items in grouped.items():
            select_values = ",\n       ".join(
                f"{item['expression']} AS {item['alias']}" for item in items
            )
            if source == _DASHBOARD_SPAN_STATE_SOURCE:
                # The inner source carries its own project and window scope:
                # its predicates have to sit on the projection's own key
                # expressions for the states to be readable at all.
                from_clause = hourly_aggregate_state_source(
                    "project_id IN %(project_ids)s"
                )
                query = (
                    f"SELECT {bucket_fn}(hour) AS time_bucket,\n"
                    f"       {select_values}\n"
                    f"FROM {from_clause}\n"
                    "GROUP BY time_bucket\n"
                    "ORDER BY time_bucket\n"
                    "LIMIT %(result_limit)s"
                )
            elif source == "trace_count_rollup":
                # Same window split as the span states: whole hours from the
                # rollup, partial edge hours from raw root spans, so both
                # sources of one widget cover the same [start, end).
                from_clause = trace_count_state_source("project_id IN %(project_ids)s")
                query = (
                    f"SELECT {bucket_fn}(hour) AS time_bucket,\n"
                    f"       {select_values}\n"
                    f"FROM {from_clause}\n"
                    "GROUP BY time_bucket\n"
                    "ORDER BY time_bucket\n"
                    "LIMIT %(result_limit)s"
                )
            else:  # Defensive fence; source values are code-owned above.
                raise DashboardBoundedReadError("bounded_shape_unavailable")
            expected_columns = ["time_bucket", *(item["alias"] for item in items)]
            result = analytics.execute_ch_query(
                query,
                {
                    "project_ids": project_ids,
                    "start_date": window_start,
                    "end_date": window_end,
                    "result_limit": _DASHBOARD_ROLLUP_MAX_POINTS + 1,
                },
                timeout_ms=deadline.remaining_ms(_DASHBOARD_INTERACTIVE_TIMEOUT_MS),
                settings=_DASHBOARD_ROLLUP_READ_SETTINGS,
            )
            rows = _validate_dashboard_rollup_result(result, expected_columns)
            query_count += 1
            rows_returned += len(rows)
            for item in items:
                rows_by_index[item["index"]] = [
                    {
                        "time_bucket": row["time_bucket"],
                        "value": row[item["alias"]],
                    }
                    for row in rows
                ]
    except DashboardBoundedReadError as exc:
        return _dashboard_refresh_or_degraded(
            frozen_config,
            error_code=exc.error_code,
            refresh_state=refresh_state,
        )
    except Exception as exc:
        if is_read_budget_error(exc):
            error_code = "read_budget_exceeded"
            logger.warning(
                "dashboard_rollup_read_budget_exceeded",
                query_count=query_count,
            )
        elif is_clickhouse_query_error(exc):
            error_code = "query_failed"
            logger.warning(
                "dashboard_rollup_read_unavailable",
                error_type=type(exc).__name__,
            )
        else:
            error_code = "query_failed"
            logger.exception(
                "dashboard_rollup_read_failed",
                error_type=type(exc).__name__,
            )
        return _dashboard_refresh_or_degraded(
            frozen_config,
            error_code=error_code,
            refresh_state=refresh_state,
        )

    metric_results = []
    for item in prepared:
        metric_info = builder.metric_info(item["metric"])
        metric_info.update(
            {
                "source": "traces",
                "query_complete": True,
                "query_status": "complete",
                "query_sampled": False,
                "query_sampling_strategy": item["strategy"],
                "query_sampling_interval_seconds": 3_600,
            }
        )
        metric_results.append((metric_info, rows_by_index[item["index"]]))
    formatted = builder.format_results(metric_results)
    formatted.update(
        {
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
            # Neither source reduces to the latest live row version: the span
            # states are built per physical part, so unmerged versions and
            # retained ``is_deleted`` tombstones are counted, and trace counts
            # come from an independently refreshed rollup.
            "query_exact": False,
            "query_provenance": "materialized_rollup",
            "query_count": query_count,
            "query_rows_returned": rows_returned,
            "query_elapsed_ms": round((monotonic() - started) * 1000, 2),
        }
    )
    if isinstance(refresh_state, dict):
        for key in ("query_refreshing", "query_refresh_failed"):
            if key in refresh_state:
                formatted[key] = refresh_state[key]
    for item, formatted_metric in zip(prepared, formatted["metrics"], strict=True):
        formatted_metric.update(
            {
                "query_exact": False,
                "query_provenance": "materialized_rollup",
                "query_sampling_strategy": item["strategy"],
                "query_sampling_interval_seconds": 3_600,
            }
        )
    try:
        deadline.remaining_ms(floor_ms=1)
    except ReadDeadlineExceeded:
        return _dashboard_refresh_or_degraded(
            frozen_config,
            error_code="read_budget_exceeded",
            refresh_state=refresh_state,
        )
    return formatted


def _read_public_dashboard_query(
    query_config,
    *,
    cache_identity,
    refresh,
    namespace="dashboard-query",
    deadline=None,
    try_rollup=True,
):
    """Serve cached data or dispatch one deduplicated heavy refresh.

    Raises ``ReservedDashboardQueryError`` before any snapshot read or schedule
    when the query names a skill file-read evidence key.
    """

    _refuse_reserved_dashboard_query(query_config)
    if deadline is None:
        deadline = ReadDeadline.start(_DASHBOARD_INTERACTIVE_TIMEOUT_MS)
    if not try_rollup:
        try:
            snapshot = _read_dashboard_snapshot(
                query_config,
                cache_identity,
                namespace=namespace,
                refresh=bool(refresh),
            )
        except Exception:
            logger.exception("dashboard_exact_snapshot_schedule_failed")
            return _dashboard_degraded_payload(
                query_config,
                error_code="read_budget_exceeded",
                refresh_state={
                    "query_refreshing": False,
                    "query_refresh_failed": True,
                },
            )
        if _dashboard_snapshot_is_renderable(snapshot):
            return _decorate_dashboard_exact_payload(snapshot)
        if isinstance(snapshot, dict) and snapshot.get("query_status") == "pending":
            return _dashboard_refresh_or_degraded(
                query_config,
                refresh_state=snapshot,
                error_code="read_budget_exceeded",
            )
        return snapshot
    try:
        # Snapshot scheduling may spend up to two seconds in Redis/Temporal.
        # Reserve that time inside the same public wall instead of beginning a
        # fresh dispatch after synchronous ClickHouse work consumed the budget.
        deadline.remaining_ms(floor_ms=2_100)
    except ReadDeadlineExceeded:
        return _dashboard_degraded_payload(
            query_config,
            error_code="read_budget_exceeded",
        )
    try:
        snapshot = _read_dashboard_snapshot(
            query_config,
            cache_identity,
            namespace=namespace,
            refresh=bool(refresh),
        )
    except Exception:
        logger.exception("dashboard_exact_snapshot_schedule_failed")
        snapshot = {"query_refreshing": False, "query_refresh_failed": True}
    if _dashboard_snapshot_is_renderable(snapshot):
        return _decorate_dashboard_exact_payload(snapshot)
    return _read_dashboard_rollup_fast_path(
        query_config,
        refresh_state=snapshot if isinstance(snapshot, dict) else None,
        deadline=deadline,
    )


def _complete_empty_metric_results(builder, source):
    """Return exact empty rows for a concrete resource scope with no members."""

    results: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for metric in builder.metrics:
        metric_info = builder.metric_info(metric)
        metric_info.update(
            {
                "source": source,
                "query_complete": True,
                "query_status": "complete",
                "query_sampled": False,
            }
        )
        results.append((metric_info, []))
    return results


DASHBOARD_FILTER_COL_TYPE_TO_METRIC_TYPE = {
    "SYSTEM_METRIC": "system_metric",
    "EVAL_METRIC": "eval_metric",
    "ANNOTATION": "annotation_metric",
    "SPAN_ATTRIBUTE": "custom_attribute",
    "CUSTOM_COLUMN": "custom_column",
}

DASHBOARD_FILTER_OP_TO_INTERNAL = {
    "equals": "equal_to",
    "not_equals": "not_equal_to",
    "in": "contains",
    "not_in": "not_contains",
    "contains": "str_contains",
    "not_contains": "str_not_contains",
    "is_not_null": "is_set",
    "is_null": "is_not_set",
}

DASHBOARD_INTERNAL_FILTER_OP_TO_API = {
    internal_op: api_op
    for api_op, internal_op in DASHBOARD_FILTER_OP_TO_INTERNAL.items()
}

DASHBOARD_METRIC_TYPE_TO_FILTER_COL_TYPE = {
    metric_type: col_type
    for col_type, metric_type in DASHBOARD_FILTER_COL_TYPE_TO_METRIC_TYPE.items()
}

_DASHBOARD_NUMERIC_FILTER_OPS = {
    "greater_than",
    "greater_than_or_equal",
    "less_than",
    "less_than_or_equal",
    "between",
    "not_between",
}
_DASHBOARD_LEGACY_NUMERIC_FILTER_OPS = {
    "is_numeric": ("not_equals", 0),
    "is_not_numeric": ("equals", 0),
}


def _legacy_dashboard_filter_type(filter_item, filter_op):
    """Infer the canonical validation type without changing legacy semantics."""

    raw_type = str(
        filter_item.get("attribute_type")
        or filter_item.get("data_type")
        or filter_item.get("filter_type")
        or ""
    ).lower()
    type_aliases = {
        "string": "text",
        "str": "text",
        "float": "number",
        "integer": "number",
        "int": "number",
        "date": "datetime",
        "object": "map",
        "json": "map" if isinstance(filter_item.get("value"), dict) else "array",
        "list": "array",
    }
    if raw_type:
        return type_aliases.get(raw_type, raw_type)
    if isinstance(filter_item.get("value"), bool):
        return "boolean"
    if filter_op in _DASHBOARD_NUMERIC_FILTER_OPS:
        return "number"
    return "text"


def _canonicalize_persisted_dashboard_filter_for_read(filter_item, *, per_metric=False):
    """Return one canonical filter from either current or legacy storage.

    Dashboard widgets created before the canonical filter contract persisted
    the query builder's flattened ``metric_name``/``operator``/``value``
    shape.  Writes remain strict; this adapter exists only on the widget read
    path so those immutable historical configs can still be executed.
    """

    if not isinstance(filter_item, dict):
        return filter_item

    config = filter_item.get("filter_config")
    if "column_id" in filter_item and isinstance(config, dict):
        return {**filter_item, "filter_config": dict(config)}

    canonical_filter = filter_item.get("canonical_filter")
    if isinstance(canonical_filter, dict):
        restored = {
            key: value
            for key, value in canonical_filter.items()
            if key in FILTER_ITEM_ALLOWED_KEYS
        }
        canonical_config = restored.get("filter_config")
        if isinstance(canonical_config, dict):
            restored["filter_config"] = dict(canonical_config)
        return restored

    column_id = filter_item.get("metric_name")
    operator = filter_item.get("operator")
    metric_type = filter_item.get("metric_type") or "system_metric"
    col_type = DASHBOARD_METRIC_TYPE_TO_FILTER_COL_TYPE.get(metric_type)
    if not column_id or not operator or not col_type:
        # Let the strict serializer reject unknown/malformed historical data;
        # its details are sanitized by the caller before crossing the API.
        return filter_item

    legacy_numeric_op = _DASHBOARD_LEGACY_NUMERIC_FILTER_OPS.get(operator)
    if legacy_numeric_op:
        filter_op, filter_value = legacy_numeric_op
        filter_type = "number"
    else:
        filter_op = DASHBOARD_INTERNAL_FILTER_OP_TO_API.get(operator, operator)
        filter_value = filter_item.get("value")
        filter_type = _legacy_dashboard_filter_type(filter_item, filter_op)
    if filter_op in {"in", "not_in"} and not isinstance(filter_value, list):
        filter_value = [filter_value]

    canonical_config = {
        "filter_type": filter_type,
        "filter_op": filter_op,
        "filter_value": filter_value,
        "col_type": col_type,
    }
    restored = {
        "column_id": column_id,
        "filter_config": canonical_config,
    }
    for key in ("property_id", "display_name", "output_type"):
        if filter_item.get(key) is not None:
            restored[key] = filter_item[key]
    # Per-metric validation distinguishes a missing source from an explicit null.
    if "source" in filter_item and (per_metric or filter_item["source"] is not None):
        restored["source"] = filter_item["source"]
    return restored


def _canonicalize_persisted_dashboard_query_filters_for_read(query_config):
    """Canonicalize legacy read filters in memory; never mutate caller JSON."""

    if not isinstance(query_config, dict):
        return query_config
    restored = dict(query_config)
    filters = query_config.get("filters")
    if isinstance(filters, list):
        restored["filters"] = [
            _canonicalize_persisted_dashboard_filter_for_read(item) for item in filters
        ]

    metrics = query_config.get("metrics")
    if isinstance(metrics, list):
        restored_metrics = []
        for metric in metrics:
            if not isinstance(metric, dict):
                restored_metrics.append(metric)
                continue
            metric_copy = dict(metric)
            metric_filters = metric.get("filters")
            if isinstance(metric_filters, list):
                metric_copy["filters"] = [
                    _canonicalize_persisted_dashboard_filter_for_read(
                        filter_item, per_metric=True
                    )
                    for filter_item in metric_filters
                ]
            restored_metrics.append(metric_copy)
        restored["metrics"] = restored_metrics
    return restored


class DashboardReadQuerySerializer(DashboardReadFilterQuerySerializer):
    """Accept historical filters and annotation semantics on read endpoints only.

    Dashboard writes continue to use the strict canonical serializer.  The
    read-only query endpoint, however, must be able to replay a saved widget's
    historical flattened metric filters when the frontend submits that same
    config as an ad-hoc query.
    """

    legacy_annotation_compatibility = True

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if any(
            metric.get("type") == "annotation_metric"
            and metric.get("source", "traces") in ("traces", "both", "all", "")
            for metric in attrs.get("metrics", [])
        ):
            attrs["legacy_annotation_compatibility"] = True
        return attrs

    def to_internal_value(self, data):
        # Compatibility canonicalization must never iterate or silently coerce
        # malformed collection values. Although FilterListField's parser can
        # decode an optional empty query-param value, DRF rejects explicit JSON
        # ``null`` before that parser for this body field. Preserve the existing
        # DashboardQuery request contract and reject every non-list shape with a
        # bounded validation error before the read adapter touches it.
        if isinstance(data, dict):
            if "filters" in data and not isinstance(data["filters"], list):
                raise serializers.ValidationError(
                    {"filters": ["Expected a list of filter objects."]}
                )

            metrics = data.get("metrics")
            if "metrics" in data and not isinstance(metrics, list):
                raise serializers.ValidationError(
                    {"metrics": ["Expected a list of metric objects."]}
                )

            if isinstance(metrics, list):
                metric_errors: list[dict[str, list[str]]] = [{} for _metric in metrics]
                has_metric_filter_error = False
                for index, metric in enumerate(metrics):
                    if (
                        isinstance(metric, dict)
                        and "filters" in metric
                        and not isinstance(metric["filters"], list)
                    ):
                        metric_errors[index] = {
                            "filters": ["Expected a list of filter objects."]
                        }
                        has_metric_filter_error = True
                if has_metric_filter_error:
                    raise serializers.ValidationError({"metrics": metric_errors})

        return super().to_internal_value(
            _canonicalize_persisted_dashboard_query_filters_for_read(data)
        )


def _dashboard_filter_to_internal(filter_item):
    config = filter_item.get("filter_config") if isinstance(filter_item, dict) else None
    if not isinstance(config, dict):
        return filter_item

    col_type = config.get("col_type") or "SYSTEM_METRIC"
    metric_type = DASHBOARD_FILTER_COL_TYPE_TO_METRIC_TYPE.get(
        col_type, "system_metric"
    )
    filter_type = config.get("filter_type") or "text"
    internal = {
        "metric_type": metric_type,
        "metric_name": filter_item.get("column_id"),
        "operator": DASHBOARD_FILTER_OP_TO_INTERNAL.get(
            config.get("filter_op"), config.get("filter_op")
        ),
        "value": config.get("filter_value"),
        "source": filter_item.get("source", "traces"),
        # The bounded dashboard lane reuses the trace list classifier, whose
        # public filter contract is this validated canonical object. Keep it
        # as data; the dashboard SQL compiler continues to use the flattened
        # fields above.
        "canonical_filter": filter_item,
    }
    if filter_item.get("property_id"):
        internal["property_id"] = filter_item["property_id"]
    if filter_item.get("output_type"):
        internal["output_type"] = filter_item["output_type"]
    if metric_type == "custom_attribute":
        internal["attribute_type"] = "number" if filter_type == "number" else "string"
    return internal


def _normalize_dashboard_query_filters(query_config):
    """Translate canonical API filters to the dashboard builders' internal shape."""
    query_config = dict(query_config)
    query_config["filters"] = [
        _dashboard_filter_to_internal(filter_item)
        for filter_item in query_config.get("filters", [])
    ]
    metrics = []
    for metric in query_config.get("metrics", []):
        metric_copy = dict(metric)
        metric_copy["filters"] = [
            _dashboard_filter_to_internal(filter_item)
            for filter_item in metric_copy.get("filters", [])
        ]
        metrics.append(metric_copy)
    query_config["metrics"] = metrics
    return query_config


def _dashboard_requires_annotation_completeness(query_config, trace_metrics) -> bool:
    if not trace_metrics:
        return False
    filters = list(query_config.get("filters") or [])
    for metric in trace_metrics:
        filters.extend(metric.get("filters") or [])
    trace_only = len(trace_metrics) == len(query_config["metrics"])
    return any(
        DashboardQueryBuilder.filter_requires_annotation_labels(
            item, trace_only=trace_only
        )
        for item in filters
    )


def _dashboard_has_other_source_annotation_filter(query_config, trace_metrics) -> bool:
    filters = list(query_config.get("filters") or [])
    for metric in trace_metrics:
        filters.extend(metric.get("filters") or [])
    return any(
        DashboardQueryBuilder.filter_is_other_source_annotation_presence(item)
        for item in filters
    )


def _bind_dashboard_annotation_completeness(
    query_config,
    workspace,
    *,
    trace_metrics,
    deadline,
    allow_metadata_read,
):
    """Bind authoritative per-project label sets into the snapshot identity."""

    if not _dashboard_requires_annotation_completeness(query_config, trace_metrics):
        return query_config

    project_ids = tuple(str(value) for value in query_config.get("project_ids") or ())
    if not project_ids:
        return {**query_config, "annotation_label_ids_by_project": {}}
    existing = query_config.get("annotation_label_ids_by_project")
    if isinstance(existing, dict):
        normalized = {
            str(project_id): sorted(
                dict.fromkeys(str(label_id) for label_id in label_ids)
            )
            for project_id, label_ids in existing.items()
        }
        if any(project_id not in normalized for project_id in project_ids):
            raise DashboardExactReadError(
                "annotation completeness metadata is incomplete"
            )
        return {**query_config, "annotation_label_ids_by_project": normalized}

    if not allow_metadata_read:
        raise DashboardExactReadError("annotation completeness metadata is unavailable")

    labels_by_project = _run_filter_value_pg_read(
        deadline,
        lambda: get_annotation_labels_by_project(
            list(project_ids),
            organization=workspace.organization,
        ),
    )
    normalized = {
        project_id: sorted(
            str(label.id) for label in labels_by_project.get(project_id, ())
        )
        for project_id in project_ids
    }
    return {**query_config, "annotation_label_ids_by_project": normalized}


class DashboardViewSet(BaseModelViewSetMixin, ModelViewSet):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    serializer_class = DashboardSerializer
    # Every list-style action here returns its own unpaginated payload, so the
    # contract must not advertise the default page/limit parameters.
    pagination_class = None
    lookup_value_regex = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"

    def get_queryset(self):
        # Dashboards always live in a workspace, so a request without one
        # sees none, and every lookup stays inside the caller's organization.
        workspace = getattr(self.request, "workspace", None)
        if workspace is None:
            return Dashboard.objects.none()
        organization = (
            getattr(self.request, "organization", None) or workspace.organization
        )
        return (
            super()
            .get_queryset()
            .filter(workspace__organization=organization)
            .select_related("created_by", "updated_by")
        )

    def get_serializer_class(self):
        if self.action == "retrieve":
            return DashboardDetailSerializer
        if self.action in ("create", "update", "partial_update"):
            return DashboardCreateUpdateSerializer
        return DashboardSerializer

    def _get_trace_query_timeout_ms(self, trace_config):
        """Return the dashboard-wide interactive/worker query ceiling."""
        return _DASHBOARD_EXACT_QUERY_TIMEOUT_MS

    @staticmethod
    def _run_metric_queries(
        builder,
        source,
        fetch_rows,
        *,
        max_workers=None,
        prepared_queries=None,
    ):
        """Build + execute each metric in parallel; return [(metric_info, rows)].

        Invalid combinations and explicit read-budget exhaustion are isolated
        to the affected metric. Programming, compiler, and transport defects
        still propagate so they cannot masquerade as valid empty charts.
        """
        work_items = (
            [(metric, None, None) for metric in builder.metrics]
            if prepared_queries is None
            else list(prepared_queries)
        )
        if not work_items:
            return []
        worker_limit = (
            _DASHBOARD_TRACE_MAX_CONCURRENT_METRICS
            if max_workers is None
            else int(max_workers)
        )
        if worker_limit < 1:
            raise ValueError("max_workers must be positive")

        def _exec_one(work_item):
            metric, prepared_sql, prepared_params = work_item
            metric_info = builder.metric_info(metric)
            metric_info["source"] = source
            try:
                if prepared_sql is None:
                    sql, params = builder.build_metric_query(metric)
                else:
                    sql, params = prepared_sql, prepared_params
                rows = fetch_rows(sql, params)
                metric_info.update(
                    {
                        "query_complete": True,
                        "query_status": "complete",
                        "query_sampled": False,
                    }
                )
                return (metric_info, rows)
            except InvalidMetricCombinationError as e:
                metric_info.update(
                    {
                        "query_complete": False,
                        "query_status": "degraded",
                        "query_error_code": "query_failed",
                        "error": str(e),
                    }
                )
                return (metric_info, [])
            except Exception as exc:
                if not is_read_budget_error(exc):
                    raise
                logger.warning(
                    "dashboard_metric_read_budget_exceeded",
                    metric_name=str(metric_info.get("name") or metric_info.get("id")),
                )
                metric_info.update(
                    {
                        "query_complete": False,
                        "query_status": "degraded",
                        "query_error_code": "read_budget_exceeded",
                        "error": "This dashboard metric exceeded its read budget.",
                    }
                )
                return (metric_info, [])

        if len(work_items) == 1:
            return [_exec_one(work_items[0])]

        with ThreadPoolExecutor(max_workers=min(len(work_items), worker_limit)) as pool:
            futures = [pool.submit(_exec_one, item) for item in work_items]
        return [f.result() for f in futures]

    @staticmethod
    def _prepare_metric_queries(builder):
        """Build each metric once before concurrent full-window execution."""

        prepared = []
        for metric in builder.metrics:
            try:
                sql, params = builder.build_metric_query(metric)
            except InvalidMetricCombinationError as exc:
                raise DashboardExactReadError(
                    "one or more dashboard metrics cannot be read exactly"
                ) from exc
            prepared.append((metric, sql, params))
        return tuple(prepared)

    def _format_merged_metric_results(self, query_config, all_metric_results):
        formatter = DatasetQueryBuilder(
            {**query_config, "metrics": query_config["metrics"]}
        )
        start_date, end_date = formatter.parse_time_range()
        from tracer.services.clickhouse.query_builders.dashboard_base import (
            _generate_time_buckets,
        )

        all_buckets = _generate_time_buckets(
            start_date, end_date, formatter.granularity
        )
        unit_map = {**METRIC_UNITS, **DATASET_METRIC_UNITS, **SIMULATION_METRIC_UNITS}
        formatted_metrics = []
        for metric_info, rows in all_metric_results:
            formatted_metrics.append(
                formatter._format_metric_result(
                    metric_info, rows, all_buckets, unit_map
                )
            )

        return {
            "metrics": formatted_metrics,
            "time_range": {
                "start": start_date.isoformat(),
                "end": end_date.isoformat(),
            },
            "granularity": formatter.granularity,
        }

    def _run_simulation_analytics_queries(self, analytics, simulation_config):
        builder = SimulationQueryBuilder(simulation_config)
        return DashboardViewSet._run_metric_queries(
            builder,
            "simulation",
            lambda sql, params: (
                analytics.execute_ch_query(
                    sql,
                    params,
                    timeout_ms=_DASHBOARD_EXACT_QUERY_TIMEOUT_MS,
                ).data
            ),
        )

    def _run_simulation_clickhouse_queries(self, ch_client, simulation_config):
        def _fetch_rows(sql, params):
            rows, column_types, _ = ch_client.execute_read(sql, params)
            col_names = [ct[0] for ct in column_types]
            return [dict(zip(col_names, row, strict=True)) for row in rows]

        builder = SimulationQueryBuilder(simulation_config)
        return DashboardViewSet._run_metric_queries(builder, "simulation", _fetch_rows)

    def _normalize_metric_sources(self, metrics):
        """Route simulation-scoped trace attributes through the trace builder.

        The metric picker can save trace attributes with ``source=simulation``
        for simulation workflow widgets. Those attributes still live on spans,
        so sending them to ``SimulationQueryBuilder`` yields empty series.
        """
        normalized = []
        for metric in metrics:
            metric_copy = dict(metric)
            if (
                metric_copy.get("source") == "simulation"
                and metric_copy.get("type") == "custom_attribute"
            ):
                metric_copy["source"] = "traces"
            normalized.append(metric_copy)
        return normalized

    @uses_db(DATABASE_FOR_DASHBOARD_LIST, feature_key="feature:dashboard_list")
    def list(self, request, *args, **kwargs):
        try:
            # Route the main list read to replica when "feature:dashboard_list"
            # is opted in. Note: DashboardSerializer.get_widget_count() does
            # an `obj.widgets.filter().count()` per row that goes through the
            # router for DashboardWidget (and likely lands on `default`).
            # That's a pre-existing N+1 we are NOT fixing here — pure-routing
            # change only. Fixing the serializer is a separate refactor.
            queryset = self.get_queryset().using(DATABASE_FOR_DASHBOARD_LIST)
            serializer = DashboardSerializer(
                queryset, many=True, context={"request": request}
            )
            return self._gm.success_response(serializer.data)
        except Exception as e:
            logger.error(f"Failed to list dashboards: {e}", exc_info=True)
            return self._gm.bad_request("Failed to list dashboards.")

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            serializer = DashboardDetailSerializer(
                instance, context={"request": request}
            )
            return self._gm.success_response(serializer.data)
        except (Http404, Dashboard.DoesNotExist):
            return self._gm.not_found("Dashboard not found.")
        except Exception as e:
            logger.error(f"Failed to retrieve dashboard: {e}", exc_info=True)
            return self._gm.bad_request("Failed to retrieve dashboard.")

    def create(self, request, *args, **kwargs):
        try:
            serializer = DashboardCreateUpdateSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            dashboard = serializer.save(
                workspace=request.workspace,
                created_by=request.user,
                updated_by=request.user,
            )
            response_serializer = DashboardDetailSerializer(
                dashboard, context={"request": request}
            )
            return self._gm.success_response(response_serializer.data)
        except Exception as e:
            logger.error(f"Failed to create dashboard: {e}", exc_info=True)
            return self._gm.bad_request("Failed to create dashboard.")

    def update(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            serializer = DashboardCreateUpdateSerializer(
                instance, data=request.data, partial=kwargs.get("partial", False)
            )
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            dashboard = serializer.save(updated_by=request.user)
            response_serializer = DashboardDetailSerializer(
                dashboard, context={"request": request}
            )
            return self._gm.success_response(response_serializer.data)
        except Http404:
            return self._gm.not_found("Dashboard not found.")
        except Exception as e:
            logger.error(f"Failed to update dashboard: {e}", exc_info=True)
            return self._gm.bad_request("Failed to update dashboard.")

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            deleted_at = timezone.now()
            DashboardWidget.objects.filter(
                dashboard=instance,
                deleted=False,
            ).update(deleted=True, deleted_at=deleted_at)
            instance.deleted = True
            instance.deleted_at = deleted_at
            instance.updated_by = request.user
            instance.save(
                update_fields=["deleted", "deleted_at", "updated_by", "updated_at"]
            )
            return self._gm.success_response("Dashboard deleted successfully.")
        except Http404:
            return self._gm.not_found("Dashboard not found.")
        except Exception as e:
            logger.error(f"Failed to delete dashboard: {e}", exc_info=True)
            return self._gm.bad_request("Failed to delete dashboard.")

    # ------------------------------------------------------------------
    # Query endpoint — routes each metric to the right builder by source
    # ------------------------------------------------------------------

    @_mcp_waits_for_values("query_dashboard_metrics")
    @bounded_dashboard_action_request(resource="dashboard_query")
    @validated_request(
        request_serializer=DashboardReadQuerySerializer,
        query_serializer=DashboardRefreshQuerySerializer,
        responses={
            200: DashboardQueryApiResponseSerializer,
            400: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"])
    def query(self, request, *args, **kwargs):
        """Execute a widget query and return chart data.

        Each metric carries a ``source`` field ("traces" or "datasets").
        Metrics are partitioned by source and dispatched to the appropriate
        query builder.  Results are merged into a single response.

        Each metric is validated against the canonical query contract before
        it reaches any query builder.
        """
        read_deadline = kwargs.pop("_dashboard_action_deadline", None)
        read_deadline = read_deadline or start_dashboard_action_deadline()
        # Route ad-hoc and saved widgets through the same cache-first executor.
        # Both try one bounded foreground read; a proven budget failure may
        # hand the same request to the deduplicated heavy-read worker.
        try:
            query_config = {
                **request.validated_data,
                "allow_sampled": False,
            }
            if getattr(request, "mcp_response", False):
                request.mcp_query_config = query_config
                invalid_name = _mcp_dashboard_query_error(
                    query_config, request.workspace
                )
                if invalid_name:
                    return self._gm.bad_request(invalid_name)
            if kwargs.get("_poll_only"):
                return DashboardWidgetViewSet()._execute_ch_query_config(
                    query_config,
                    request.workspace,
                    _read_deadline=read_deadline,
                    _poll_only=True,
                )
            return DashboardWidgetViewSet()._execute_ch_query_config(
                query_config,
                request.workspace,
                refresh=request.validated_query_data["refresh"],
                _read_deadline=read_deadline,
            )
        except DashboardActionUnavailable:
            raise
        except ReservedDashboardQueryError:
            return self._gm.bad_request(RESERVED_KEY_MESSAGE)
        except Exception as exc:
            if _dashboard_api_read_unavailable(exc):
                logger.warning(
                    "dashboard_query_read_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Dashboard data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            invalid_combination = _invalid_metric_combination_cause(exc)
            if invalid_combination is not None:
                logger.warning(
                    "dashboard_query_invalid_metric_combination",
                    error_type=type(exc).__name__,
                )
                return self._gm.bad_request(str(invalid_combination))
            logger.exception(
                "dashboard_query_execution_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Dashboard query could not be completed")

    # This POST only reads chart data, so read-only roles may run it; every
    # other dashboard write still requires workspace write access. The write check
    # reads this attribute.
    query._read_query_post = True

    # ------------------------------------------------------------------
    # Unified metrics endpoint — all sources, no workflow selector
    # ------------------------------------------------------------------

    @validated_request(
        query_serializer=DashboardMetricsCatalogQuerySerializer,
        read_post=True,
        responses={
            200: DashboardMetricsCatalogResponseSerializer,
            400: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["get", "post"], pagination_class=None)
    def metrics(self, request):
        """Return all available metrics across traces and datasets.

        Backward compat: if ``workflow`` param is provided, return only
        that source's metrics in the old grouped format.
        """
        query_params = request.validated_query_data
        workflow = query_params.get("workflow", "")
        workspace = request.workspace
        read_deadline = ReadDeadline.start(METRICS_CATALOG_TIMEOUT_MS)

        if query_params.get("cursor_mode", False):
            try:
                raw_project_ids = query_params.get("project_ids", [])
                workspace_scope = not raw_project_ids
                project_ids = resolve_property_catalog_project_scope(
                    workspace,
                    raw_project_ids,
                    include_workspace_projects=workspace_scope,
                    deadline=read_deadline,
                )
                agent_definition_id = resolve_property_catalog_agent_scope(
                    workspace,
                    str(query_params.get("agent_definition_id", "") or ""),
                    deadline=read_deadline,
                )
                scope = cursor_scope_for_request(request, project_ids=project_ids)
                scope.update(
                    agent_definition_id=agent_definition_id,
                    dataset_id="",
                    workspace_scope=workspace_scope,
                )
                page = PropertyCatalogReader(
                    catalog_database=settings.PROPERTY_CATALOG_DATABASE,
                    deadline=read_deadline,
                ).read_page(
                    scope=scope,
                    query={
                        "category": query_params.get("category", ""),
                        "source": query_params.get("source", ""),
                        "context": query_params.get("context", ""),
                        "level": query_params.get("level", ""),
                        "property_kind": "",
                        "role": query_params.get("role", ""),
                        "sources": (
                            DASHBOARD_METRIC_SOURCES
                            if query_params.get("dashboard_query")
                            else ()
                        ),
                        "per_eval_config": query_params.get("per_eval_config", False),
                        "search": query_params.get("search", ""),
                    },
                    page_size=query_params["page_size"],
                    cursor_token=query_params.get("cursor"),
                    include_counts=not query_params.get("cursor")
                    and not query_params.get("category"),
                )
            except PropertyCatalogCursorError as exc:
                return self._gm.custom_error_response(
                    status.HTTP_400_BAD_REQUEST, str(exc), code=exc.code
                )
            except ValueError as exc:
                return self._gm.bad_request(str(exc))
            except (
                PropertyCatalogUnavailable,
                DatabaseError,
                MetricsCatalogUnavailable,
                ReadDeadlineExceeded,
            ):
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Dashboard properties are temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            # Completion describes this index page, not coverage of source
            # history. Suggestions remain usable while live/backfill writes
            # arrive; exact filtering still reads the authoritative records.
            return self._gm.success_response(
                {
                    "metrics": list(page.metrics),
                    "total": None,
                    "total_is_exact": False,
                    "page_size": query_params["page_size"],
                    "has_more": page.has_more,
                    "next_cursor": page.next_cursor,
                    "query_complete": True,
                    "query_exact": False,
                    "query_status": "complete",
                    "query_provenance": "current_property_catalog",
                    **(
                        {
                            "category_counts": page.category_counts,
                            "category_counts_exact": True,
                        }
                        if page.category_counts_exact
                        else {}
                    ),
                }
            )

        # Backward compat — old clients pass workflow
        if workflow == "dataset":
            return self._metrics_dataset_legacy(request, deadline=read_deadline)

        # --- Unified: collect from all sources ---
        try:
            search = query_params.get("search", "").strip()
            category = query_params.get("category", "").strip()
            source = query_params.get("source", "").strip()
            project_ids = query_params.get("project_ids", [])
            bounded_shape_requested = any(
                key in request.query_params
                for key in ("page", "page_size", "search", "category", "source")
            ) or getattr(request, "mcp_response", False)
            common_catalog_args = {
                "project_ids_param": ",".join(project_ids),
                "agent_definition_id": str(
                    query_params.get("agent_definition_id", "") or ""
                ),
                "per_eval_config": query_params.get("per_eval_config", False),
                "include_custom_attributes": not query_params.get(
                    "exclude_custom_attributes", False
                ),
                "category": category,
                "source": source,
                "deadline": read_deadline,
            }

            # First-party callers always select this explicit bounded shape.
            # Count each ordered family, then fetch only the family slices that
            # overlap the requested page; do not assemble a workspace-wide
            # definition list merely to slice it in Python.
            if bounded_shape_requested:
                page = query_params.get("page", 1)
                page_size = query_params.get(
                    "page_size",
                    settings.DASHBOARD_METRICS_CATALOG_DEFAULT_PAGE_SIZE,
                )
                metrics, total, has_more = build_metrics_catalog_page(
                    workspace,
                    page=page,
                    page_size=page_size,
                    search=search,
                    **common_catalog_args,
                )
                return self._gm.success_response(
                    {
                        "metrics": metrics,
                        "total": total,
                        "page": page,
                        "page_size": page_size,
                        "has_more": has_more,
                    }
                )

            # Deprecated compatibility shape for clients that send no paging
            # or filtering fields. A completed catalog needs no further read.
            metrics = get_cached_metrics_catalog(
                workspace,
                **common_catalog_args,
            )
            response = self._gm.success_response({"metrics": metrics})
            response["Deprecation"] = "true"
            return response

        except (MetricsCatalogUnavailable, ReadDeadlineExceeded) as exc:
            logger.warning(
                "dashboard_metrics_catalog_unavailable",
                family=getattr(exc, "family", "deadline"),
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Dashboard properties are temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as exc:
            logger.exception(
                "fetch_metrics_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Dashboard properties could not be loaded.",
                code="server_error",
            )

    # ------------------------------------------------------------------
    # Legacy metrics endpoints (backward compat)
    # ------------------------------------------------------------------

    def _metrics_observability_legacy(self, request):
        """Return observability metrics in the old grouped format."""
        project_ids_str = request.query_params.get("project_ids", "")
        project_ids = [pid.strip() for pid in project_ids_str.split(",") if pid.strip()]

        if not project_ids:
            project_ids = list(
                Project.objects.filter(
                    workspace=request.workspace,
                ).values_list("id", flat=True)
            )
            project_ids = [str(pid) for pid in project_ids]
        else:
            valid_projects = Project.objects.filter(
                id__in=project_ids,
                workspace=request.workspace,
            )
            if valid_projects.count() != len(project_ids):
                return self._gm.bad_request("Some project_ids are invalid")

        system_metrics = [
            {
                "name": "project",
                "display_name": "Project",
                "type": "string",
                "unit": "",
            },
            {
                "name": "latency",
                "display_name": "Latency",
                "type": "number",
                "unit": "ms",
            },
            {
                "name": "error_rate",
                "display_name": "Error Rate",
                "type": "number",
                "unit": "%",
            },
            {
                "name": "tokens",
                "display_name": "Tokens",
                "type": "number",
                "unit": "tokens",
            },
            {
                "name": "input_tokens",
                "display_name": "Input Tokens",
                "type": "number",
                "unit": "tokens",
            },
            {
                "name": "output_tokens",
                "display_name": "Output Tokens",
                "type": "number",
                "unit": "tokens",
            },
            {
                "name": "time_to_first_token",
                "display_name": "Time to First Token",
                "type": "number",
                "unit": "ms",
            },
            {"name": "cost", "display_name": "Cost", "type": "number", "unit": "$"},
        ]

        eval_metrics = []
        eval_configs = CustomEvalConfig.no_workspace_objects.filter(
            project__in=project_ids
        ).values("id", "name")
        for ec in eval_configs:
            eval_metrics.append(
                {
                    "name": str(ec["id"]),
                    "display_name": ec["name"],
                    "output_type": "SCORE",
                }
            )

        annotation_metrics = []
        try:
            from tracer.models.trace_annotation import AnnotationLabel

            annotation_labels = AnnotationLabel.no_workspace_objects.filter(
                project__in=project_ids
            ).values("id", "name", "label_type")
            for al in annotation_labels:
                annotation_metrics.append(
                    {
                        "name": str(al["id"]),
                        "display_name": al["name"],
                        "output_type": al.get("label_type", "float"),
                    }
                )
        except (ImportError, Exception):
            pass

        # CH-only span attribute key inventory. PG fallback removed
        # post-migration — the attrs_* typed-Map indexes on CH are the
        # authoritative source of which keys exist for a project.
        custom_attributes = []
        # Attribute inventory is served by CH25/V2, whose configuration is
        # independent from the legacy ClickHouse feature gate.
        analytics = AnalyticsQueryService()
        for pid in project_ids:
            try:
                keys = analytics.get_span_attribute_keys_ch(pid)
            except Exception as exc:
                logger.warning(
                    "dashboard_span_attribute_discovery_failed",
                    project_id=pid,
                    error_type=type(exc).__name__,
                )
                keys = []
            for key in keys:
                key_name = key.get("key") if isinstance(key, dict) else key
                key_type = (
                    key.get("type", "string") if isinstance(key, dict) else "string"
                )
                attr = {
                    "name": key_name,
                    "display_name": key_name,
                    "type": key_type,
                }
                if attr not in custom_attributes:
                    custom_attributes.append(attr)

        return self._gm.success_response(
            {
                "system_metrics": system_metrics,
                "eval_metrics": eval_metrics,
                "annotation_metrics": annotation_metrics,
                "custom_attributes": custom_attributes,
            }
        )

    def _metrics_dataset_legacy(self, request, *, deadline):
        """Return dataset metrics in the old grouped format."""
        try:
            workspace = request.workspace
            # A request can resolve an organization without a workspace. The
            # workspace filters below then match rows with no workspace, so
            # each read also filters on the caller's organization.
            organization = getattr(request, "organization", None) or getattr(
                workspace, "organization", None
            )

            system_metrics = [
                {
                    "name": "row_count",
                    "display_name": "Row Count",
                    "type": "number",
                    "unit": "",
                },
                {
                    "name": "prompt_tokens",
                    "display_name": "Prompt Tokens",
                    "type": "number",
                    "unit": "tokens",
                },
                {
                    "name": "completion_tokens",
                    "display_name": "Completion Tokens",
                    "type": "number",
                    "unit": "tokens",
                },
                {
                    "name": "total_tokens",
                    "display_name": "Total Tokens",
                    "type": "number",
                    "unit": "tokens",
                },
                {
                    "name": "response_time",
                    "display_name": "Response Time",
                    "type": "number",
                    "unit": "ms",
                },
                {
                    "name": "cell_error_rate",
                    "display_name": "Cell Error Rate",
                    "type": "number",
                    "unit": "%",
                },
            ]

            if organization is None:
                return self._gm.success_response(
                    {
                        "system_metrics": system_metrics,
                        "eval_metrics": [],
                        "annotation_metrics": [],
                        "custom_columns": [],
                    }
                )

            from model_hub.models.develop_annotations import AnnotationsLabels
            from model_hub.models.develop_dataset import Column
            from model_hub.models.evals_metric import UserEvalMetric

            user_eval_metrics = _run_filter_value_pg_read(
                deadline,
                lambda: list(
                    UserEvalMetric.no_workspace_objects.filter(
                        dataset__organization=organization,
                        dataset__workspace=workspace,
                    )
                    .select_related("template")
                    .order_by("template__name", "template__id")
                    .values("template__id", "template__name", "template__config")
                    .distinct()
                ),
            )
            eval_metrics = []
            seen_templates = set()
            for user_eval_metric in user_eval_metrics:
                template_id = str(user_eval_metric["template__id"])
                if template_id in seen_templates:
                    continue
                seen_templates.add(template_id)
                config = user_eval_metric["template__config"] or {}
                output_type = "SCORE"
                if isinstance(config, dict):
                    configured_output_type = config.get("output_type", "").upper()
                    if configured_output_type in ("PASS_FAIL", "CHOICE", "SCORE"):
                        output_type = configured_output_type
                eval_metrics.append(
                    {
                        "name": template_id,
                        "display_name": user_eval_metric["template__name"],
                        "output_type": output_type,
                    }
                )

            labels = _run_filter_value_pg_read(
                deadline,
                lambda: list(
                    AnnotationsLabels.no_workspace_objects.filter(
                        organization=organization,
                        workspace=workspace,
                    )
                    .order_by("name", "id")
                    .values("id", "name", "type")
                ),
            )
            annotation_metrics = [
                {
                    "name": str(label["id"]),
                    "display_name": label["name"],
                    "output_type": label.get("type", "numeric"),
                }
                for label in labels
            ]

            columns = _run_filter_value_pg_read(
                deadline,
                lambda: list(
                    Column.no_workspace_objects.filter(
                        dataset__organization=organization,
                        dataset__workspace=workspace,
                        dataset__deleted=False,
                        data_type__in=["float", "integer", "boolean"],
                    )
                    .order_by("name", "id")
                    .values("id", "name", "data_type")
                    .distinct()
                ),
            )
            custom_columns = []
            seen_names = set()
            for column in columns:
                if column["name"] in seen_names:
                    continue
                seen_names.add(column["name"])
                custom_columns.append(
                    {
                        "name": str(column["id"]),
                        "display_name": column["name"],
                        "type": (
                            "number" if column["data_type"] != "boolean" else "boolean"
                        ),
                        "data_type": column["data_type"],
                    }
                )

            deadline.remaining_ms(floor_ms=1)

            return self._gm.success_response(
                {
                    "system_metrics": system_metrics,
                    "eval_metrics": eval_metrics,
                    "annotation_metrics": annotation_metrics,
                    "custom_columns": custom_columns,
                }
            )
        except (ReadDeadlineExceeded, DatabaseError) as exc:
            logger.warning(
                "legacy_dataset_metrics_unavailable",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Dashboard properties are temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as exc:
            logger.exception(
                "legacy_dataset_metrics_unavailable",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Dashboard properties are temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

    # ------------------------------------------------------------------
    # Filter values — unified with source-based routing
    # ------------------------------------------------------------------

    # Fixed lookback for all value scans — `spans` is partitioned by
    # toDate(start_time), so this is what prunes. Unbounded scans read up to
    # 70 GiB on the largest tenant and timed out on 23% of calls.
    # Settings-overridable so ops can shrink it without a deploy.
    FILTER_VALUES_DEFAULT_LOOKBACK_DAYS = 7

    @validated_request(
        query_serializer=DashboardFilterValuesQuerySerializer,
        read_post=True,
        responses={
            200: DashboardFilterValuesResponseSerializer,
            400: ApiErrorResponseSerializer,
            422: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get", "post"], pagination_class=None)
    def filter_values(self, request):
        """Return distinct values for a given metric/attribute, for filter value picker."""
        query_params = request.validated_query_data
        metric_name = query_params["metric_name"]
        metric_type = query_params["metric_type"]
        property_id = query_params.get("property_id")
        property_kind = query_params.get("_property_kind")
        source = query_params["source"]
        raw_project_ids = query_params.get("project_ids", [])
        search = query_params.get("search", "").strip()
        # Every adapter, including native dataset/simulation readers, shares
        # one request-owned wall. Starting this after metadata authorization
        # lets a slow PostgreSQL lookup consume the interaction SLA before the
        # bounded ClickHouse statement begins.
        filter_value_deadline = ReadDeadline.start(
            _FILTER_VALUES_INTERACTIVE_TIMEOUT_MS
        )

        if (
            property_id
            and property_kind in {"eval_template", "eval_config", "annotation"}
            and source != "simulation"
            # Only route identities this branch can actually resolve. Eval and
            # annotation kinds are looked up by definition primary key, but a
            # few -- `annotation:annotator`, `label_name`, `my_annotations` --
            # name a cross-label pseudo-column instead. Those filter the
            # definition table on a non-UUID primary key, which raises Django's
            # ValidationError, not a ValueError, so it escapes this block's
            # handlers as a 500 and their real readers below are never reached.
            and names_a_stored_definition(property_kind, metric_name)
        ):
            try:
                projects = resolve_property_catalog_project_scope(
                    request.workspace,
                    raw_project_ids,
                    include_workspace_projects=not raw_project_ids,
                    deadline=filter_value_deadline,
                )
                scope = cursor_scope_for_request(request, project_ids=projects)
                dataset_id = str(query_params.get("dataset_id") or "")
                scope.update(
                    workspace_scope=not raw_project_ids,
                    dataset_id=dataset_id,
                    agent_definition_id="",
                )
                if dataset_id:
                    from model_hub.models.develop_dataset import Dataset

                    allowed = _run_filter_value_pg_read(
                        filter_value_deadline,
                        lambda: Dataset.no_workspace_objects.filter(
                            id=dataset_id,
                            organization_id=request.workspace.organization_id,
                            workspace=request.workspace,
                        ).exists(),
                    )
                    if not allowed:
                        return self._gm.bad_request("dataset_id is invalid")
                definition = CurrentDefinitionSource(filter_value_deadline).resolve(
                    scope=scope,
                    property_id=property_id,
                    source=query_params.get("_definition_source", source),
                )
                values = []
                if definition is not None:
                    options = definition.details.get("choice_options")
                    if options:
                        values = list(options)
                    else:
                        values = list(
                            configured_value_options(
                                definition.details.get("choices") or ()
                            )
                        )
                values = _filter_value_options_for_search(values, search)
                return self._finite_native_filter_values_response(
                    request,
                    query_params=query_params,
                    values=values,
                    query={
                        "property_id": property_id,
                        "source": source,
                        "definition_source": query_params.get(
                            "_definition_source", source
                        ),
                        "project_ids": projects,
                        "workspace_scope": not raw_project_ids,
                        "dataset_id": dataset_id,
                    },
                )
            except ValueError as exc:
                return self._gm.bad_request(str(exc))
            except (DatabaseError, MetricsCatalogUnavailable, ReadDeadlineExceeded):
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    get_error_message("FILTER_VALUES_UNAVAILABLE"),
                    code=ApiErrorCode.SERVICE_UNAVAILABLE,
                )

        try:
            catalog_page = _read_property_catalog_value_page(
                request,
                query_params,
                deadline=filter_value_deadline,
            )
        except PropertyCatalogValueNotReady:
            # The property contract explicitly names another native value
            # adapter (or this legacy request has no stable property/page
            # identity).  This typed signal is the sole compatibility path
            # into the established source-specific readers below.
            pass
        except _PropertyCatalogValueRequestError as exc:
            return self._gm.bad_request(str(exc))
        except PropertyCatalogValueCursorError as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                str(exc),
                code=exc.code,
            )
        except ValueError as exc:
            return self._gm.bad_request(str(exc))
        except (PropertyCatalogValueUnavailable, ReadDeadlineExceeded) as exc:
            logger.warning(
                "property_catalog_value_read_unavailable",
                reason=getattr(exc, "reason", "deadline_exceeded"),
                workspace_id=str(request.workspace.id),
                property_id=property_id,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                get_error_message("FILTER_VALUES_UNAVAILABLE"),
                code=ApiErrorCode.SERVICE_UNAVAILABLE,
            )
        except Exception as exc:
            logger.exception(
                "property_catalog_value_read_failed",
                error_type=type(exc).__name__,
                workspace_id=str(request.workspace.id),
                property_id=property_id,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Filter values could not be loaded",
                code="server_error",
            )
        else:
            values = [
                {
                    "value": row.value,
                    "type": row.attribute_type,
                    "label": (
                        "true"
                        if row.value is True
                        else "false"
                        if row.value is False
                        else str(row.value)
                    ),
                }
                for row in catalog_page.values
            ]
            values = with_value_counts(
                values,
                _catalog_value_counts(query_params, values, filter_value_deadline),
            )
            # This is a successful page of observed suggestions, not a claim
            # that every historical value or current source type was indexed.
            # A page that left out a value holding a URL whose verdict was not
            # reached, or a deleted span's value not proven to have no live
            # span, reads as degraded; a value its verdict withholds is left
            # out with no mark.
            complete = catalog_page.complete is True
            return self._gm.success_response(
                {
                    "values": values,
                    "query_complete": complete,
                    "query_status": "complete" if complete else "degraded",
                    **({} if complete else {"query_error_code": "query_failed"}),
                    "query_exact": False,
                    "query_count": catalog_page.query_count,
                    "has_more": catalog_page.has_more,
                    "browse_status": (
                        "continuation" if catalog_page.has_more else "exhausted"
                    ),
                    "next_cursor": catalog_page.next_cursor,
                    "attribute_types": list(catalog_page.attribute_types),
                    "attribute_types_exact": False,
                    "query_provenance": "current_property_catalog",
                    **(
                        {"attribute_type": query_params["attribute_type"]}
                        if query_params.get("attribute_type")
                        else {}
                    ),
                }
            )

        # Route by source
        if metric_type == "custom_column" and source in {
            "datasets",
            "dataset_column",
        }:
            # Catalog entries are workspace-scoped and keep ``source=datasets``
            # for metric execution. Value discovery is a different native
            # adapter: bind the stable column UUID to its authorized dataset
            # before entering the exact per-column vocabulary reader.
            from model_hub.models.develop_dataset import Column

            dataset_id = query_params.get("dataset_id")
            if dataset_id is None:
                try:
                    dataset_id = _run_filter_value_pg_read(
                        filter_value_deadline,
                        lambda: (
                            Column.objects.filter(
                                id=metric_name,
                                dataset__workspace=request.workspace,
                                dataset__organization_id=request.workspace.organization_id,
                                dataset__deleted=False,
                                deleted=False,
                            )
                            .values_list("dataset_id", flat=True)
                            .first()
                        ),
                    )
                except ReadDeadlineExceeded:
                    return self._gm.custom_error_response(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        get_error_message("FILTER_VALUES_UNAVAILABLE"),
                        code=ApiErrorCode.SERVICE_UNAVAILABLE,
                    )
            if dataset_id is None:
                return self._gm.success_response({"values": []})
            return self._filter_values_dataset_column(
                request,
                dataset_id=str(dataset_id),
                column_id=metric_name,
                query_params=query_params,
                deadline=filter_value_deadline,
            )
        if source == "datasets":
            return self._filter_values_dataset(
                request,
                metric_name,
                metric_type,
                query_params=query_params,
                deadline=filter_value_deadline,
            )
        if source == "dataset_column":
            # Per-column suggestions for the dataset detail filter panel.
            # `metric_name` carries the column_id (UUID) in this flow so the
            # frontend can reuse the same hook wiring as traces/datasets.
            return self._filter_values_dataset_column(
                request,
                dataset_id=str(query_params.get("dataset_id") or ""),
                column_id=metric_name,
                query_params=query_params,
                deadline=filter_value_deadline,
            )
        if source == "simulation":
            return self._filter_values_simulation(
                request,
                metric_name,
                metric_type,
                query_params=query_params,
                deadline=filter_value_deadline,
            )

        # Traces source (default). A fixed explicit scope keeps the existing
        # cursor contract. Workspace and large explicit scopes resolve only one
        # authorized selector-sized batch per physical request.
        try:
            project_scope = _prepare_filter_value_project_scope(
                request,
                raw_project_ids,
                deadline=filter_value_deadline,
                cursor_token=query_params.get("cursor"),
            )
        except ReadDeadlineExceeded:
            logger.warning("filter_values_project_scope_deadline_exceeded")
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                get_error_message("FILTER_VALUES_UNAVAILABLE"),
                code=ApiErrorCode.SERVICE_UNAVAILABLE,
            )
        project_ids = list(project_scope.project_ids)

        try:
            if metric_type == "annotation_metric" and metric_name == "annotator":
                from accounts.models.user import User

                # Annotation Scores remain authoritative in PostgreSQL.  Pin
                # this read to their denormalized tracer project key: the
                # legacy CDC score table and direct-write CH25 spans are not
                # co-located and cannot be joined safely after cutover.
                page_size = query_params.get("page_size")
                cursor_token = query_params.get("cursor")
                source_reader = AnnotationLabelScoresProjectPG()
                if not project_ids and not project_scope.batched:
                    if page_size is None:
                        return self._gm.success_response({"values": []})
                    return self._gm.success_response(
                        {
                            "values": [],
                            "query_complete": True,
                            "query_status": "complete",
                            "has_more": False,
                            "browse_status": "exhausted",
                            "next_cursor": None,
                        }
                    )
                if not project_ids and page_size is None:
                    return self._gm.success_response(
                        _legacy_filter_value_scope_metadata(
                            {"values": []},
                            project_scope,
                        )
                    )
                if page_size is not None:
                    page_size = int(page_size)
                    if project_scope.batched:
                        batch_lane = "annotation_annotators"
                        batched_cursor = _batched_filter_value_cursor(
                            request,
                            project_scope,
                            deadline=filter_value_deadline,
                            cursor_token=cursor_token,
                            page_size=page_size,
                            lane=batch_lane,
                            query={
                                "metric_name": metric_name,
                                "metric_type": metric_type,
                                "source": source,
                                "search": search,
                            },
                        )
                        project_scope = batched_cursor.scope
                        project_ids = list(project_scope.project_ids)
                        cursor_state = batched_cursor.cursor_state
                        window_start = (
                            cursor_state.window_start
                            if cursor_state is not None
                            else _FILTER_VALUE_RETAINED_START
                        )
                        window_end = (
                            cursor_state.window_end
                            if cursor_state is not None
                            else datetime.now(UTC)
                        )
                        if not project_ids:
                            return self._gm.success_response(
                                _empty_batched_filter_value_payload(
                                    batched_cursor,
                                    page_size=page_size,
                                    lane=batch_lane,
                                    window_start=window_start,
                                    window_end=window_end,
                                )
                            )
                        physical_order = batched_cursor.physical_order
                        if batched_cursor.new_project_batch:
                            annotator_after = None
                        elif len(physical_order) != 1 or not isinstance(
                            physical_order[0], str
                        ):
                            raise ListCursorError(
                                "invalid_cursor",
                                "The continuation cursor is invalid.",
                            )
                        else:
                            try:
                                annotator_after = (
                                    UUID(physical_order[0])
                                    if physical_order[0]
                                    else None
                                )
                            except (TypeError, ValueError) as exc:
                                raise ListCursorError(
                                    "invalid_cursor",
                                    "The continuation cursor is invalid.",
                                ) from exc
                        seen_state, state_binding = (
                            _load_batched_filter_value_seen_state(
                                batched_cursor,
                                page_size=page_size,
                                window_start=window_start,
                                window_end=window_end,
                            )
                        )
                        physical_users, physical_has_more = _run_filter_value_pg_read(
                            filter_value_deadline,
                            lambda: source_reader.annotator_page_for_projects(
                                project_ids,
                                page_size=page_size,
                                search=search,
                                after_id=annotator_after,
                            ),
                        )
                        users = [
                            user
                            for user in physical_users
                            if not seen_state.contains(
                                _filter_value_digest(str(user["id"]))
                            )
                        ]
                        appended_digests = tuple(
                            _filter_value_digest(str(user["id"])) for user in users
                        )
                        has_more, browse_status, next_cursor = (
                            _encode_batched_filter_value_cursor(
                                batched_cursor,
                                page_size=page_size,
                                window_start=window_start,
                                window_end=window_end,
                                seen_state=seen_state,
                                state_binding=state_binding,
                                appended_digests=appended_digests,
                                lane=batch_lane,
                                physical_order=(
                                    (
                                        str(physical_users[-1]["id"])
                                        if physical_has_more and physical_users
                                        else str(annotator_after or "")
                                    ),
                                ),
                                physical_has_more=physical_has_more,
                            )
                        )
                    else:
                        cursor_scope = cursor_scope_for_request(
                            request,
                            project_ids=project_ids,
                        )
                        cursor_query = {
                            "metric_name": metric_name,
                            "metric_type": metric_type,
                            "source": source,
                            "project_ids": sorted(str(value) for value in project_ids),
                            "search": search,
                        }
                        cursor_resource = "dashboard_annotation_annotators"
                        if cursor_token:
                            cursor_state = decode_list_cursor(
                                cursor_token,
                                resource=cursor_resource,
                                scope=cursor_scope,
                                query=cursor_query,
                                page_size=page_size,
                            )
                            if len(cursor_state.order) != 1 or not isinstance(
                                cursor_state.order[0], str
                            ):
                                raise ListCursorError(
                                    "invalid_cursor",
                                    "The continuation cursor is invalid.",
                                )
                            try:
                                annotator_after = UUID(cursor_state.order[0])
                            except (TypeError, ValueError) as exc:
                                raise ListCursorError(
                                    "invalid_cursor",
                                    "The continuation cursor is invalid.",
                                ) from exc
                            window_start = cursor_state.window_start
                            window_end = cursor_state.window_end
                            seen_rows = cursor_state.seen_rows
                        else:
                            annotator_after = None
                            window_start = _FILTER_VALUE_RETAINED_START
                            window_end = datetime.now(UTC)
                            seen_rows = 0

                        users, has_more = _run_filter_value_pg_read(
                            filter_value_deadline,
                            lambda: source_reader.annotator_page_for_projects(
                                project_ids,
                                page_size=page_size,
                                search=search,
                                after_id=annotator_after,
                            ),
                        )
                else:
                    annotator_ids = _run_filter_value_pg_read(
                        filter_value_deadline,
                        lambda: source_reader.annotator_ids_for_projects(project_ids),
                    )
                    users = _run_filter_value_pg_read(
                        filter_value_deadline,
                        lambda: list(
                            User.objects.filter(id__in=annotator_ids)
                            .values("id", "name", "email")
                            .order_by("name", "email")
                        ),
                    )
                    has_more = False

                values = []
                for u in users:
                    user_id = str(u["id"])
                    name = (u.get("name") or "").strip()
                    email = (u.get("email") or "").strip()
                    label = name or email or user_id
                    option = {"value": user_id, "label": label}
                    if name:
                        option["name"] = name
                    if email:
                        option["email"] = email
                    if name and email and email != name:
                        option["description"] = email
                    values.append(option)
                if page_size is None:
                    return self._gm.success_response(
                        _legacy_filter_value_scope_metadata(
                            {
                                "values": _filter_value_options_for_search(
                                    values, search
                                ),
                            },
                            project_scope,
                        )
                    )

                if project_scope.batched:
                    return self._gm.success_response(
                        {
                            "values": values,
                            "query_complete": True,
                            "query_status": "complete",
                            "has_more": has_more,
                            "browse_status": browse_status,
                            "next_cursor": next_cursor,
                        }
                    )

                next_cursor = None
                if has_more:
                    next_cursor = encode_list_cursor(
                        resource=cursor_resource,
                        scope=cursor_scope,
                        query=cursor_query,
                        page_size=page_size,
                        window_start=window_start,
                        window_end=window_end,
                        order=(str(users[-1]["id"]),),
                        seen_rows=seen_rows + len(users),
                    )
                return self._gm.success_response(
                    {
                        "values": values,
                        "query_complete": True,
                        "query_status": "complete",
                        "has_more": has_more,
                        "browse_status": "continuation" if has_more else "exhausted",
                        "next_cursor": next_cursor,
                    }
                )

            # Filter-value reads are backed exclusively by the direct-write
            # CH25 tables.  Using the legacy service here silently targets the
            # wrong cluster in split deployments even though the SQL names the
            # same ``spans``/``end_users`` tables.
            analytics = V2AnalyticsQueryService()

            if metric_type == "system_metric":
                if not project_ids and not project_scope.batched:
                    return self._gm.success_response(
                        {
                            "values": [],
                            "query_complete": True,
                            "query_status": "complete",
                            "has_more": False,
                            "browse_status": "exhausted",
                            "next_cursor": None,
                        }
                    )
                if not project_ids and query_params.get("page_size") is None:
                    return self._gm.success_response(
                        _legacy_filter_value_scope_metadata(
                            {"values": []},
                            project_scope,
                        )
                    )
                enduser_string_cols = {
                    "user": "user_id",
                    "user_id": "user_id",
                    "user_id_type": "user_id_type",
                    "user_id_hash": "user_id_hash",
                }
                filter_value_org = recording_organization(request)
                filter_value_org_kwargs = (
                    {"organization": filter_value_org}
                    if filter_value_org is not None
                    else {}
                )

                def system_value_options(raw_values):
                    if metric_name == "session":
                        from tracer.services.attachments import session_deletion
                        from tracer.services.clickhouse.v2.trace_session_dict_reader import (
                            resolve_session_fields,
                        )

                        deleted_ids = session_deletion.deleted_survivor_ids(
                            project_ids, raw_values, deadline=filter_value_deadline
                        )
                        session_fields = resolve_session_fields(
                            raw_values,
                            project_ids=project_ids,
                            deadline=filter_value_deadline,
                        )
                        options = []
                        for value in raw_values:
                            if value in deleted_ids:
                                continue
                            fields = session_fields.get(value, {})
                            display_name = fields.get("display_name")
                            external_id = fields.get("external_session_id")
                            option = {
                                "value": value,
                                "label": str(display_name or external_id or value),
                            }
                            if display_name and external_id:
                                option["description"] = str(external_id)
                            options.append(option)
                        options, complete = gate_session_filter_options(
                            options,
                            project_ids=project_ids,
                            organization=filter_value_org,
                            deadline=filter_value_deadline,
                        )
                        if not complete:
                            raise _FilterValueRecordingGateUnavailable()
                        return options
                    if metric_name == "project":
                        name_map = dict(
                            _run_filter_value_pg_read(
                                filter_value_deadline,
                                lambda: list(
                                    Project.objects.filter(
                                        id__in=project_ids,
                                        workspace=request.workspace,
                                    ).values_list("id", "name")
                                ),
                            )
                        )
                        normalized_names = {
                            str(key): value for key, value in name_map.items()
                        }
                        return [
                            {
                                "value": value,
                                "label": normalized_names.get(value, value),
                            }
                            for value in raw_values
                        ]
                    options = [{"value": value, "label": value} for value in raw_values]
                    # Beside each value, the sessions that carried it this
                    # week (fields read straight from spans; none on failure).
                    return with_value_counts(
                        options,
                        count_system_filter_values(
                            analytics,
                            project_ids=project_ids,
                            metric_name=metric_name,
                            values=raw_values,
                            deadline=filter_value_deadline,
                        ),
                    )

                label_backed_system_metric = metric_name in {"project", "session"}

                def search_hydrated_system_options(options):
                    return (
                        _filter_value_options_for_search(options, search)
                        if label_backed_system_metric
                        else options
                    )

                # Project labels exist only in PostgreSQL and must still be
                # filtered after hydration. Session external labels live in
                # the curated CH dimension; its dedicated cursor also accepts
                # the bounded PostgreSQL display-name matches.
                storage_search = "" if metric_name == "project" else search

                page_size = query_params.get("page_size")
                cursor_token = query_params.get("cursor")
                if page_size is not None:
                    page_size = int(page_size)
                    if project_scope.batched:
                        batch_query = {
                            "metric_name": metric_name,
                            "metric_type": metric_type,
                            "source": source,
                            "search": search,
                        }
                        if metric_name == "session":
                            batch_lane = "session"
                        elif metric_name in enduser_string_cols:
                            batch_lane = "end_user"
                        else:
                            batch_lane = "span_system"
                        batched_cursor = _batched_filter_value_cursor(
                            request,
                            project_scope,
                            deadline=filter_value_deadline,
                            cursor_token=cursor_token,
                            page_size=page_size,
                            lane=batch_lane,
                            query=batch_query,
                        )
                        project_scope = batched_cursor.scope
                        project_ids = list(project_scope.project_ids)
                        cursor_state = batched_cursor.cursor_state
                        if cursor_state is not None:
                            window_start = cursor_state.window_start
                            window_end = cursor_state.window_end
                        else:
                            window_end = datetime.now(UTC)
                            window_start = _FILTER_VALUE_RETAINED_START
                            if project_ids and batch_lane == "span_system":
                                # Same retained-data floor as the fixed-scope
                                # lane: without it a workspace walk issues
                                # empty slice continuations all the way back
                                # to 1970 (~60 sequential requests), each one
                                # another chance for a transient failure.
                                window_start = (
                                    _batched_span_system_retained_window_start(
                                        project_ids,
                                        window_end=window_end,
                                        deadline=filter_value_deadline,
                                    )
                                )
                        if not project_ids:
                            return self._gm.success_response(
                                _empty_batched_filter_value_payload(
                                    batched_cursor,
                                    page_size=page_size,
                                    lane=batch_lane,
                                    window_start=window_start,
                                    window_end=window_end,
                                )
                            )
                        seen_state, state_binding = (
                            _load_batched_filter_value_seen_state(
                                batched_cursor,
                                page_size=page_size,
                                window_start=window_start,
                                window_end=window_end,
                            )
                        )

                        if (
                            metric_name in enduser_string_cols
                            or metric_name == "session"
                        ):
                            physical_order = batched_cursor.physical_order
                            if batched_cursor.new_project_batch:
                                value_after = None
                            elif len(physical_order) != 1 or not isinstance(
                                physical_order[0], str
                            ):
                                raise ListCursorError(
                                    "invalid_cursor",
                                    "The continuation cursor is invalid.",
                                )
                            else:
                                value_after = physical_order[0] or None
                            if metric_name == "session":
                                overlay_session_ids = _session_overlay_filter_value_ids(
                                    project_ids=project_ids,
                                    search=search,
                                    value_after=value_after,
                                    limit=page_size + 1,
                                    deadline=filter_value_deadline,
                                )
                                page_read = read_session_filter_value_cursor_page(
                                    analytics,
                                    project_ids=project_ids,
                                    page_size=page_size,
                                    search=search,
                                    value_after=value_after,
                                    overlay_session_ids=overlay_session_ids,
                                    deadline=filter_value_deadline,
                                )
                            else:
                                page_read = read_end_user_filter_value_cursor_page(
                                    analytics,
                                    project_ids=project_ids,
                                    source_column=enduser_string_cols[metric_name],
                                    page_size=page_size,
                                    search=search,
                                    value_after=value_after,
                                    deadline=filter_value_deadline,
                                    **filter_value_org_kwargs,
                                )
                            if not getattr(page_read, "complete", True):
                                raise _FilterValueRecordingGateUnavailable()
                            values = tuple(
                                value
                                for value in page_read.values
                                if not seen_state.contains(_filter_value_digest(value))
                            )
                            appended_digests = tuple(
                                _filter_value_digest(value) for value in values
                            )
                            has_more, browse_status, next_cursor = (
                                _encode_batched_filter_value_cursor(
                                    batched_cursor,
                                    page_size=page_size,
                                    window_start=window_start,
                                    window_end=window_end,
                                    seen_state=seen_state,
                                    state_binding=state_binding,
                                    appended_digests=appended_digests,
                                    lane=batch_lane,
                                    physical_order=(page_read.next_value_after or "",),
                                    physical_has_more=page_read.has_more,
                                )
                            )
                            return self._gm.success_response(
                                {
                                    "values": search_hydrated_system_options(
                                        system_value_options(values)
                                    ),
                                    "query_complete": True,
                                    "query_status": "complete",
                                    "has_more": has_more,
                                    "browse_status": browse_status,
                                    "next_cursor": next_cursor,
                                }
                            )

                        if metric_name not in SYSTEM_FILTER_VALUE_METRICS:
                            return self._gm.success_response(
                                {
                                    "values": [],
                                    "query_complete": True,
                                    "query_status": "complete",
                                    "has_more": False,
                                    "browse_status": "exhausted",
                                    "next_cursor": None,
                                }
                            )

                        physical_order = batched_cursor.physical_order
                        if batched_cursor.new_project_batch:
                            segment_end = window_end
                            segment_start = None
                            value_after = None
                        elif (
                            len(physical_order) == 2
                            and physical_order[0] == "span-attribute-catalog-value-v1"
                        ):
                            raise ListCursorError(
                                "cursor_expired", "Restart from the first page."
                            )
                        elif (
                            len(physical_order) != 3
                            or not isinstance(physical_order[0], datetime)
                            or (
                                physical_order[1] is not None
                                and not isinstance(physical_order[1], datetime)
                            )
                            or not isinstance(physical_order[2], str)
                        ):
                            raise ListCursorError(
                                "invalid_cursor",
                                "The continuation cursor is invalid.",
                            )
                        else:
                            segment_end = physical_order[0]
                            segment_start = physical_order[1]
                            value_after = physical_order[2] or None
                        page_read = read_span_system_filter_value_cursor_page(
                            analytics,
                            project_ids=project_ids,
                            metric_name=metric_name,
                            page_size=page_size,
                            window_start=window_start,
                            window_end=window_end,
                            search=storage_search,
                            segment_end=segment_end,
                            segment_start=segment_start,
                            value_after=value_after,
                            seen_value_digests=seen_state.digests,
                            seen_value_contains=seen_state.contains,
                            seen_value_count=seen_state.seen_count,
                            deadline=filter_value_deadline,
                            **filter_value_org_kwargs,
                        )
                        if not getattr(page_read, "complete", True):
                            raise _FilterValueRecordingGateUnavailable()
                        appended_digests = (
                            page_read.appended_value_digests
                            or page_read.seen_value_digests[len(seen_state.digests) :]
                        )
                        has_more, browse_status, next_cursor = (
                            _encode_batched_filter_value_cursor(
                                batched_cursor,
                                page_size=page_size,
                                window_start=window_start,
                                window_end=window_end,
                                seen_state=seen_state,
                                state_binding=state_binding,
                                appended_digests=appended_digests,
                                lane=batch_lane,
                                physical_order=(
                                    page_read.next_segment_end,
                                    page_read.next_segment_start,
                                    page_read.next_value_after or "",
                                ),
                                physical_has_more=page_read.has_more,
                            )
                        )
                        response = self._gm.success_response(
                            {
                                "values": search_hydrated_system_options(
                                    system_value_options(page_read.values)
                                ),
                                **page_read.metadata(),
                                "has_more": has_more,
                                "browse_status": browse_status,
                                "next_cursor": next_cursor,
                            }
                        )
                        return response

                    cursor_scope = cursor_scope_for_request(
                        request,
                        project_ids=project_ids,
                    )
                    cursor_query = {
                        "metric_name": metric_name,
                        "metric_type": metric_type,
                        "source": source,
                        "project_ids": sorted(str(value) for value in project_ids),
                        "search": search,
                    }

                    cursor_resource = "dashboard_system_filter_values"
                    if metric_name in enduser_string_cols or metric_name == "session":
                        if cursor_token:
                            cursor_state, cursor_window_mode = (
                                decode_native_list_cursor(
                                    cursor_token,
                                    resource=cursor_resource,
                                    scope=cursor_scope,
                                    query=cursor_query,
                                    page_size=page_size,
                                )
                            )

                            if (
                                len(cursor_state.order) != 1
                                or not isinstance(cursor_state.order[0], str)
                                or not cursor_state.order[0]
                            ):
                                raise ListCursorError(
                                    "invalid_cursor",
                                    "The continuation cursor is invalid.",
                                )
                            value_after = cursor_state.order[0]
                            window_start = cursor_state.window_start
                            window_end = cursor_state.window_end
                        else:
                            value_after = None
                            window_start = datetime(1970, 1, 1, tzinfo=UTC)
                            window_end = datetime.now(UTC)
                        if metric_name == "session":
                            overlay_session_ids = _session_overlay_filter_value_ids(
                                project_ids=project_ids,
                                search=search,
                                value_after=value_after,
                                limit=page_size + 1,
                                deadline=filter_value_deadline,
                            )
                            page_read = read_session_filter_value_cursor_page(
                                analytics,
                                project_ids=project_ids,
                                page_size=page_size,
                                search=search,
                                value_after=value_after,
                                overlay_session_ids=overlay_session_ids,
                                deadline=filter_value_deadline,
                            )
                        else:
                            page_read = read_end_user_filter_value_cursor_page(
                                analytics,
                                project_ids=project_ids,
                                source_column=enduser_string_cols[metric_name],
                                page_size=page_size,
                                search=search,
                                value_after=value_after,
                                deadline=filter_value_deadline,
                                **filter_value_org_kwargs,
                            )
                        if not getattr(page_read, "complete", True):
                            raise _FilterValueRecordingGateUnavailable()
                        next_cursor = None
                        if page_read.has_more:
                            next_cursor = encode_list_cursor(
                                resource=cursor_resource,
                                scope=cursor_scope,
                                query=cursor_query,
                                page_size=page_size,
                                window_start=window_start,
                                window_end=window_end,
                                order=(page_read.next_value_after,),
                                seen_rows=0,
                            )
                        return self._gm.success_response(
                            {
                                "values": search_hydrated_system_options(
                                    system_value_options(page_read.values)
                                ),
                                "query_complete": True,
                                "query_status": "complete",
                                "has_more": page_read.has_more,
                                "browse_status": page_read.browse_status,
                                "next_cursor": next_cursor,
                            }
                        )

                    if metric_name not in SYSTEM_FILTER_VALUE_METRICS:
                        return self._gm.success_response(
                            {
                                "values": [],
                                "query_complete": True,
                                "query_status": "complete",
                                "has_more": False,
                                "browse_status": "exhausted",
                                "next_cursor": None,
                            }
                        )

                    if cursor_token:
                        cursor_state, cursor_window_mode = decode_native_list_cursor(
                            cursor_token,
                            resource=cursor_resource,
                            scope=cursor_scope,
                            query=cursor_query,
                            page_size=page_size,
                        )

                        if (
                            len(cursor_state.order) == 2
                            and cursor_state.order[0]
                            == "span-attribute-catalog-value-v1"
                        ):
                            raise ListCursorError(
                                "cursor_expired", "Restart from the first page."
                            )
                        elif (
                            len(cursor_state.order) != 4
                            or not isinstance(cursor_state.order[0], datetime)
                            or not isinstance(cursor_state.order[1], datetime)
                            or not isinstance(cursor_state.order[2], str)
                            or not isinstance(cursor_state.order[3], tuple)
                        ):
                            raise ListCursorError(
                                "invalid_cursor",
                                "The continuation cursor is invalid.",
                            )
                        else:
                            segment_end = cursor_state.order[0]
                            segment_start = cursor_state.order[1]
                            value_after = cursor_state.order[2] or None
                            seen_reference = cursor_state.order[3]
                            window_start = cursor_state.window_start
                            window_end = cursor_state.window_end
                    else:
                        window_end = datetime.now(UTC)
                        # Optional metadata: bounded, shared with concurrent
                        # first pages, and epoch (lossless) when unavailable.
                        window_start = _batched_span_system_retained_window_start(
                            project_ids,
                            window_end=window_end,
                            deadline=filter_value_deadline,
                        )
                        segment_end = window_end
                        segment_start = None
                        value_after = None
                        seen_reference = ()

                    state_binding = {
                        "scope": cursor_scope,
                        "query": cursor_query,
                        "page_size": page_size,
                        "window_start": window_start,
                        "window_end": window_end,
                    }
                    seen_state = load_attribute_cursor_seen_state(
                        seen_reference,
                        resource=cursor_resource,
                        binding=state_binding,
                        validate_digest=lambda value: (
                            len(value) == 32
                            and all(char in "0123456789abcdef" for char in value)
                        ),
                    )
                    if cursor_token and (
                        cursor_state.seen_rows != seen_state.seen_count
                    ):
                        raise ListCursorError(
                            "invalid_cursor",
                            "The continuation cursor is invalid.",
                        )
                    page_read = read_span_system_filter_value_cursor_page(
                        analytics,
                        project_ids=project_ids,
                        metric_name=metric_name,
                        page_size=page_size,
                        window_start=window_start,
                        window_end=window_end,
                        search=storage_search,
                        segment_end=segment_end,
                        segment_start=segment_start,
                        value_after=value_after,
                        seen_value_digests=seen_state.digests,
                        seen_value_contains=seen_state.contains,
                        seen_value_count=seen_state.seen_count,
                        deadline=filter_value_deadline,
                        **filter_value_org_kwargs,
                    )
                    if not getattr(page_read, "complete", True):
                        raise _FilterValueRecordingGateUnavailable()
                    next_cursor = None
                    if page_read.has_more:
                        appended_digests = (
                            page_read.appended_value_digests
                            or (page_read.seen_value_digests[len(seen_state.digests) :])
                        )
                        seen_reference = persist_attribute_cursor_seen_state(
                            seen_state,
                            appended_digests,
                            resource=cursor_resource,
                            binding=state_binding,
                            validate_digest=lambda value: (
                                len(value) == 32
                                and all(char in "0123456789abcdef" for char in value)
                            ),
                        )
                        next_cursor = encode_list_cursor(
                            resource=cursor_resource,
                            scope=cursor_scope,
                            query=cursor_query,
                            page_size=page_size,
                            window_start=window_start,
                            window_end=window_end,
                            order=(
                                page_read.next_segment_end,
                                page_read.next_segment_start,
                                page_read.next_value_after or "",
                                seen_reference,
                            ),
                            seen_rows=(seen_state.seen_count + len(appended_digests)),
                        )
                    response = self._gm.success_response(
                        {
                            "values": search_hydrated_system_options(
                                system_value_options(page_read.values)
                            ),
                            **page_read.metadata(),
                            "has_more": page_read.has_more,
                            "browse_status": page_read.browse_status,
                            "next_cursor": next_cursor,
                        }
                    )
                    return response

                if metric_name in enduser_string_cols:
                    enduser_col = enduser_string_cols[metric_name]
                    try:
                        sql = (
                            f"SELECT DISTINCT toString({enduser_col}) AS val "
                            f"FROM end_users FINAL "
                            f"WHERE project_id IN %(project_ids)s "
                            f"AND is_deleted = 0 "
                            f"AND {enduser_col} IS NOT NULL "
                            f"AND toString({enduser_col}) != '' "
                            f"ORDER BY val "
                            f"LIMIT 500"
                        )
                        result = analytics.execute_ch_query(
                            sql,
                            {"project_ids": project_ids},
                            timeout_ms=filter_value_deadline.remaining_ms(
                                _FILTER_VALUES_INTERACTIVE_TIMEOUT_MS
                            ),
                        )
                        raw_enduser_values = [str(row["val"]) for row in result.data]
                    except Exception as exc:
                        if is_clickhouse_api_read_unavailable_error(exc):
                            logger.warning(
                                "filter_values_ch_query_unavailable",
                                metric_name=metric_name,
                                error_type=type(exc).__name__,
                            )
                            return self._gm.custom_error_response(
                                status.HTTP_503_SERVICE_UNAVAILABLE,
                                get_error_message("FILTER_VALUES_UNAVAILABLE"),
                                code=ApiErrorCode.SERVICE_UNAVAILABLE,
                            )
                        logger.exception(
                            "filter_values_programming_error",
                            metric_name=metric_name,
                            error_type=type(exc).__name__,
                        )
                        return self._gm.custom_error_response(
                            status.HTTP_500_INTERNAL_SERVER_ERROR,
                            "Filter values could not be loaded",
                            code="server_error",
                        )
                    gated_enduser_values, complete = gate_end_user_filter_values(
                        analytics,
                        raw_enduser_values,
                        project_ids=project_ids,
                        source_column=enduser_col,
                        organization=filter_value_org,
                        deadline=filter_value_deadline,
                    )
                    if not complete:
                        raise _FilterValueRecordingGateUnavailable()
                    values = [
                        {"value": val, "label": val} for val in gated_enduser_values
                    ]
                    return self._gm.success_response(
                        _legacy_filter_value_scope_metadata(
                            {"values": values},
                            project_scope,
                        )
                    )

                if metric_name not in SYSTEM_FILTER_VALUE_METRICS:
                    return self._gm.success_response({"values": []})

                try:
                    value_read = read_span_system_filter_values(
                        analytics,
                        project_ids=project_ids,
                        metric_name=metric_name,
                        # The legacy response has no continuation contract, so
                        # it cannot exhaustively walk raw ids and then search
                        # hydrated Project/Session labels. Preserve its bounded
                        # raw-value search instead of filtering only the first
                        # 20 unrelated ids. Cursor callers above own displayed-
                        # label search.
                        search=search,
                        limit=(
                            settings.DASHBOARD_FILTER_VALUE_SEARCH_PAGE_SIZE
                            if search
                            else _LEGACY_NATIVE_FILTER_VALUE_MAX
                        ),
                        lookback_days=int(
                            getattr(
                                settings,
                                "FILTER_VALUES_DEFAULT_LOOKBACK_DAYS",
                                self.FILTER_VALUES_DEFAULT_LOOKBACK_DAYS,
                            )
                        ),
                        deadline=filter_value_deadline,
                        **filter_value_org_kwargs,
                    )
                    values = list(value_read.values)
                except Exception as exc:
                    if is_clickhouse_api_read_unavailable_error(exc):
                        logger.warning(
                            "filter_values_ch_query_unavailable",
                            metric_name=metric_name,
                            error_type=type(exc).__name__,
                        )
                        return self._gm.custom_error_response(
                            status.HTTP_503_SERVICE_UNAVAILABLE,
                            get_error_message("FILTER_VALUES_UNAVAILABLE"),
                            code=ApiErrorCode.SERVICE_UNAVAILABLE,
                        )
                    logger.exception(
                        "filter_values_programming_error",
                        metric_name=metric_name,
                        error_type=type(exc).__name__,
                    )
                    return self._gm.custom_error_response(
                        status.HTTP_500_INTERNAL_SERVER_ERROR,
                        "Filter values could not be loaded",
                        code="server_error",
                    )

                if (
                    not value_read.query_complete
                    and value_read.query_error_code != "sample_limit"
                ):
                    raise _FilterValueRecordingGateUnavailable()

                values = system_value_options(values)
                return self._gm.success_response(
                    _legacy_filter_value_scope_metadata(
                        {"values": values, **value_read.metadata()},
                        project_scope,
                    )
                )

            elif metric_type == "eval_metric":
                # Observe exposes CustomEvalConfig ids while older dashboard
                # widgets can still carry EvalTemplate ids. Resolve either id
                # through a config attached to the already-authorized project
                # set; a guessed config/template UUID from another tenant or
                # project must not reveal its output definition or choices.
                from django.core.exceptions import ValidationError
                from django.db.models import Q

                page_size = query_params.get("page_size")
                cursor_token = query_params.get("cursor")
                finite_query = {
                    "metric_name": metric_name,
                    "metric_type": metric_type,
                    "source": source,
                    **({"property_id": property_id} if property_id else {}),
                    **(
                        {"project_scope": project_scope.cursor_identity()}
                        if project_scope.batched
                        else {
                            "project_ids": sorted(str(value) for value in project_ids)
                        }
                    ),
                }
                finite_cursor_project_ids = [] if project_scope.batched else project_ids
                batched_eval_cursor = None
                batched_eval_lane = "configured_eval_template"
                configured_window_start = _FILTER_VALUE_RETAINED_START
                configured_window_end = datetime.now(UTC)

                try:

                    def eval_config_queryset():
                        workspace = getattr(request, "workspace", None) or getattr(
                            getattr(request, "user", None), "workspace", None
                        )
                        return CustomEvalConfig.no_workspace_objects.filter(
                            project_workspace_scope_q(request),
                            eval_template_scope_q(
                                get_request_organization(request),
                                workspace,
                                prefix="eval_template__",
                            ),
                            project__deleted=False,
                            eval_template__deleted=False,
                        )

                    def read_eval_config():
                        # Resolve the one requested config/template through its
                        # project relation. This remains a constant-cardinality
                        # indexed lookup even when the logical project scope is
                        # a workspace with thousands of projects.
                        config = (
                            eval_config_queryset()
                            .filter(id=metric_name)
                            .select_related("eval_template")
                            .first()
                        )
                        if config is None:
                            return None
                        if (
                            project_scope.mode != "workspace"
                            and str(config.project_id)
                            not in project_scope.requested_project_ids
                        ):
                            return None
                        return config

                    # Canonical registry identities route deterministically.
                    # UUID lookup order is retained only for property-id-free
                    # compatibility requests and explicit legacy ``eval:``
                    # identities.
                    eval_config = None
                    if property_kind != "eval_template":
                        eval_config = _run_filter_value_pg_read(
                            filter_value_deadline,
                            read_eval_config,
                        )
                    allow_template_lookup = property_kind != "eval_config"
                    if (
                        eval_config is None
                        and allow_template_lookup
                        and project_scope.mode == "workspace"
                    ):
                        eval_config = _run_filter_value_pg_read(
                            filter_value_deadline,
                            lambda: (
                                eval_config_queryset()
                                .filter(eval_template_id=metric_name)
                                .select_related("eval_template")
                                .first()
                            ),
                        )
                    elif (
                        eval_config is None
                        and allow_template_lookup
                        and project_scope.mode == "fixed"
                    ):
                        eval_config = _run_filter_value_pg_read(
                            filter_value_deadline,
                            lambda: (
                                eval_config_queryset()
                                .filter(
                                    eval_template_id=metric_name,
                                    project_id__in=project_ids,
                                )
                                .select_related("eval_template")
                                .first()
                            ),
                        )
                    elif eval_config is None and allow_template_lookup:
                        batched_eval_cursor = _batched_filter_value_cursor(
                            request,
                            project_scope,
                            deadline=filter_value_deadline,
                            cursor_token=cursor_token,
                            page_size=int(page_size or 1),
                            lane=batched_eval_lane,
                            query={
                                "metric_name": metric_name,
                                "metric_type": metric_type,
                                "source": source,
                                **({"property_id": property_id} if property_id else {}),
                                "search": search,
                            },
                        )
                        project_scope = batched_eval_cursor.scope
                        project_ids = list(project_scope.project_ids)
                        cursor_state = batched_eval_cursor.cursor_state
                        configured_window_start = (
                            cursor_state.window_start
                            if cursor_state is not None
                            else _FILTER_VALUE_RETAINED_START
                        )
                        configured_window_end = (
                            cursor_state.window_end
                            if cursor_state is not None
                            else configured_window_end
                        )
                        if project_ids:
                            eval_config = _run_filter_value_pg_read(
                                filter_value_deadline,
                                lambda: (
                                    eval_config_queryset()
                                    .filter(
                                        eval_template_id=metric_name,
                                        project_id__in=project_ids,
                                    )
                                    .select_related("eval_template")
                                    .first()
                                ),
                            )
                except (TypeError, ValueError, ValidationError):
                    eval_config = None

                if eval_config is None:
                    if batched_eval_cursor is not None:
                        if page_size is None:
                            return self._gm.success_response(
                                _legacy_filter_value_scope_metadata(
                                    {"values": []},
                                    project_scope,
                                )
                            )
                        return self._gm.success_response(
                            _empty_batched_filter_value_payload(
                                batched_eval_cursor,
                                page_size=int(page_size),
                                lane=batched_eval_lane,
                                window_start=configured_window_start,
                                window_end=configured_window_end,
                            )
                        )
                    if page_size is None:
                        return self._gm.success_response({"values": []})
                    return self._gm.success_response(
                        _finite_filter_value_cursor_page(
                            request,
                            project_ids=finite_cursor_project_ids,
                            query=finite_query,
                            values=[],
                            search=search,
                            page_size=int(page_size),
                            cursor_token=cursor_token,
                        )
                    )

                values = _configured_eval_template_filter_values(
                    eval_config.eval_template
                )

                if page_size is not None:
                    if batched_eval_cursor is not None:
                        return self._gm.success_response(
                            _batched_configured_filter_value_page(
                                batched_eval_cursor,
                                page_size=int(page_size),
                                lane=batched_eval_lane,
                                window_start=configured_window_start,
                                window_end=configured_window_end,
                                values=values,
                                search=search,
                            )
                        )
                    return self._gm.success_response(
                        _finite_filter_value_cursor_page(
                            request,
                            project_ids=finite_cursor_project_ids,
                            query=finite_query,
                            values=values,
                            search=search,
                            page_size=int(page_size),
                            cursor_token=cursor_token,
                        )
                    )
                values = _filter_value_options_for_search(values, search)

            elif metric_type == "annotation_metric":
                # Annotation filter values are finite label configuration, not
                # a historical Score vocabulary scan.
                from django.core.exceptions import ValidationError
                from django.db.models import Q

                from model_hub.models.develop_annotations import AnnotationsLabels

                page_size = query_params.get("page_size")
                cursor_token = query_params.get("cursor")
                finite_query = {
                    "metric_name": metric_name,
                    "metric_type": metric_type,
                    "source": source,
                    **(
                        {"project_scope": project_scope.cursor_identity()}
                        if project_scope.batched
                        else {
                            "project_ids": sorted(str(value) for value in project_ids)
                        }
                    ),
                }
                finite_cursor_project_ids = [] if project_scope.batched else project_ids

                try:
                    request_organization = getattr(request, "organization", None)
                    if request_organization is None:
                        request_organization = _run_filter_value_pg_read(
                            filter_value_deadline,
                            lambda: request.workspace.organization,
                        )

                    def read_annotation_label():
                        label_queryset = AnnotationsLabels.no_workspace_objects.filter(
                            pk=metric_name,
                            organization=request_organization,
                            deleted=False,
                        ).filter(
                            Q(workspace=request.workspace) | Q(workspace__isnull=True)
                        )
                        label_queryset = label_queryset.filter(
                            Q(project__isnull=True)
                            | (
                                Q(project__deleted=False)
                                & project_workspace_scope_q(request)
                            )
                        )
                        label = label_queryset.first()
                        if (
                            label is not None
                            and label.project_id is not None
                            and project_scope.mode != "workspace"
                            and str(label.project_id)
                            not in project_scope.requested_project_ids
                        ):
                            return None
                        if (
                            label is not None
                            and label.project_id is None
                            and project_scope.mode == "fixed"
                        ):
                            # Legacy requests need the same session-aware,
                            # tenant-bound visibility as stable property IDs.
                            scope = cursor_scope_for_request(
                                request, project_ids=list(project_scope.project_ids)
                            )
                            scope["workspace_scope"] = False
                            definition = CurrentDefinitionSource(
                                filter_value_deadline
                            ).resolve(
                                scope=scope,
                                property_id=f"annotation:{label.id}",
                                source=source,
                            )
                            if definition is None:
                                return None
                        return label

                    label = _run_filter_value_pg_read(
                        filter_value_deadline,
                        read_annotation_label,
                    )
                except (TypeError, ValueError, ValidationError):
                    label = None
                except DatabaseError:
                    raise AnnotationScoreReadUnavailable(
                        "Annotation score data is temporarily unavailable"
                    ) from None
                if label is None:
                    if page_size is None:
                        return self._gm.success_response({"values": []})
                    return self._gm.success_response(
                        _finite_filter_value_cursor_page(
                            request,
                            project_ids=finite_cursor_project_ids,
                            query=finite_query,
                            values=[],
                            search=search,
                            page_size=int(page_size),
                            cursor_token=cursor_token,
                        )
                    )

                label_type = label.type
                label_settings = label.settings or {}
                batched_annotation_cursor = None
                batched_annotation_lane = "annotation_categorical_values"

                if label_type == "categorical":
                    values = list(
                        configured_value_options(label_settings.get("options", []))
                    )
                    if page_size is not None and project_scope.batched:
                        batched_annotation_cursor = _batched_filter_value_cursor(
                            request,
                            project_scope,
                            deadline=filter_value_deadline,
                            cursor_token=cursor_token,
                            page_size=int(page_size),
                            lane=batched_annotation_lane,
                            query={
                                "metric_name": metric_name,
                                "metric_type": metric_type,
                                "source": source,
                                "search": search,
                                "configured_values": values,
                            },
                        )
                        project_scope = batched_annotation_cursor.scope
                        project_ids = list(project_scope.project_ids)
                elif label_type == "star":
                    no_of_stars = label_settings.get("no_of_stars", 5)
                    values = [
                        {"value": str(i), "label": f"{i} star{'s' if i != 1 else ''}"}
                        for i in range(1, no_of_stars + 1)
                    ]
                elif label_type == "thumbs_up_down":
                    values = [
                        {"value": "thumbs_up", "label": "Thumbs Up"},
                        {"value": "thumbs_down", "label": "Thumbs Down"},
                    ]
                else:
                    # text / numeric — no predefined values
                    values = []

                if page_size is not None:
                    if (
                        label_type == "categorical"
                        and batched_annotation_cursor is not None
                    ):
                        cursor_state = batched_annotation_cursor.cursor_state
                        return self._gm.success_response(
                            _batched_configured_filter_value_page(
                                batched_annotation_cursor,
                                page_size=int(page_size),
                                lane=batched_annotation_lane,
                                window_start=(
                                    cursor_state.window_start
                                    if cursor_state is not None
                                    else _FILTER_VALUE_RETAINED_START
                                ),
                                window_end=(
                                    cursor_state.window_end
                                    if cursor_state is not None
                                    else datetime.now(UTC)
                                ),
                                values=values,
                                search=search,
                            )
                        )
                    return self._gm.success_response(
                        _finite_filter_value_cursor_page(
                            request,
                            project_ids=finite_cursor_project_ids,
                            query=finite_query,
                            values=values,
                            search=search,
                            page_size=int(page_size),
                            cursor_token=cursor_token,
                        )
                    )
                values = _filter_value_options_for_search(values, search)
                if label_type == "categorical":
                    return self._gm.success_response({"values": values})

            elif metric_type == "custom_attribute":
                # metric_name is an exact key request. It must not depend on
                # the bounded browse inventory, where any rare key can be
                # outside the sample.
                try:
                    page_size = query_params.get("page_size")
                    cursor_token = query_params.get("cursor")
                    attribute_type = query_params.get("attribute_type")
                    if not project_ids and not project_scope.batched:
                        return self._gm.success_response(
                            {
                                "values": [],
                                "query_complete": True,
                                "query_status": "complete",
                                "has_more": False,
                                "browse_status": "exhausted",
                                "next_cursor": None,
                                **(
                                    {"attribute_type": attribute_type}
                                    if attribute_type
                                    else {}
                                ),
                            }
                        )
                    if not project_ids and page_size is None:
                        return self._gm.success_response(
                            _legacy_filter_value_scope_metadata(
                                {"values": []},
                                project_scope,
                            )
                        )
                    if page_size is not None:
                        page_size = int(page_size)
                        if project_scope.batched:
                            batch_lane = "custom_attribute"

                            batched_query = {
                                "metric_name": metric_name,
                                "metric_type": metric_type,
                                "source": source,
                                "search": search,
                                "attribute_type": attribute_type,
                            }
                            batched_cursor = _batched_filter_value_cursor(
                                request,
                                project_scope,
                                deadline=filter_value_deadline,
                                cursor_token=cursor_token,
                                page_size=page_size,
                                lane=batch_lane,
                                query=batched_query,
                            )
                            project_scope = batched_cursor.scope
                            project_ids = list(project_scope.project_ids)
                            cursor_state = batched_cursor.cursor_state
                            if cursor_state is not None:
                                # Resumed bounds come only from the signed
                                # cursor, even if DEV settings change mid-walk.
                                window_start = cursor_state.window_start
                                window_end = cursor_state.window_end
                            else:
                                window_start = _FILTER_VALUE_RETAINED_START
                                window_end = datetime.now(UTC)
                            if not project_ids:
                                return self._gm.success_response(
                                    _empty_batched_filter_value_payload(
                                        batched_cursor,
                                        page_size=page_size,
                                        lane=batch_lane,
                                        window_start=window_start,
                                        window_end=window_end,
                                        extra=(
                                            {"attribute_type": attribute_type}
                                            if attribute_type
                                            else None
                                        ),
                                    )
                                )
                            physical_order = batched_cursor.physical_order
                            if batched_cursor.new_project_batch:
                                segment_end = window_end
                                before_identity = None
                                resume_identity = None
                                resume_member_offset = 0
                                segment_start = None
                            elif (
                                len(physical_order) == 2
                                and physical_order[0]
                                == "span-attribute-catalog-value-v1"
                            ):
                                raise ListCursorError(
                                    "cursor_expired", "Restart from the first page."
                                )
                            elif len(physical_order) != 5:
                                raise ListCursorError(
                                    "invalid_cursor",
                                    "The continuation cursor is invalid.",
                                )
                            else:
                                (
                                    segment_end,
                                    raw_before_identity,
                                    raw_resume_identity,
                                    resume_member_offset,
                                    segment_start,
                                ) = physical_order
                                if (
                                    not isinstance(segment_end, datetime)
                                    or not isinstance(raw_before_identity, tuple)
                                    or len(raw_before_identity) not in {0, 4}
                                    or not isinstance(raw_resume_identity, tuple)
                                    or len(raw_resume_identity) not in {0, 4}
                                    or (raw_before_identity and raw_resume_identity)
                                    or not isinstance(resume_member_offset, int)
                                    or resume_member_offset < 0
                                    or (
                                        segment_start is not None
                                        and not isinstance(segment_start, datetime)
                                    )
                                ):
                                    raise ListCursorError(
                                        "invalid_cursor",
                                        "The continuation cursor is invalid.",
                                    )
                                before_identity = raw_before_identity or None
                                resume_identity = raw_resume_identity or None
                                for identity in (
                                    before_identity,
                                    resume_identity,
                                ):
                                    if identity is not None and (
                                        not all(
                                            isinstance(value, str)
                                            for value in identity[:3]
                                        )
                                        or not isinstance(identity[3], datetime)
                                    ):
                                        raise ListCursorError(
                                            "invalid_cursor",
                                            "The continuation cursor is invalid.",
                                        )

                            seen_state, state_binding = (
                                _load_batched_filter_value_seen_state(
                                    batched_cursor,
                                    page_size=page_size,
                                    window_start=window_start,
                                    window_end=window_end,
                                )
                            )
                            selector = AttributeReadSelector(
                                typed_only=True,
                                organization=recording_organization(request),
                                json_attribute_mode="arrays",
                                wall_timeout_ms=filter_value_deadline.remaining_ms(
                                    ATTRIBUTE_PROPERTY_PICKER_WALL_TIMEOUT_MS
                                ),
                            )
                            page_read = selector.read_value_cursor_page(
                                project_ids,
                                metric_name,
                                page_size=page_size,
                                window_start=window_start,
                                window_end=window_end,
                                segment_end=segment_end,
                                segment_start=segment_start,
                                before_identity=before_identity,
                                resume_identity=resume_identity,
                                resume_member_offset=resume_member_offset,
                                seen_value_digests=seen_state.digests,
                                seen_value_contains=seen_state.contains,
                                seen_value_count=seen_state.seen_count,
                                search=search,
                                attribute_type=attribute_type,
                            )
                            if not page_read.metadata.query_complete:
                                logger.warning(
                                    "filter_value_cursor_incomplete",
                                    metric_name=metric_name,
                                    error_code=(page_read.metadata.query_error_code),
                                )
                                return self._gm.custom_error_response(
                                    status.HTTP_503_SERVICE_UNAVAILABLE,
                                    get_error_message("FILTER_VALUES_UNAVAILABLE"),
                                    code=ApiErrorCode.SERVICE_UNAVAILABLE,
                                )
                            appended_digests = (
                                page_read.appended_value_digests
                                or page_read.seen_value_digests[
                                    len(seen_state.digests) :
                                ]
                            )
                            has_more, browse_status, next_cursor = (
                                _encode_batched_filter_value_cursor(
                                    batched_cursor,
                                    page_size=page_size,
                                    window_start=window_start,
                                    window_end=window_end,
                                    seen_state=seen_state,
                                    state_binding=state_binding,
                                    appended_digests=appended_digests,
                                    lane=batch_lane,
                                    physical_order=(
                                        page_read.next_segment_end,
                                        page_read.next_before_identity or (),
                                        page_read.next_resume_identity or (),
                                        page_read.next_resume_member_offset,
                                        page_read.next_segment_start,
                                    ),
                                    physical_has_more=page_read.has_more,
                                )
                            )
                            values = [
                                {
                                    "value": row.value,
                                    "type": row.type,
                                    "label": (
                                        "true"
                                        if row.value is True
                                        else (
                                            "false"
                                            if row.value is False
                                            else str(row.value)
                                        )
                                    ),
                                }
                                for row in page_read.rows
                            ]
                            payload = {
                                "values": values,
                                **page_read.metadata.public_payload(),
                                "has_more": has_more,
                                "browse_status": browse_status,
                                "next_cursor": next_cursor,
                                **(
                                    {"attribute_type": attribute_type}
                                    if attribute_type
                                    else {}
                                ),
                            }
                            return self._gm.success_response(payload)

                        cursor_scope = cursor_scope_for_request(
                            request,
                            project_ids=project_ids,
                        )
                        cursor_query = {
                            "metric_name": metric_name,
                            "metric_type": metric_type,
                            "source": source,
                            "project_ids": sorted(str(value) for value in project_ids),
                            "search": search,
                            "attribute_type": attribute_type,
                        }

                        value_selector: AttributeReadSelector | None = None
                        if cursor_token:
                            cursor_state, cursor_window_mode = (
                                decode_native_list_cursor(
                                    cursor_token,
                                    resource="dashboard_filter_values",
                                    scope=cursor_scope,
                                    query=cursor_query,
                                    page_size=page_size,
                                )
                            )

                            if (
                                len(cursor_state.order) == 3
                                and cursor_state.order[0]
                                == "span-attribute-catalog-value-v1"
                            ):
                                raise ListCursorError(
                                    "cursor_expired", "Restart from the first page."
                                )
                            elif len(cursor_state.order) != 5:
                                raise ListCursorError(
                                    "invalid_cursor",
                                    "The continuation cursor is invalid.",
                                )
                            else:
                                (
                                    segment_end,
                                    raw_before_identity,
                                    raw_resume_identity,
                                    resume_member_offset,
                                    seen_reference,
                                ) = cursor_state.order
                                if (
                                    not isinstance(segment_end, datetime)
                                    or not isinstance(raw_before_identity, tuple)
                                    or len(raw_before_identity) not in {0, 4}
                                    or not isinstance(raw_resume_identity, tuple)
                                    or len(raw_resume_identity) not in {0, 4}
                                    or (raw_before_identity and raw_resume_identity)
                                    or not isinstance(resume_member_offset, int)
                                    or resume_member_offset < 0
                                ):
                                    raise ListCursorError(
                                        "invalid_cursor",
                                        "The continuation cursor is invalid.",
                                    )
                                before_identity = None
                                if raw_before_identity:
                                    if not all(
                                        isinstance(value, str)
                                        for value in raw_before_identity[:3]
                                    ) or not isinstance(
                                        raw_before_identity[3], datetime
                                    ):
                                        raise ListCursorError(
                                            "invalid_cursor",
                                            "The continuation cursor is invalid.",
                                        )
                                    before_identity = raw_before_identity
                                resume_identity = None
                                if raw_resume_identity:
                                    if not all(
                                        isinstance(value, str)
                                        for value in raw_resume_identity[:3]
                                    ) or not isinstance(
                                        raw_resume_identity[3], datetime
                                    ):
                                        raise ListCursorError(
                                            "invalid_cursor",
                                            "The continuation cursor is invalid.",
                                        )
                                    resume_identity = raw_resume_identity
                                window_start = cursor_state.window_start
                                window_end = cursor_state.window_end
                                segment_start = cursor_state.scan_slice_start
                                scan_slice_end = cursor_state.scan_slice_end
                                if (
                                    (segment_start is None) != (scan_slice_end is None)
                                    or scan_slice_end is not None
                                    and scan_slice_end != segment_end
                                ):
                                    raise ListCursorError(
                                        "invalid_cursor",
                                        "The continuation cursor is invalid.",
                                    )
                        else:
                            window_end = datetime.now(UTC)
                            # Optional metadata: bounded, shared with concurrent
                            # first pages, and epoch (lossless) when unavailable.
                            # The page selector below then takes the remaining wall.
                            window_start = _batched_span_system_retained_window_start(
                                project_ids,
                                window_end=window_end,
                                deadline=filter_value_deadline,
                            )
                            segment_end = window_end
                            segment_start = None
                            before_identity = None
                            resume_identity = None
                            resume_member_offset = 0
                            seen_reference = ()

                        state_binding = {
                            "scope": cursor_scope,
                            "query": cursor_query,
                            "page_size": page_size,
                            "window_start": window_start,
                            "window_end": window_end,
                        }
                        seen_state = load_attribute_cursor_seen_state(
                            seen_reference,
                            resource="dashboard_filter_values",
                            binding=state_binding,
                            validate_digest=lambda value: (
                                len(value) == 32
                                and all(char in "0123456789abcdef" for char in value)
                            ),
                        )
                        if cursor_token and (
                            cursor_state.seen_rows != seen_state.seen_count
                        ):
                            raise ListCursorError(
                                "invalid_cursor",
                                "The continuation cursor is invalid.",
                            )

                        # Cursor decode and server-held seen-state lookup are
                        # part of the same public four-second wall.  A resumed
                        # page must capture the *remaining* duration only after
                        # those phases finish; otherwise read_value_cursor_page
                        # would start the earlier duration anew and outlive the
                        # interaction contract.
                        if value_selector is None:
                            value_selector = AttributeReadSelector(
                                typed_only=True,
                                organization=recording_organization(request),
                                json_attribute_mode="arrays",
                                wall_timeout_ms=filter_value_deadline.remaining_ms(
                                    ATTRIBUTE_PROPERTY_PICKER_WALL_TIMEOUT_MS
                                ),
                            )
                        page_read = value_selector.read_value_cursor_page(
                            project_ids,
                            metric_name,
                            page_size=page_size,
                            window_start=window_start,
                            window_end=window_end,
                            segment_end=segment_end,
                            segment_start=segment_start,
                            before_identity=before_identity,
                            resume_identity=resume_identity,
                            resume_member_offset=resume_member_offset,
                            seen_value_digests=seen_state.digests,
                            seen_value_contains=seen_state.contains,
                            seen_value_count=seen_state.seen_count,
                            search=search,
                            attribute_type=attribute_type,
                            continue_operation=not bool(cursor_token),
                        )
                        if not page_read.metadata.query_complete:
                            logger.warning(
                                "filter_value_cursor_incomplete",
                                metric_name=metric_name,
                                error_code=page_read.metadata.query_error_code,
                            )
                            return self._gm.custom_error_response(
                                status.HTTP_503_SERVICE_UNAVAILABLE,
                                get_error_message("FILTER_VALUES_UNAVAILABLE"),
                                code=ApiErrorCode.SERVICE_UNAVAILABLE,
                            )
                        values = [
                            {
                                "value": row.value,
                                "type": row.type,
                                "label": (
                                    "true"
                                    if row.value is True
                                    else (
                                        "false"
                                        if row.value is False
                                        else str(row.value)
                                    )
                                ),
                            }
                            for row in page_read.rows
                        ]
                        next_cursor = None
                        if page_read.has_more:
                            appended_digests = (
                                page_read.appended_value_digests
                                or (
                                    page_read.seen_value_digests[
                                        len(seen_state.digests) :
                                    ]
                                )
                            )
                            seen_reference = persist_attribute_cursor_seen_state(
                                seen_state,
                                appended_digests,
                                resource="dashboard_filter_values",
                                binding=state_binding,
                                validate_digest=lambda value: (
                                    len(value) == 32
                                    and all(
                                        char in "0123456789abcdef" for char in value
                                    )
                                ),
                            )
                            next_cursor = encode_list_cursor(
                                resource="dashboard_filter_values",
                                scope=cursor_scope,
                                query=cursor_query,
                                page_size=page_size,
                                window_start=window_start,
                                window_end=window_end,
                                order=(
                                    page_read.next_segment_end,
                                    page_read.next_before_identity or (),
                                    page_read.next_resume_identity or (),
                                    page_read.next_resume_member_offset,
                                    seen_reference,
                                ),
                                seen_rows=(
                                    seen_state.seen_count + len(appended_digests)
                                ),
                                scan_slice_start=page_read.next_segment_start,
                                scan_slice_end=(
                                    page_read.next_segment_end
                                    if page_read.next_segment_start is not None
                                    else None
                                ),
                            )
                        payload = {
                            "values": values,
                            **page_read.metadata.public_payload(),
                            "has_more": page_read.has_more,
                            "browse_status": page_read.browse_status,
                            "next_cursor": next_cursor,
                            **(
                                {"attribute_type": attribute_type}
                                if attribute_type
                                else {}
                            ),
                        }
                        return self._gm.success_response(payload)

                    selector = AttributeReadSelector(
                        typed_only=True,
                        organization=recording_organization(request),
                        json_attribute_mode="arrays",
                        now=datetime.now(UTC),
                        wall_timeout_ms=filter_value_deadline.remaining_ms(
                            ATTRIBUTE_PROPERTY_PICKER_WALL_TIMEOUT_MS
                        ),
                    )
                    read = selector.read_values(
                        project_ids,
                        metric_name,
                        search=search,
                        max_values=20 if search else 500,
                    )
                    values = [
                        {
                            "value": row.value,
                            "type": row.type,
                            "label": (
                                "true"
                                if row.value is True
                                else "false"
                                if row.value is False
                                else str(row.value)
                            ),
                        }
                        for row in read.rows
                    ]
                    metadata = read.metadata.public_payload()
                    if not read.metadata.query_complete:
                        if read.metadata.query_error_code == "sample_limit":
                            # The bounded selector completed its finite sample,
                            # but cannot claim a complete distribution (or
                            # global absence). Publish both non-empty and empty
                            # samples with explicit coverage metadata. Every
                            # resource/timeout/partial replay remains a
                            # retryable error instead of an empty 200 response.
                            metadata["query_status"] = "sampled"
                        else:
                            logger.warning(
                                "filter_values_custom_attribute_incomplete",
                                metric_name=metric_name,
                                error_code=read.metadata.query_error_code,
                            )
                            return self._gm.custom_error_response(
                                status.HTTP_503_SERVICE_UNAVAILABLE,
                                get_error_message("FILTER_VALUES_UNAVAILABLE"),
                                code=ApiErrorCode.SERVICE_UNAVAILABLE,
                            )
                    payload = _legacy_filter_value_scope_metadata(
                        {
                            "values": values,
                            **metadata,
                        },
                        project_scope,
                    )
                    return self._gm.success_response(payload)
                except AttributeCursorStateError as exc:
                    if exc.code == "cursor_state_unavailable":
                        return self._gm.custom_error_response(
                            status.HTTP_503_SERVICE_UNAVAILABLE,
                            str(exc),
                            code="service_unavailable",
                        )
                    return self._gm.custom_error_response(
                        status.HTTP_400_BAD_REQUEST,
                        str(exc),
                        code=exc.code,
                    )
                except ListCursorError as exc:
                    return self._gm.custom_error_response(
                        status.HTTP_400_BAD_REQUEST,
                        str(exc),
                        code=exc.code,
                    )
                except ReservedAttributeKey:
                    return self._gm.bad_request(RESERVED_KEY_MESSAGE)
                except InvalidAttributeKey:
                    return self._gm.bad_request("Invalid attribute key")
                except Exception as exc:
                    if is_attribute_api_read_unavailable_error(exc):
                        logger.warning(
                            "filter_values_ch_query_unavailable",
                            metric_name=metric_name,
                            error_type=type(exc).__name__,
                        )
                        return self._gm.custom_error_response(
                            status.HTTP_503_SERVICE_UNAVAILABLE,
                            get_error_message("FILTER_VALUES_UNAVAILABLE"),
                            code=ApiErrorCode.SERVICE_UNAVAILABLE,
                        )
                    logger.exception(
                        "filter_values_programming_error",
                        metric_name=metric_name,
                        error_type=type(exc).__name__,
                    )
                    return self._gm.custom_error_response(
                        status.HTTP_500_INTERNAL_SERVER_ERROR,
                        "Filter values could not be loaded",
                        code="server_error",
                    )
            else:
                values = []

            return self._gm.success_response({"values": values})
        except _FilterValueRecordingGateUnavailable:
            logger.warning("filter_values_recording_gate_unavailable")
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                get_error_message("FILTER_VALUES_UNAVAILABLE"),
                code=ApiErrorCode.SERVICE_UNAVAILABLE,
            )
        except AnnotationScoreReadUnavailable:
            logger.warning("fetch_annotation_filter_values_unavailable")
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                get_error_message("FILTER_VALUES_UNAVAILABLE"),
                code=ApiErrorCode.SERVICE_UNAVAILABLE,
            )
        except AttributeCursorStateError as exc:
            if exc.code == "cursor_state_unavailable":
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    str(exc),
                    code=ApiErrorCode.SERVICE_UNAVAILABLE,
                )
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                str(exc),
                code=exc.code,
            )
        except ListCursorError as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                str(exc),
                code=exc.code,
            )
        except Exception as exc:
            if is_clickhouse_api_read_unavailable_error(exc):
                logger.warning(
                    "fetch_filter_values_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    get_error_message("FILTER_VALUES_UNAVAILABLE"),
                    code=ApiErrorCode.SERVICE_UNAVAILABLE,
                )
            logger.exception(
                "fetch_filter_values_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Filter values could not be loaded",
                code="server_error",
            )

    def _finite_native_filter_values_response(
        self,
        request,
        *,
        query_params,
        values,
        query,
    ):
        """Publish an exact finite vocabulary or refuse an oversized one.

        Each native continuation recomputes one bounded, deterministically
        ordered vocabulary and binds its digest to
        the signed cursor. A changing source invalidates the cursor instead of
        mixing snapshots, and an inventory over the hard cap is never exposed
        as sampled success.
        """

        page_size = query_params.get("page_size")
        max_values = (
            _FINITE_NATIVE_FILTER_VALUE_MAX
            if page_size is not None
            else _LEGACY_NATIVE_FILTER_VALUE_MAX
        )
        if len(values) > max_values:
            return self._gm.custom_error_response(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                get_error_message("FILTER_VALUE_INVENTORY_TOO_BROAD"),
                code=ApiErrorCode.FILTER_VALUE_INVENTORY_TOO_BROAD,
            )
        if page_size is None:
            return self._gm.success_response(
                {
                    "values": values,
                    "query_complete": True,
                    "query_status": "complete",
                    "has_more": False,
                    "browse_status": "exhausted",
                    "next_cursor": None,
                }
            )

        try:
            payload = _finite_filter_value_cursor_page(
                request,
                project_ids=[],
                query=query,
                values=values,
                search=query_params.get("search", ""),
                page_size=int(page_size),
                cursor_token=query_params.get("cursor"),
                content_identity={
                    "digest": _filter_value_content_digest(values),
                    "count": len(values),
                },
            )
        except ListCursorError as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                str(exc),
                code=exc.code,
            )
        return self._gm.success_response(payload)

    def _filter_values_dataset(
        self,
        request,
        metric_name,
        metric_type,
        *,
        query_params,
        deadline,
    ):
        """Return an exact finite value page for a dataset system property."""
        try:
            col_expr = (
                DATASET_FILTER_COLUMNS.get(metric_name)
                if metric_type == "system_metric"
                else None
            )
            if not col_expr:
                return self._gm.bad_request(
                    "Unsupported dataset filter-value property."
                )
            search = query_params.get("search", "")
            max_values = (
                _FINITE_NATIVE_FILTER_VALUE_MAX
                if query_params.get("page_size") is not None
                else _LEGACY_NATIVE_FILTER_VALUE_MAX
            )
            result_limit = max_values + 1

            if metric_name in DATASET_METADATA_METRICS:
                values = [
                    {"value": value, "label": value}
                    for value in read_dataset_metadata_values(
                        request.workspace,
                        metric_name,
                        search=search,
                        max_values=max_values,
                        max_bytes=_FINITE_NATIVE_FILTER_VALUE_MAX_RESULT_BYTES,
                        deadline=deadline,
                        wall_ms=_FILTER_VALUES_INTERACTIVE_TIMEOUT_MS,
                    )
                ]
            else:
                # Cell status is per-cell data that no PostgreSQL index
                # answers for a whole workspace; it still reads the mirror.
                if not is_clickhouse_enabled():
                    return self._gm.custom_error_response(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        get_error_message("FILTER_VALUES_UNAVAILABLE"),
                        code=ApiErrorCode.SERVICE_UNAVAILABLE,
                    )
                sql = (
                    f"SELECT DISTINCT {col_expr} AS val "
                    f"FROM model_hub_cell AS c FINAL "
                    f"WHERE c._peerdb_is_deleted = 0 "
                    f"AND c.dataset_id IN ("
                    f"SELECT id FROM model_hub_dataset FINAL "
                    f"WHERE _peerdb_is_deleted = 0 "
                    f"AND deleted = 0 "
                    f"AND workspace_id = toUUID(%(workspace_id)s)"
                    f") "
                    f"AND {col_expr} != '' "
                    f"AND (%(search)s = '' OR "
                    f"positionCaseInsensitiveUTF8(toString({col_expr}), "
                    f"%(search)s) > 0) "
                    f"ORDER BY val "
                    f"LIMIT %(result_limit)s"
                )
                result = AnalyticsQueryService().execute_ch_query(
                    sql,
                    {
                        "workspace_id": str(request.workspace.id),
                        "search": search,
                        "result_limit": result_limit,
                    },
                    timeout_ms=deadline.remaining_ms(
                        _FILTER_VALUES_INTERACTIVE_TIMEOUT_MS
                    ),
                    settings={
                        "max_result_rows": result_limit,
                        "max_result_bytes": (
                            _FINITE_NATIVE_FILTER_VALUE_MAX_RESULT_BYTES
                        ),
                        "result_overflow_mode": "throw",
                    },
                )
                values = [
                    {"value": row["val"], "label": str(row["val"])}
                    for row in result.data
                ]

            return self._finite_native_filter_values_response(
                request,
                query_params=query_params,
                values=values,
                query={
                    "source": "datasets",
                    "metric_name": metric_name,
                    "metric_type": metric_type,
                },
            )
        except DatasetValuesTooBroad:
            return self._gm.custom_error_response(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                get_error_message("FILTER_VALUE_INVENTORY_TOO_BROAD"),
                code=ApiErrorCode.FILTER_VALUE_INVENTORY_TOO_BROAD,
            )
        except UNAVAILABLE_READ_ERRORS as exc:
            logger.warning(
                "fetch_dataset_filter_values_unavailable",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                get_error_message("FILTER_VALUES_UNAVAILABLE"),
                code=ApiErrorCode.SERVICE_UNAVAILABLE,
            )
        except Exception as exc:
            if is_clickhouse_api_read_unavailable_error(exc):
                logger.warning(
                    "fetch_dataset_filter_values_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    get_error_message("FILTER_VALUES_UNAVAILABLE"),
                    code=ApiErrorCode.SERVICE_UNAVAILABLE,
                )
            logger.exception(
                "fetch_dataset_filter_values_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Filter values could not be loaded",
                code="server_error",
            )

    def _filter_values_dataset_column(
        self,
        request,
        dataset_id,
        column_id,
        *,
        query_params,
        deadline,
    ):
        """Return distinct non-empty cell values for a single (dataset, column).

        Powers the dataset detail filter panel's value dropdown and the
        dataset AI-filter smart-mode value grounding. For `array` / `json`
        columns we parse each cell's JSON and emit the individual elements
        (leaf strings for dicts) so the suggestion set is element-level
        rather than raw serialized blobs.
        """
        import json
        import uuid as _uuid

        from model_hub.models.develop_dataset import Column

        # --- Input validation --------------------------------------------
        if not dataset_id or not column_id:
            return self._gm.bad_request(
                "dataset_id and metric_name (column_id) are required"
            )
        try:
            _uuid.UUID(str(dataset_id))
            _uuid.UUID(str(column_id))
        except ValueError:
            return self._gm.bad_request("dataset_id / column_id must be UUIDs")

        # --- Ownership check via PG (cheap, definitive) ------------------
        try:
            column = _run_filter_value_pg_read(
                deadline,
                lambda: Column.objects.select_related("dataset").get(
                    id=column_id,
                    dataset_id=dataset_id,
                    dataset__workspace=request.workspace,
                    dataset__organization_id=request.workspace.organization_id,
                    dataset__deleted=False,
                    deleted=False,
                ),
            )
        except Column.DoesNotExist:
            return self._gm.success_response({"values": []})
        except ReadDeadlineExceeded:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                get_error_message("FILTER_VALUES_UNAVAILABLE"),
                code=ApiErrorCode.SERVICE_UNAVAILABLE,
            )

        search = query_params.get("search", "")
        evaluation_choices = column.data_type == "array" and column.source in (
            "evaluation",
            "experiment_evaluation",
            "optimisation_evaluation",
        )
        max_values = (
            _FINITE_NATIVE_FILTER_VALUE_MAX
            if query_params.get("page_size") is not None
            else _LEGACY_NATIVE_FILTER_VALUE_MAX
        )
        # Choice search must run on decoded labels, not escaped storage.
        # Same-cell metadata disambiguates literal '[west]' from a list.
        # Read a bounded complete inventory or refuse it; never sample.
        read = read_choice_column_values if evaluation_choices else read_column_values
        try:
            raw = read(
                dataset_id,
                column_id,
                search=search,
                max_values=max_values,
                max_bytes=_FINITE_NATIVE_FILTER_VALUE_MAX_RESULT_BYTES,
                deadline=deadline,
                wall_ms=_FILTER_VALUES_INTERACTIVE_TIMEOUT_MS,
            )
        except DatasetValuesTooBroad:
            return self._gm.custom_error_response(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                get_error_message("FILTER_VALUE_INVENTORY_TOO_BROAD"),
                code=ApiErrorCode.FILTER_VALUE_INVENTORY_TOO_BROAD,
            )
        except UNAVAILABLE_READ_ERRORS as exc:
            logger.warning(
                "dataset_column_filter_values_query_unavailable",
                dataset_id=str(dataset_id),
                column_id=str(column_id),
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                get_error_message("FILTER_VALUES_UNAVAILABLE"),
                code=ApiErrorCode.SERVICE_UNAVAILABLE,
            )
        except Exception as exc:
            logger.exception(
                "dataset_column_filter_values_query_failed",
                dataset_id=str(dataset_id),
                column_id=str(column_id),
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Filter values could not be loaded",
                code="server_error",
            )

        # Flatten list / dict cells to their elements so the dropdown
        # suggests "English" instead of '["English","French"]'. Fall back
        # to the raw serialized string when parse fails or the structure
        # has nothing enumerable.
        def _choice_labels(serialized, choice_modes):
            if type(choice_modes) is not int or choice_modes not in (1, 2, 3):
                raise InvalidChoiceCell("Invalid evaluation choice interpretation")
            labels = evaluation_choice_labels(serialized) if choice_modes & 1 else []
            if choice_modes & 2:
                labels += evaluation_choice_labels(serialized, literal=True)
            return labels

        def _expand(serialized):
            if column.data_type not in ("array", "json"):
                return [serialized]
            try:
                parsed = json.loads(serialized)
            except (ValueError, TypeError):
                return [serialized]
            if isinstance(parsed, list):
                out = []
                for elem in parsed:
                    if isinstance(elem, (str, int, float, bool)):
                        s = str(elem).strip()
                        if s:
                            out.append(s)
                    elif isinstance(elem, dict):
                        for v in elem.values():
                            if isinstance(v, (str, int, float)):
                                s = str(v).strip()
                                if s:
                                    out.append(s)
                return out or [serialized]
            if isinstance(parsed, dict):
                out = []
                for v in parsed.values():
                    if isinstance(v, (str, int, float)):
                        s = str(v).strip()
                        if s:
                            out.append(s)
                return out or [serialized]
            return [serialized]

        seen = set()
        values = []
        choice_needle = search.strip().casefold()
        try:
            for row in raw:
                deadline.remaining_ms(_FILTER_VALUES_INTERACTIVE_TIMEOUT_MS)
                for v in _choice_labels(*row) if evaluation_choices else _expand(row):
                    # Choice options use the decoded string as both value and
                    # label. Apply the picker match before counting distinct
                    # labels; the raw read and per-cell decoder stay bounded.
                    if evaluation_choices and choice_needle not in v.casefold():
                        continue
                    if v not in seen:
                        seen.add(v)
                        values.append(v)
                    if len(values) > max_values:
                        return self._gm.custom_error_response(
                            status.HTTP_422_UNPROCESSABLE_ENTITY,
                            get_error_message("FILTER_VALUE_INVENTORY_TOO_BROAD"),
                            code=ApiErrorCode.FILTER_VALUE_INVENTORY_TOO_BROAD,
                        )
        except (ReadDeadlineExceeded, InvalidChoiceCell):
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                get_error_message("FILTER_VALUES_UNAVAILABLE"),
                code=ApiErrorCode.SERVICE_UNAVAILABLE,
            )
        values.sort(key=lambda s: s.lower())
        options = [{"value": v, "label": v} for v in values]
        return self._finite_native_filter_values_response(
            request,
            query_params=query_params,
            values=options,
            query={
                "source": "dataset_column",
                "metric_name": str(column_id),
                "metric_type": "custom_column",
                "dataset_id": str(dataset_id),
                "attribute_type": column.data_type,
            },
        )

    def _filter_values_simulation(
        self,
        request,
        metric_name,
        metric_type,
        *,
        query_params,
        deadline,
    ):
        """Return an exact finite value page for a simulation property."""
        try:
            if metric_type == "eval_metric":
                from simulate.models import AgentDefinition, SimulateEvalConfig
                from simulate.services.voice_binding import workspace_scope_q

                property_kind = query_params.get("_property_kind")

                def eval_config_queryset():
                    return SimulateEvalConfig.all_objects.filter(
                        eval_template_scope_q(
                            request.workspace.organization_id,
                            request.workspace,
                            prefix="eval_template__",
                        ),
                        run_test__organization_id=request.workspace.organization_id,
                        run_test__workspace=request.workspace,
                        run_test__deleted=False,
                        run_test__agent_definition_id__isnull=False,
                        run_test__agent_definition__organization_id=request.workspace.organization_id,
                        run_test__agent_definition_id__in=AgentDefinition.no_workspace_objects.filter(
                            workspace_scope_q(
                                request.workspace, request.workspace.organization_id
                            )
                        ).values("id"),
                        run_test__agent_definition__deleted=False,
                        eval_template__deleted=False,
                        deleted=False,
                    ).select_related("eval_template")

                def read_eval_config():
                    queryset = eval_config_queryset()
                    if property_kind == "eval_template":
                        return queryset.filter(eval_template_id=metric_name).first()
                    config = queryset.filter(id=metric_name).first()
                    if config is None and property_kind is None:
                        # Compatibility for saved widgets created before stable
                        # registry ids distinguished config and template ids.
                        config = queryset.filter(eval_template_id=metric_name).first()
                    return config

                eval_config = _run_filter_value_pg_read(deadline, read_eval_config)
                values = (
                    _configured_eval_template_filter_values(eval_config.eval_template)
                    if eval_config is not None
                    else []
                )
                if query_params.get("page_size") is None:
                    values = _filter_value_options_for_search(
                        values,
                        query_params.get("search", ""),
                    )
                return self._finite_native_filter_values_response(
                    request,
                    query_params=query_params,
                    values=values,
                    query={
                        "source": "simulation",
                        "metric_name": metric_name,
                        "metric_type": metric_type,
                        **(
                            {"property_id": query_params["property_id"]}
                            if query_params.get("property_id")
                            else {}
                        ),
                    },
                )

            if not is_clickhouse_enabled():
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    get_error_message("FILTER_VALUES_UNAVAILABLE"),
                    code=ApiErrorCode.SERVICE_UNAVAILABLE,
                )

            analytics = AnalyticsQueryService()
            workspace_id = str(request.workspace.id)
            search = query_params.get("search", "")
            result_limit = (
                _FINITE_NATIVE_FILTER_VALUE_MAX
                if query_params.get("page_size") is not None
                else _LEGACY_NATIVE_FILTER_VALUE_MAX
            ) + 1

            if metric_type == "system_metric":
                col_expr = SIMULATION_FILTER_COLUMNS.get(metric_name)
                if not col_expr:
                    return self._gm.bad_request(
                        "Unsupported simulation filter-value property."
                    )

                sql = (
                    f"SELECT DISTINCT {col_expr} AS val "
                    f"FROM simulate_call_execution AS c FINAL "
                    f"WHERE c._peerdb_is_deleted = 0 "
                    f"AND c.deleted = 0 "
                    f"AND dictGetOrDefault('simulate_scenario_dict', 'workspace_id', "
                    f"c.scenario_id, NULL) = toUUID(%(workspace_id)s) "
                    f"AND {self._simulation_filter_value_presence_expr(metric_name, col_expr)} "
                    f"AND (%(search)s = '' OR "
                    f"positionCaseInsensitiveUTF8(toString({col_expr}), "
                    f"%(search)s) > 0) "
                    f"ORDER BY val "
                    f"LIMIT %(result_limit)s"
                )
                result = analytics.execute_ch_query(
                    sql,
                    {
                        "workspace_id": workspace_id,
                        "search": search,
                        "result_limit": result_limit,
                    },
                    timeout_ms=deadline.remaining_ms(
                        _FILTER_VALUES_INTERACTIVE_TIMEOUT_MS
                    ),
                    settings={
                        "max_result_rows": result_limit,
                        "max_result_bytes": (
                            _FINITE_NATIVE_FILTER_VALUE_MAX_RESULT_BYTES
                        ),
                        "result_overflow_mode": "throw",
                    },
                )
                values = [
                    {"value": row["val"], "label": str(row["val"])}
                    for row in result.data
                ]
            else:
                return self._gm.bad_request(
                    "Unsupported simulation filter-value property."
                )

            return self._finite_native_filter_values_response(
                request,
                query_params=query_params,
                values=values,
                query={
                    "source": "simulation",
                    "metric_name": metric_name,
                    "metric_type": metric_type,
                },
            )
        except ReadDeadlineExceeded:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                get_error_message("FILTER_VALUES_UNAVAILABLE"),
                code=ApiErrorCode.SERVICE_UNAVAILABLE,
            )
        except Exception as exc:
            if is_clickhouse_api_read_unavailable_error(exc):
                logger.warning(
                    "fetch_simulation_filter_values_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    get_error_message("FILTER_VALUES_UNAVAILABLE"),
                    code=ApiErrorCode.SERVICE_UNAVAILABLE,
                )
            logger.exception(
                "fetch_simulation_filter_values_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Filter values could not be loaded",
                code="server_error",
            )

    def _simulation_filter_value_presence_expr(self, metric_name, col_expr):
        if metric_name in _STRING_DIMENSION_METRICS:
            return f"{col_expr} IS NOT NULL AND {col_expr} != ''"
        return f"{col_expr} IS NOT NULL"

    @action(detail=False, methods=["get"], url_path="simulation-agents")
    def simulation_agents(self, request):
        """Return simulation agents with their observability project links."""
        from simulate.models.agent_definition import AgentDefinition
        from simulate.services.voice_binding import workspace_scope_q

        # Without a workspace the filter below would match rows with no
        # workspace in any organization, so return an empty list instead.
        if getattr(request, "workspace", None) is None:
            return self._gm.success_response({"agents": []})

        agents = AgentDefinition.no_workspace_objects.filter(
            workspace_scope_q(request.workspace, request.workspace.organization_id),
            organization=request.organization,
            deleted=False,
        ).select_related(
            "observability_provider",
            "observability_provider__project",
        )

        result = []
        for a in agents:
            obs_project_id = None
            obs_project_name = None
            if hasattr(a, "observability_provider") and a.observability_provider:
                try:
                    project = a.observability_provider.project
                    if project:
                        obs_project_id = str(project.id)
                        obs_project_name = project.name
                except Exception:
                    pass

            result.append(
                {
                    "id": str(a.id),
                    "name": a.agent_name,
                    "agent_type": a.agent_type,
                    "observability_project_id": obs_project_id,
                    "observability_project_name": obs_project_name,
                }
            )

        return self._gm.success_response({"agents": result})

    @validated_request(
        responses={
            200: DashboardResolveWorkspaceResponseSerializer,
            404: ApiErrorResponseSerializer,
        },
    )
    @action(detail=True, methods=["get"], url_path="resolve-workspace")
    def resolve_workspace(self, request, pk=None):
        """Return the workspace that owns this dashboard, if the user has access.

        Used by the frontend when a dashboard 404s in the current workspace
        so it can auto-switch to the correct workspace instead of showing
        "Dashboard not found".
        """
        # A request that authentication marked as having no workspace seat in
        # the organization reads no workspace rows, so it cannot learn which
        # workspace owns a dashboard either.
        if has_no_workspace_access(request):
            return self._gm.not_found("Dashboard not found")

        try:
            dashboard = Dashboard.no_workspace_objects.select_related(
                "workspace",
            ).get(pk=pk, deleted=False)
        except Dashboard.DoesNotExist:
            return self._gm.not_found("Dashboard not found")

        workspace = dashboard.workspace

        # A dashboard can outlive its workspace's active state; switching the
        # user into a deleted or inactive workspace would strand them there.
        if workspace.deleted or not workspace.is_active:
            return self._gm.not_found("Dashboard not found")

        # Verify the requesting user belongs to the same organization.
        # A user in org A should not be able to probe dashboards in org B.
        # Fall back to the user's own organization when the request-scoped
        # attribute is missing so the boundary is always enforced.
        from accounts.utils import get_request_organization

        org = getattr(request, "organization", None) or get_request_organization(
            request
        )
        # Fail closed: without a resolved organization there is no boundary to
        # check against, so answer not-found rather than skip the check.
        if org is None or workspace.organization_id != org.id:
            return self._gm.not_found("Dashboard not found")

        # Check if user has access to this workspace (membership or global role).
        from accounts.models.workspace import WorkspaceMembership

        has_access = WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace,
            user=request.user,
            is_active=True,
        ).exists()

        if not has_access:
            # An organization-wide role (Owner/Admin) reaches every workspace
            # of the organization without a workspace seat.
            from accounts.utils import resolve_org_role
            from tfc.constants.roles import RolePermissions

            org_role = resolve_org_role(request.user, workspace.organization)
            has_access = bool(
                org_role and org_role in RolePermissions.GLOBAL_ACCESS_ROLES
            )

        if not has_access:
            return self._gm.not_found("Dashboard not found")

        return self._gm.success_response(
            {
                "workspace_id": str(workspace.id),
                "workspace_name": workspace.display_name or workspace.name,
            }
        )

    @validated_request(
        responses={
            200: DashboardExportResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
        },
    )
    @action(detail=True, methods=["get"], url_path="export")
    def export(self, request, pk=None):
        """Export a workspace dashboard and its widgets as versioned JSON."""
        try:
            instance = self.get_object()
        except Http404:
            return self._gm.not_found("Dashboard not found.")

        from tracer.sql_workbench.service import live_sql_widget_presentation

        widgets = list(
            instance.widgets.filter(deleted=False).order_by("position", "created_at")
        )
        shown = live_sql_widget_presentation(widgets)
        exported_widgets = [
            {
                "name": shown[str(widget.id)][0],
                "description": widget.description,
                "position": widget.position,
                "width": widget.width,
                "height": widget.height,
                "query_config": stored_dashboard_query_for_read(
                    deepcopy(widget.query_config or {})
                ),
                "chart_config": deepcopy(shown[str(widget.id)][1] or {}),
            }
            for widget in widgets
        ]
        payload = {
            "schema_version": DASHBOARD_EXPORT_SCHEMA_VERSION,
            "exported_at": timezone.now().isoformat(),
            "dashboard": {
                "name": instance.name,
                "description": instance.description,
                "widgets": exported_widgets,
            },
        }
        return self._gm.success_response(payload)

    @validated_request(
        request_serializer=DashboardExportPayloadSerializer,
        responses={
            201: DashboardDetailResponseSerializer,
            400: ApiErrorResponseSerializer,
            403: ApiErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"], url_path="import")
    def import_dashboard(self, request):
        """Import a versioned dashboard JSON definition into the active workspace."""
        workspace = getattr(request, "workspace", None)
        if workspace is None or has_no_workspace_access(request):
            return self._gm.forbidden_response(
                "An active workspace is required to import a dashboard."
            )

        dashboard_data = request.validated_data["dashboard"]
        widgets_data = dashboard_data.get("widgets", [])

        with transaction.atomic():
            dashboard = Dashboard.objects.create(
                workspace=workspace,
                name=dashboard_data["name"],
                description=dashboard_data.get("description", ""),
                created_by=request.user,
                updated_by=request.user,
            )
            if widgets_data:
                DashboardWidget.objects.bulk_create(
                    [
                        DashboardWidget(
                            dashboard=dashboard,
                            name=widget_data["name"],
                            description=widget_data.get("description", ""),
                            position=widget_data.get("position", index),
                            width=widget_data.get("width", 12),
                            height=widget_data.get("height", 4),
                            query_config=deepcopy(widget_data.get("query_config", {})),
                            chart_config=deepcopy(widget_data.get("chart_config", {})),
                            created_by=request.user,
                        )
                        for index, widget_data in enumerate(widgets_data)
                    ]
                )

        response_serializer = DashboardDetailSerializer(
            dashboard, context={"request": request}
        )
        return self._gm.success_response(
            response_serializer.data, status=status.HTTP_201_CREATED
        )


class DashboardWidgetViewSet(BaseModelViewSetMixin, ModelViewSet):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    serializer_class = DashboardWidgetSerializer

    def get_queryset(self):
        dashboard_id = self.kwargs.get("dashboard_pk") or self.kwargs.get(
            "dashboard_id"
        )
        return DashboardWidget.objects.filter(
            dashboard_id=dashboard_id,
            dashboard__workspace=self.request.workspace,
            dashboard__deleted=False,
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if getattr(self, "action", None) == "list" and not getattr(
            self, "swagger_fake_view", False
        ):
            from tracer.sql_workbench.service import live_sql_widget_presentation

            widgets = list(self.get_queryset().select_related("dashboard__workspace"))
            context["sql_widgets"] = live_sql_widget_presentation(widgets)
        return context

    def _get_trace_query_timeout_ms(self, trace_config):
        return DashboardViewSet._get_trace_query_timeout_ms(self, trace_config)

    def _run_simulation_clickhouse_queries(self, ch_client, simulation_config):
        return DashboardViewSet._run_simulation_clickhouse_queries(
            self, ch_client, simulation_config
        )

    def _normalize_metric_sources(self, metrics):
        return DashboardViewSet._normalize_metric_sources(self, metrics)

    def create(self, request, *args, **kwargs):
        try:
            dashboard_id = self.kwargs.get("dashboard_pk") or self.kwargs.get(
                "dashboard_id"
            )
            dashboard = Dashboard.objects.get(
                id=dashboard_id,
                workspace=request.workspace,
            )

            serializer = DashboardWidgetSerializer(
                data=request.data, context={"request": request}
            )
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            if getattr(request, "mcp_response", False):
                invalid_name = _mcp_dashboard_query_error(
                    serializer.validated_data["query_config"], request.workspace
                )
                if invalid_name:
                    return self._gm.bad_request(invalid_name)

            widget = serializer.save(
                dashboard=dashboard,
                created_by=request.user,
            )
            dashboard.updated_by = request.user
            dashboard.save(update_fields=["updated_by", "updated_at"])

            response_serializer = DashboardWidgetSerializer(widget)
            return self._gm.success_response(response_serializer.data)
        except Dashboard.DoesNotExist:
            return self._gm.not_found("Dashboard not found.")
        except Exception as e:
            logger.error(f"Failed to create widget: {e}", exc_info=True)
            return self._gm.bad_request("Failed to create widget.")

    def update(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            serializer = DashboardWidgetSerializer(
                instance,
                data=request.data,
                partial=kwargs.get("partial", False),
                context={"request": request},
            )
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            if (
                getattr(request, "mcp_response", False)
                and "query_config" in serializer.validated_data
            ):
                invalid_name = _mcp_dashboard_query_error(
                    serializer.validated_data["query_config"], request.workspace
                )
                if invalid_name:
                    return self._gm.bad_request(invalid_name)

            widget = serializer.save()
            instance.dashboard.updated_by = request.user
            instance.dashboard.save(update_fields=["updated_by", "updated_at"])

            response_serializer = DashboardWidgetSerializer(widget)
            return self._gm.success_response(response_serializer.data)
        except Http404:
            return self._gm.not_found("Widget not found.")
        except Exception as e:
            logger.error(f"Failed to update widget: {e}", exc_info=True)
            return self._gm.bad_request("Failed to update widget.")

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            dashboard = instance.dashboard
            instance.delete()
            dashboard.updated_by = request.user
            dashboard.save(update_fields=["updated_by", "updated_at"])
            return self._gm.success_response("Widget deleted successfully.")
        except Http404:
            return self._gm.not_found("Widget not found.")
        except Exception as e:
            logger.error(f"Failed to delete widget: {e}", exc_info=True)
            return self._gm.bad_request("Failed to delete widget.")

    @action(detail=False, methods=["post"], url_path="reorder")
    def reorder(self, request, *args, **kwargs):
        """Batch update widget positions."""
        try:
            dashboard_id = self.kwargs.get("dashboard_pk") or self.kwargs.get(
                "dashboard_id"
            )
            order = request.data.get("order", [])
            if not isinstance(order, list):
                return self._gm.bad_request("order must be a list of widget IDs.")

            expected_raw = request.data.get("expected_updated_at")
            expected_dt = None
            if expected_raw is not None and expected_raw != "":
                expected_dt = parse_datetime(str(expected_raw))
                if expected_dt is None:
                    return self._gm.bad_request(
                        "Invalid expected_updated_at timestamp."
                    )
                if timezone.is_naive(expected_dt):
                    expected_dt = timezone.make_aware(expected_dt, UTC)

            with transaction.atomic():
                dashboard = Dashboard.objects.select_for_update().get(
                    id=dashboard_id, workspace=request.workspace
                )
                if expected_dt is not None and dashboard.updated_at != expected_dt:
                    return self._gm.custom_error_response(
                        status.HTTP_409_CONFLICT,
                        "Dashboard layout was updated elsewhere. "
                        "Reloading latest layout.",
                    )

                widgets = DashboardWidget.objects.filter(
                    dashboard=dashboard, deleted=False
                )
                widget_map = {str(w.id): w for w in widgets}

                updates = []
                update_fields = {"position"}
                for idx, item in enumerate(order):
                    # Support both plain IDs and {id, width} objects
                    if isinstance(item, dict):
                        widget_id = item.get("id")
                        width = item.get("width")
                    else:
                        widget_id = item
                        width = None
                    widget = widget_map.get(str(widget_id))
                    if widget:
                        widget.position = idx
                        if width is not None:
                            widget.width = max(1, min(12, int(width)))
                            update_fields.add("width")
                        updates.append(widget)

                if updates:
                    DashboardWidget.objects.bulk_update(updates, list(update_fields))
                    dashboard.updated_by = request.user
                    dashboard.save(update_fields=["updated_by", "updated_at"])

            return self._gm.success_response("Widgets reordered.")
        except Dashboard.DoesNotExist:
            return self._gm.not_found("Dashboard not found.")
        except Exception as e:
            logger.error(f"Failed to reorder widgets: {e}", exc_info=True)
            return self._gm.bad_request("Failed to reorder widgets.")

    @action(detail=True, methods=["post"], url_path="duplicate")
    def duplicate_widget(self, request, *args, **kwargs):
        """Duplicate a widget."""
        try:
            instance = self.get_object()
            with transaction.atomic():
                DashboardWidget.objects.filter(
                    dashboard=instance.dashboard,
                    deleted=False,
                    position__gt=instance.position,
                ).update(position=F("position") + 1)
                max_len = DashboardWidget._meta.get_field("name").max_length or 255
                suffix = " (Copy)"
                new_widget = DashboardWidget.objects.create(
                    dashboard=instance.dashboard,
                    name=f"{instance.name[: max_len - len(suffix)]}{suffix}",
                    description=instance.description,
                    position=instance.position + 1,
                    width=instance.width,
                    height=instance.height,
                    query_config=instance.query_config,
                    chart_config=instance.chart_config,
                    created_by=request.user,
                )
                instance.dashboard.updated_by = request.user
                instance.dashboard.save(update_fields=["updated_by", "updated_at"])
            return self._gm.success_response(DashboardWidgetSerializer(new_widget).data)
        except Http404:
            return self._gm.not_found("Widget not found.")
        except Exception as e:
            logger.error(f"Failed to duplicate widget: {e}", exc_info=True)
            return self._gm.bad_request("Failed to duplicate widget.")

    def _execute_ch_query_config(
        self,
        query_config,
        workspace,
        *,
        refresh=False,
        _exact_worker=False,
        cache_identity_override=None,
        _read_deadline=None,
        _poll_only=False,
    ):
        """Execute a query_config; every result, cached or fresh, leaves here."""
        response = self._execute_ch_query_config_inner(
            query_config,
            workspace,
            refresh=refresh,
            _exact_worker=_exact_worker,
            cache_identity_override=cache_identity_override,
            _read_deadline=_read_deadline,
            _poll_only=_poll_only,
        )
        data = getattr(response, "data", None)
        if isinstance(data, dict) and "result" in data:
            data["result"] = with_series_shown(data["result"])
        return response

    def _execute_ch_query_config_inner(
        self,
        query_config,
        workspace,
        *,
        refresh=False,
        _exact_worker=False,
        cache_identity_override=None,
        _read_deadline=None,
        _poll_only=False,
    ):
        """Execute a query_config against ClickHouse and return formatted results.

        Routes each metric to the appropriate builder based on source.
        ``_poll_only`` reports on a background read and never starts a read.
        """
        statement_timeout_ms = (
            settings.GRAPH_BACKGROUND_WALL_MS
            if _exact_worker
            else _DASHBOARD_EXACT_QUERY_TIMEOUT_MS
        )
        read_deadline = _read_deadline or ReadDeadline.start(statement_timeout_ms)
        read_query_config = _canonicalize_persisted_dashboard_query_filters_for_read(
            query_config
        )
        if isinstance(read_query_config, dict):
            # Internal read state may return through the exact worker or the
            # validated ad-hoc endpoint; the read serializer derives it again.
            read_query_config.pop("legacy_annotation_compatibility", None)
        frozen_dataset_ids = serializers.empty
        frozen_annotation_label_ids_by_project = serializers.empty
        if _exact_worker and cache_identity_override is not None:
            # ``dataset_ids`` is internal cache-identity state, not part of the
            # public query contract. Remove it for strict public-shape
            # validation, then restore it before scope reauthorization.
            read_query_config = dict(read_query_config)
            frozen_dataset_ids = read_query_config.pop("dataset_ids", serializers.empty)
            frozen_annotation_label_ids_by_project = read_query_config.pop(
                "annotation_label_ids_by_project", serializers.empty
            )
        serializer = DashboardReadQuerySerializer(data=read_query_config)
        if not serializer.is_valid():
            logger.warning(
                "dashboard_widget_query_config_invalid",
                invalid_fields=sorted(serializer.errors),
            )
            return self._gm.bad_request("Dashboard query configuration is invalid.")
        query_config = _normalize_dashboard_query_filters(serializer.validated_data)
        if frozen_dataset_ids is not serializers.empty:
            query_config["dataset_ids"] = frozen_dataset_ids
        if frozen_annotation_label_ids_by_project is not serializers.empty:
            query_config["annotation_label_ids_by_project"] = (
                frozen_annotation_label_ids_by_project
            )
        query_config["allow_sampled"] = False

        # Ahead of every snapshot read and refresh schedule, on the legacy and
        # v2 builder routes alike: a snapshot cached before these keys were
        # refused must not be served back for them.
        try:
            _refuse_reserved_dashboard_query(query_config)
        except ReservedDashboardQueryError:
            return self._gm.bad_request(RESERVED_KEY_MESSAGE)

        if all(
            metric.get("source") == "derived_metrics"
            for metric in query_config["metrics"]
        ):
            from tracer.services.derived_metrics.integrations import dashboard_result

            return self._gm.success_response(dashboard_result(query_config, workspace))

        # Replay validates the original selections; only execution uses routed sources.
        execution_metrics = self._normalize_metric_sources(query_config["metrics"])
        indices_by_source: dict[str, list[int]] = {}
        for index, metric in enumerate(execution_metrics):
            source = metric["source"]
            if source in ("both", "all"):
                source = "traces"
            indices_by_source.setdefault(source, []).append(index)

        def _metrics_for(source):
            return [execution_metrics[i] for i in indices_by_source.get(source, ())]

        trace_metrics = _metrics_for("traces")
        dataset_metrics = _metrics_for("datasets")
        simulation_metrics = _metrics_for("simulation")

        try:
            query_config = _materialize_dashboard_query_scope(
                query_config,
                workspace,
                trace_metrics=trace_metrics,
                dataset_metrics=dataset_metrics,
                expand_empty_scopes=not (
                    _exact_worker and cache_identity_override is not None
                ),
            )
        except DashboardQueryScopeError as exc:
            return self._gm.bad_request(str(exc))

        if query_config.get("group_by"):
            from tracer.services.dashboard_group_by import bind_dashboard_group_by

            try:
                query_config = bind_dashboard_group_by(
                    query_config,
                    organization_id=str(workspace.organization_id),
                    workspace_id=str(workspace.id),
                    deadline=read_deadline,
                )
            except ValueError as exc:
                return self._gm.bad_request(str(exc))
            except PropertyCatalogUnavailable:
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Group-by attribute catalog is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )

        try:
            query_config = _bind_dashboard_annotation_completeness(
                query_config,
                workspace,
                trace_metrics=trace_metrics,
                deadline=read_deadline,
                allow_metadata_read=not _exact_worker,
            )
        except (AnnotationScoreReadUnavailable, DatabaseError, ReadDeadlineExceeded):
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Dashboard annotation metadata is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )

        cache_identity = (
            deepcopy(cache_identity_override)
            if cache_identity_override is not None
            else {
                "organization_id": str(workspace.organization_id),
                "workspace_id": str(workspace.id),
                "query_config": deepcopy(query_config),
            }
        )
        request_time_range = query_config.get("time_range") or {}
        # A worker that predates ``time_range.timezone`` refuses a zoned
        # identity; until every worker accepts it, the job and its snapshot
        # carry the viewer's whole local day as concrete bounds instead.
        zoned_ready = (
            "timezone" not in request_time_range
            or settings.DASHBOARD_ZONED_REFRESH_WORKERS_READY
        )
        if cache_identity_override is None and not zoned_ready:
            day_start, day_end = calendar_preset_day(
                request_time_range["preset"],
                request_time_range["timezone"],
                datetime.now(UTC),
            )
            cache_identity["query_config"]["time_range"] = {
                "custom_start": day_start.isoformat(),
                "custom_end": day_end.isoformat(),
            }
        if trace_metrics:
            # Do not reuse the previous uncollapsed physical-window results.
            # The worker receives this same identity; no cache TTL is relaxed.
            # v3: eval breakdown labels join on the eval row's recorded
            # project and trace id, so v2 snapshots are not served.
            # v4: Month on windows over 90 days is no longer coarsened to
            # weekly buckets, so v3 snapshots are not served.
            # v5: series carry the whole-window aggregate_value and group-by
            # series rank with Other last, so v4 snapshots are not served.
            cache_identity["trace_snapshot_semantics"] = (
                "physical-latest-complete-series-v5"
            )

        semantics = eval_snapshot_semantics(query_config)
        if semantics is not None:
            cache_identity["eval_snapshot_semantics"] = semantics

        namespace = "dashboard-query"
        if any(
            "group" in item["canonical_filter"]
            for selection in (query_config, *query_config["metrics"])
            for item in selection["filters"]
        ):
            # Only workers that retain row-correlation groups may publish here.
            namespace = GROUPED_FILTER_DASHBOARD_NAMESPACE
        elif len(indices_by_source) > 1:
            # Mixed-source snapshots require workers that preserve selection order.
            namespace = ORDERED_DASHBOARD_NAMESPACE
        elif query_config.get("workflow") == "dataset" and any(
            not dataset_metric_filter_applies(item, dataset_workflow=True)
            for metric in dataset_metrics
            for item in metric["filters"]
        ):
            # Only a worker that honors per-metric sources may publish this result.
            namespace = SOURCE_SCOPED_DASHBOARD_NAMESPACE
        elif trace_metrics and _dashboard_has_other_source_annotation_filter(
            query_config, trace_metrics
        ):
            # A trace read leaves this filter out and freezes no labels. Only a
            # worker that checks the filter's source may publish the result.
            namespace = SOURCE_SCOPED_DASHBOARD_NAMESPACE
        query_config = {**query_config, "metrics": execution_metrics}

        def _schedule_heavy_dashboard_read():
            payload = _read_public_dashboard_query(
                query_config,
                cache_identity=cache_identity,
                namespace=namespace,
                refresh=True,
                deadline=read_deadline,
                try_rollup=False,
            )
            return self._gm.success_response(payload)

        if not _exact_worker:
            # Read cache/refresh state without creating work. This lets browser
            # polling reuse a completed heavy result or observe one in-flight
            # worker instead of repeating the same 30-second foreground scan.
            try:
                cached = _read_dashboard_snapshot(
                    query_config,
                    cache_identity,
                    namespace=namespace,
                    refresh=False,
                    schedule_on_miss=False,
                    # A poll of a queued read makes one claim attempt; an
                    # explicit Refresh claims below with ``refresh=True``.
                    follow_admission_queue=not refresh,
                )
            except Exception:
                logger.warning("dashboard_snapshot_probe_failed", exc_info=True)
                cached = None
            if _dashboard_snapshot_is_renderable(cached):
                if not refresh or cached.get("query_refreshing") is True:
                    return self._gm.success_response(
                        _decorate_dashboard_exact_payload(cached)
                    )
            elif _dashboard_refresh_is_running(cached):
                return self._gm.success_response(cached)
            if _poll_only:
                return self._gm.success_response(
                    _pending_dashboard_payload(query_config)
                    if cached is None  # the state could not be read
                    else _dashboard_degraded_payload(
                        query_config,
                        error_code="read_budget_exceeded",
                        refresh_state=cached,
                    )
                )

            # Independently refreshed rollups cannot establish latest physical
            # span state. Exact trace reads must not fall back to those values.
            rollup_payload = (
                None
                if trace_metrics
                else _read_dashboard_rollup_fast_path(
                    query_config,
                    deadline=read_deadline,
                )
            )
            if _dashboard_snapshot_is_renderable(rollup_payload):
                return self._gm.success_response(rollup_payload)
            # Until workers accept a zoned identity, a light refresh reads inline.
            if refresh and zoned_ready and exact_refresh_workers_ready(namespace):
                return _schedule_heavy_dashboard_read()

        # One HTTP request (or explicit background refresh) owns one wall
        # budget. Every metric statement, including later executor waves and
        # later data sources, receives only the time still left on this same
        # deadline. This prevents N metrics or trace/dataset/simulation
        # sequencing from multiplying the configured interactive ceiling.
        # Freeze one concrete wall-clock window before any builder prepares its
        # metric SQL. Preset windows must not drift by microseconds across
        # concurrent source queries or later response formatting.
        window_builder = DatasetQueryBuilder(query_config)
        window_start, window_end = window_builder.parse_time_range()
        query_config = {
            **query_config,
            "time_range": {
                "custom_start": window_start.isoformat(),
                "custom_end": window_end.isoformat(),
            },
        }
        if trace_metrics:
            query_config["granularity"] = long_window_interval(
                query_config.get("granularity", "day"), window_start, window_end
            )
        if query_config.get("query_mode") != DISTRIBUTION_QUERY_MODE:
            bounded = _dashboard_bounded_granularity(
                query_config.get("granularity", "day"), window_start, window_end
            )
            if bounded is None:
                return self._gm.bad_request(
                    "time_range is too long for any granularity."
                )
            query_config["granularity"] = bounded

        ch_client = None
        legacy_analytics = None
        results_by_index: dict[int, tuple[dict, list[dict]]] = {}

        def _store_results(source, results):
            for index, result in zip(indices_by_source[source], results, strict=True):
                results_by_index[index] = result

        # One decision picks the trace-only formatter, which alone reads the
        # whole-window rows; the trace statements add them only for it.
        trace_only_format = (
            bool(trace_metrics)
            and not dataset_metrics
            and not simulation_metrics
            and query_config.get("query_mode") != DISTRIBUTION_QUERY_MODE
        )
        trace_analytics = None
        trace_builder = None
        trace_prepared = ()
        trace_query_groups = ()
        trace_density_scope_key = None
        trace_candidate_estimates = {}
        dataset_builder = None
        dataset_prepared = ()
        simulation_builder = None
        simulation_prepared = ()
        if trace_metrics:
            trace_config = {
                **query_config,
                "metrics": trace_metrics,
                # Disable the independently refreshed attribute rollup. The
                # public CH25 path resolves the latest physical span state.
                "require_versioned_snapshot": True,
            }
            project_ids = trace_config.get("project_ids", [])
            # Reuse the exact same scope helper as cache-key materialization.
            # Default workspaces deliberately include legacy workspace-null
            # projects; strict ``workspace=`` equality rejected those already
            # authorized IDs before ClickHouse could run.
            valid_count = (
                _project_queryset_for_dashboard_scope(workspace)
                .filter(id__in=project_ids)
                .count()
            )
            if valid_count != len(project_ids):
                return self._gm.bad_request(
                    "Some project_ids are invalid or not in this workspace"
                )
            trace_config["project_ids"] = [str(pid) for pid in project_ids]
            query_config["project_ids"] = trace_config["project_ids"]
            trace_density_scope_key = density_scope_key(trace_config["project_ids"])
            trace_config["organization_id"] = str(workspace.organization_id)
            trace_config["workspace_id"] = str(workspace.id)
            trace_analytics = V2AnalyticsQueryService(
                read_timeout_ceiling_ms=(
                    statement_timeout_ms if _exact_worker else None
                )
            )
            trace_builder = DashboardQueryBuilderV2(trace_config)
            trace_builder._latest_state_spans_required = True
            trace_builder.include_period_aggregate = trace_only_format
            if project_ids:
                trace_prepared = DashboardViewSet._prepare_metric_queries(trace_builder)
                trace_query_groups = trace_builder.group_prepared_metric_queries(
                    trace_prepared
                )
            else:
                _store_results(
                    "traces", _complete_empty_metric_results(trace_builder, "traces")
                )

        if dataset_metrics:
            ds_config = {
                **query_config,
                "metrics": dataset_metrics,
                # ``dataset_ids`` is the concrete, PG-authorized scope. A
                # strict ClickHouse workspace predicate would silently drop
                # legacy workspace-null datasets that belong to a default
                # workspace's canonical scope.
                "workspace_id": "",
                "exact_snapshot_dimensions": True,
            }
            dataset_builder = DatasetQueryBuilder(ds_config)
            if query_config.get("dataset_ids"):
                dataset_prepared = DashboardViewSet._prepare_metric_queries(
                    dataset_builder
                )
            else:
                _store_results(
                    "datasets",
                    _complete_empty_metric_results(dataset_builder, "datasets"),
                )

        if simulation_metrics:
            sim_config = {
                **query_config,
                "metrics": simulation_metrics,
                "workspace_id": str(workspace.id),
                "exact_snapshot_dimensions": True,
            }
            simulation_builder = SimulationQueryBuilder(sim_config)
            simulation_prepared = DashboardViewSet._prepare_metric_queries(
                simulation_builder
            )

        read_settings = dict(_DASHBOARD_TRACE_READ_SETTINGS)
        if dataset_prepared or simulation_prepared:
            ch_client = get_clickhouse_client()
            legacy_analytics = AnalyticsQueryService(
                ch_client=ch_client,
                read_timeout_ceiling_ms=(
                    statement_timeout_ms if _exact_worker else None
                ),
            )

        trace_breakdowns_gated = False
        if trace_prepared:
            # Cost the read before the statement, on BOTH lanes. The probe
            # reads part metadata only; charging its time to the same deadline
            # keeps one request on one wall budget. The worker probes too, not
            # to route - it is already the lane a heavy read was handed to -
            # but so that its completed statement teaches the scope its bytes
            # per estimated row. On the highest-volume tenant no filtered
            # widget beyond a week completes inline, so a scope whose density
            # only ever learned from inline completions never learned at all,
            # and every request on it spent the interactive wall before the
            # identical statement ran here.
            trace_candidate_estimates = probe_candidate_estimates(
                [
                    (
                        (trace_prepared[indices[0]][1], trace_prepared[indices[0]][2])
                        if plan is None
                        else (plan.sql, plan.params)
                    )
                    for indices, plan in trace_query_groups
                ],
                analytics=trace_analytics,
                deadline=read_deadline,
            )
            if not _exact_worker:
                try:
                    remaining_ms = read_deadline.remaining_ms(statement_timeout_ms)
                except ReadDeadlineExceeded:
                    remaining_ms = 0
                if exceeds_remaining_deadline(
                    trace_candidate_estimates,
                    scope_key=trace_density_scope_key,
                    remaining_ms=remaining_ms,
                ):
                    # Nothing ran in the foreground, so the exact worker is
                    # the first and only execution of this statement.
                    return _schedule_heavy_dashboard_read()

            def _observe_trace_read(sql, params, result):
                observe_completed_read(
                    trace_density_scope_key,
                    estimated_rows_for(trace_candidate_estimates, sql, params),
                    result,
                )

            def _fetch_trace_rows(sql, params):
                return _fetch_exact_dashboard_rows(
                    analytics=trace_analytics,
                    sql=sql,
                    params=params,
                    timeout_ms=read_deadline.remaining_ms(statement_timeout_ms),
                    settings=read_settings,
                    on_result=lambda result: _observe_trace_read(sql, params, result),
                )

            def _exec_trace_group(item):
                indices, plan = item
                if plan is None:
                    return DashboardViewSet._run_metric_queries(
                        trace_builder,
                        "traces",
                        _fetch_trace_rows,
                        max_workers=1,
                        prepared_queries=(trace_prepared[indices[0]],),
                    )
                try:
                    grouped_rows = _fetch_trace_rows(plan.sql, plan.params)
                    _complete, results = trace_builder.metric_group_results(
                        plan, grouped_rows
                    )
                except Exception as exc:
                    if not (
                        is_read_budget_error(exc) or is_clickhouse_query_error(exc)
                    ):
                        raise
                    raise DashboardExactReadError(
                        "dashboard metric group exceeded its read budget",
                        error_code="read_budget_exceeded",
                    ) from exc
                return results

            try:
                if len(trace_query_groups) == 1:
                    grouped_results = [_exec_trace_group(trace_query_groups[0])]
                else:
                    with ThreadPoolExecutor(
                        max_workers=min(
                            len(trace_query_groups),
                            _DASHBOARD_TRACE_MAX_CONCURRENT_METRICS,
                        )
                    ) as pool:
                        grouped_results = list(
                            pool.map(_exec_trace_group, trace_query_groups)
                        )
            except DashboardExactReadError:
                if not _exact_worker:
                    return _schedule_heavy_dashboard_read()
                raise
            trace_indices = indices_by_source["traces"]
            for (indices, _plan), results in zip(
                trace_query_groups, grouped_results, strict=True
            ):
                for index, result in zip(indices, results, strict=True):
                    results_by_index[trace_indices[index]] = result
            present_trace_indices = [
                idx for idx in trace_indices if idx in results_by_index
            ]
            trace_results = [results_by_index[idx] for idx in present_trace_indices]
            gate_breakdowns_fn = getattr(trace_builder, "gate_breakdown_results", None)
            if (
                trace_results
                and callable(gate_breakdowns_fn)
                and any(
                    isinstance(row.get("breakdown_value"), str)
                    and value_holds_a_url(row.get("breakdown_value"))
                    for _metric_info, rows in trace_results
                    for row in rows
                )
            ):
                gated_trace_results = gate_breakdowns_fn(
                    trace_results,
                    organization=getattr(workspace, "organization", None),
                    deadline=read_deadline,
                    # Only the snapshot worker fails on an errored URL lookup,
                    # so a transient failure is retried, not cached complete.
                    degrade_on_lookup_error=_exact_worker,
                    analytics=trace_analytics,
                )
                if (
                    not _exact_worker
                    and any(
                        metric_info.get("breakdown_lookup_over_budget")
                        for metric_info, _rows in gated_trace_results
                    )
                    and exact_refresh_workers_ready(namespace)
                ):
                    # The worker has the time to check the labels this request
                    # had to leave open.
                    return _schedule_heavy_dashboard_read()
                for idx, gated_result in zip(
                    present_trace_indices, gated_trace_results, strict=True
                ):
                    results_by_index[idx] = gated_result
                trace_breakdowns_gated = True

        if dataset_prepared:
            if legacy_analytics is None:
                raise DashboardExactReadError("dataset query executor is unavailable")

            def _fetch_ds_rows(sql, params):
                return _fetch_exact_dashboard_rows(
                    analytics=legacy_analytics,
                    sql=sql,
                    params=params,
                    timeout_ms=read_deadline.remaining_ms(statement_timeout_ms),
                    settings=read_settings,
                )

            _store_results(
                "datasets",
                DashboardViewSet._run_metric_queries(
                    dataset_builder,
                    "datasets",
                    _fetch_ds_rows,
                    prepared_queries=dataset_prepared,
                ),
            )

        if simulation_prepared:
            if legacy_analytics is None:
                raise DashboardExactReadError(
                    "simulation query executor is unavailable"
                )

            def _fetch_simulation_rows(sql, params):
                return _fetch_exact_dashboard_rows(
                    analytics=legacy_analytics,
                    sql=sql,
                    params=params,
                    timeout_ms=read_deadline.remaining_ms(statement_timeout_ms),
                    settings=read_settings,
                )

            _store_results(
                "simulation",
                DashboardViewSet._run_metric_queries(
                    simulation_builder,
                    "simulation",
                    _fetch_simulation_rows,
                    prepared_queries=simulation_prepared,
                ),
            )

        try:
            metric_results = [
                results_by_index[i] for i in range(len(execution_metrics))
            ]
        except KeyError as exc:
            raise DashboardExactReadError("missing selected metric result") from exc
        incomplete_metric_infos = [
            metric_info
            for metric_info, _rows in metric_results
            if (
                metric_info.get("query_complete") is not True
                or metric_info.get("query_status") != "complete"
                or metric_info.get("query_sampled") is True
                or bool(metric_info.get("error"))
            )
        ]
        if incomplete_metric_infos:
            error_code = (
                "read_budget_exceeded"
                if any(
                    item.get("query_error_code") == "read_budget_exceeded"
                    for item in incomplete_metric_infos
                )
                else "query_failed"
            )
            if not _exact_worker and error_code == "read_budget_exceeded":
                return _schedule_heavy_dashboard_read()
            raise DashboardExactReadError(
                "one or more dashboard metrics did not complete exactly",
                error_code=error_code,
            )

        # A statement can finish just inside its server timeout while result
        # collection/coordination crosses the worker wall. Never format or
        # publish that late result as a completed exact snapshot.
        try:
            read_deadline.remaining_ms(floor_ms=1)
        except ReadDeadlineExceeded as exc:
            if not _exact_worker:
                return _schedule_heavy_dashboard_read()
            raise DashboardExactReadError(
                "dashboard exact read deadline exceeded",
                error_code="read_budget_exceeded",
            ) from exc

        # Format using DatasetQueryBuilder (compatible format_results)
        formatter_config = {**query_config, "workspace_id": str(workspace.id)}
        formatter = DatasetQueryBuilder(formatter_config)

        if query_config.get("query_mode") == DISTRIBUTION_QUERY_MODE:
            dist_builder = DashboardQueryBuilderV2(query_config)
            formatted = dist_builder.format_distribution_results(metric_results)
        elif trace_only_format:
            project_ids = query_config.get("project_ids", [])
            project_names = dict(
                Project.objects.filter(
                    id__in=project_ids if project_ids else [],
                ).values_list("id", "name")
            )
            project_name_map = {str(k): v for k, v in project_names.items()}
            if trace_breakdowns_gated:
                formatted = DashboardQueryBuilderV2(query_config).format_results(
                    metric_results,
                    project_name_map=project_name_map,
                    gate_breakdowns=False,
                )
            else:
                formatted = DashboardQueryBuilderV2(query_config).format_results(
                    metric_results, project_name_map=project_name_map
                )
        else:
            formatted = formatter.format_results(metric_results)

        # Every trace statement now selects latest physical state before
        # applying mutable predicates; budget errors never publish partial rows.
        query_exact = True
        query_provenance = "exact_snapshot"
        formatted.update(
            {
                "query_complete": True,
                "query_status": "complete",
                "query_sampled": False,
                "query_exact": query_exact,
                "query_provenance": query_provenance,
            }
        )
        for formatted_metric in formatted.get("metrics", []):
            formatted_metric.update(
                {
                    "query_exact": query_exact,
                    "query_provenance": query_provenance,
                }
            )
        # Every metric has completed exactly and formatting requires no more
        # reads. Preserve this result even if formatting crossed the target
        # wall; discarding it would repeat already completed database work.
        return self._gm.success_response(formatted)

    @_mcp_waits_for_values("query_dashboard_widget")
    @validated_request(
        request_serializer=DashboardSampleOptInSerializer,
        query_serializer=DashboardRefreshQuerySerializer,
        responses={
            200: DashboardQueryApiResponseSerializer,
            400: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="query")
    def execute_query(self, request, *args, **kwargs):
        """Execute the widget's query_config against ClickHouse and return results."""
        try:
            if not is_clickhouse_enabled():
                return self._gm.bad_request("ClickHouse is not enabled.")

            widget = self.get_object()
            if not widget.query_config or not widget.query_config.get("metrics"):
                return self._gm.bad_request(
                    "Widget has no query configuration or metrics defined."
                )
            query_config = {
                **stored_dashboard_query_for_read(widget.query_config),
                "allow_sampled": False,
            }
            request.mcp_query_config = query_config

            if kwargs.get("_poll_only"):
                return self._execute_ch_query_config(
                    query_config, request.workspace, _poll_only=True
                )
            refresh = request.validated_query_data["refresh"]
            return self._execute_ch_query_config(
                query_config,
                request.workspace,
                refresh=refresh,
            )
        except Exception as exc:
            if _dashboard_api_read_unavailable(exc):
                logger.warning(
                    "widget_query_read_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Dashboard data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            invalid_combination = _invalid_metric_combination_cause(exc)
            if invalid_combination is not None:
                logger.warning(
                    "widget_query_invalid_metric_combination",
                    error_type=type(exc).__name__,
                )
                return self._gm.bad_request(str(invalid_combination))
            logger.exception(
                "widget_query_execution_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Dashboard query could not be completed")

    # Running a saved widget's query only reads chart data, so read-only roles
    # may run it; changing the widget still requires workspace write access.
    execute_query._read_query_post = True

    @bounded_dashboard_action_request(resource="dashboard_widget_preview")
    @validated_request(
        request_serializer=DashboardPreviewQuerySerializer,
        query_serializer=DashboardRefreshQuerySerializer,
        responses={
            200: DashboardQueryApiResponseSerializer,
            400: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"], url_path="preview")
    def preview_query(self, request, *args, **kwargs):
        """Execute an ad-hoc query_config without saving, for live preview."""
        read_deadline = kwargs.pop("_dashboard_action_deadline", None)
        read_deadline = read_deadline or start_dashboard_action_deadline()
        try:
            if not is_clickhouse_enabled():
                return self._gm.bad_request("ClickHouse is not enabled.")

            query_config = {
                **request.validated_data["query_config"],
                "allow_sampled": False,
            }

            refresh = request.validated_query_data["refresh"]
            return self._execute_ch_query_config(
                query_config,
                request.workspace,
                refresh=refresh,
                _read_deadline=read_deadline,
            )
        except DashboardActionUnavailable:
            raise
        except Exception as exc:
            if _dashboard_api_read_unavailable(exc):
                logger.warning(
                    "query_preview_read_unavailable",
                    error_type=type(exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Dashboard data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            invalid_combination = _invalid_metric_combination_cause(exc)
            if invalid_combination is not None:
                logger.warning(
                    "query_preview_invalid_metric_combination",
                    error_type=type(exc).__name__,
                )
                return self._gm.bad_request(str(invalid_combination))
            logger.exception(
                "query_preview_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Dashboard query could not be completed")


DashboardViewSet.query._read_query_post = True
