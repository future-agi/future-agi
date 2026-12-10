from collections import defaultdict
from datetime import UTC
from typing import cast

import structlog
from django.contrib.postgres.aggregates import ArrayAgg
from django.db import connection
from django.db.models import (
    Avg,
    Count,
    DecimalField,
    Exists,
    FloatField,
    Max,
    Min,
    OuterRef,
    Q,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.http import QueryDict, StreamingHttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ReadOnlyModelViewSet

from accounts.utils import get_request_organization
from agentcc.models import (
    AgentccCustomPropertySchema,
    AgentccRequestAttempt,
    AgentccRequestLog,
)
from agentcc.models.request_log import RequestLogTag
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.serializers.request_log import (
    AgentccRequestLogDetailSerializer,
    AgentccRequestLogExportQuerySerializer,
    AgentccRequestLogMetadataValuesResponseSerializer,
    AgentccRequestLogMetadataValuesSerializer,
    AgentccRequestLogQuerySerializer,
    AgentccRequestLogSerializer,
    AgentccRequestVolumeQuerySerializer,
    AgentccRequestVolumeResponseSerializer,
    AgentccRequestVolumeSerializer,
    AgentccSessionSerializer,
)
from agentcc.serializers.request_queries import GatewayRequestLogStatusQuerySerializer
from agentcc.services.analytics import (
    ChartWindowTooLarge,
    get_request_volume,
    parse_time_range,
    parse_time_zone,
)
from agentcc.services.export import MAX_EXPORT_ROWS, export_csv, export_json
from agentcc.services.provider_label import provider_filter, provider_search
from agentcc.services.request_log_metadata import TAG_SEPARATOR, get_metadata_values
from agentcc.views.request_log_scope import OrganizationRequestLogScopeMixin
from tfc.utils.api_contracts import ExplicitQueryAutoSchema, validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# Log entry v2 filters: query param -> column. Each takes a comma-separated
# list and matches any of its values.
V2_COLUMN_FILTERS = {
    "billing_mode": "billing_mode",
    "credential_type": "credential_type",
    "agent_id": "agent_id",
    "run_id": "agent_run_id",
    "step": "agent_step",
    "policy_variant": "policy_variant",
    "env": "agent_env",
}


ERROR_CATEGORIES = frozenset({"denied", "budget", "rate_limit", "provider"})


def _parse_bool(value):
    """Parse a string boolean query param."""
    if value is None:
        return None
    return value.lower() in ("true", "1")


def _parse_int(value, default=None):
    """Parse an integer query param safely."""
    if value is None:
        return default
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


def _parse_started_at(value):
    """A started_after/started_before value as an aware datetime.

    ISO 8601 with an offset is read in that offset (the console sends one).
    A value with no offset is UTC, as it has always been for API callers:
    made aware here on purpose rather than through Django's naive-datetime
    fallback. None when the value is not a date.
    """
    dt = parse_datetime(value)
    if dt is not None and timezone.is_naive(dt):
        dt = timezone.make_aware(dt, UTC)
    return dt


def _parse_csv(value):
    """Split a comma-separated query param into its non-empty parts."""
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _parse_tags(value):
    """Parse ``key:value,key:value`` into pairs. A tag without a key is rejected."""
    pairs = []
    for tag in _parse_csv(value):
        key, separator, tag_value = tag.partition(TAG_SEPARATOR)
        if not separator or not key.strip():
            raise ValueError(f"Invalid tag '{tag}', expected key:value")
        pairs.append((key.strip(), tag_value.strip()))
    return pairs


def _metadata_matches_any(key, values):
    """Rows whose metadata[key] is one of values, as containment the GIN index serves."""
    match = Q()
    for value in values:
        match |= Q(metadata__contains={key: value})
    return match


def _has_attempt_in(error_classes):
    """Requests with at least one attempt whose error class is listed.

    Attempts are matched on (organization, request_id), as ingestion links them.
    """
    return Exists(
        AgentccRequestAttempt.objects.filter(
            organization_id=OuterRef("organization_id"),
            request_id=OuterRef("request_id"),
            error_class__in=error_classes,
        )
    )


def _apply_search(queryset, raw_query):
    """Apply request-log search semantics shared by list/search/export paths."""
    q = (raw_query or "").strip()
    if len(q) < 2:
        return queryset

    # The provider matches as shown: a managed row's reads "Future AGI
    # managed", so the start of a word of
    # that label finds it and the upstream's id does not.
    match = (
        Q(model__icontains=q)
        | provider_search(q)
        | Q(error_message__icontains=q)
        | Q(request_id__icontains=q)
        | Q(user_id__icontains=q)
        | Q(session_id__icontains=q)
    )
    return queryset.filter(match)


class AgentccRequestLogViewSet(OrganizationRequestLogScopeMixin, ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = AgentccRequestLogSerializer
    queryset = AgentccRequestLog.no_workspace_objects.all()
    _gm = GeneralMethods()
    _status_codes: list[int] | None = None

    @staticmethod
    def _validated_status_codes(params: QueryDict) -> list[int] | None:
        # This filter is shared, but each action has other query parameters.
        if "status_code" not in params:
            return None
        serializer = GatewayRequestLogStatusQuerySerializer(data=params)
        serializer.is_valid(raise_exception=True)
        return cast(list[int], serializer.validated_data["status_code"])

    def get_serializer_class(self):
        if self.action == "retrieve":
            return AgentccRequestLogDetailSerializer
        return AgentccRequestLogSerializer

    # _get_authorized_queryset (OrganizationRequestLogScopeMixin) is the
    # authorization the analytics viewset shares; the filters go on top.
    def get_queryset(self):
        return self._apply_filters(self._get_authorized_queryset())

    def _apply_filters(self, queryset):
        """Apply all supported query param filters."""
        params = self.request.query_params

        # Exact match filters
        user_id = params.get("user_id")
        if user_id:
            queryset = queryset.filter(user_id=user_id)

        session_id = params.get("session_id")
        if session_id:
            queryset = queryset.filter(session_id=session_id)

        api_key_id = params.get("api_key_id")
        if api_key_id:
            queryset = queryset.filter(api_key_id=api_key_id)

        request_id = params.get("request_id")
        if request_id:
            queryset = queryset.filter(request_id=request_id)

        # Multi-value filters (comma-separated, OR within field)
        models = _parse_csv(params.get("model"))
        if models:
            queryset = queryset.filter(model__in=models)

        # A provider id, or "Future AGI managed" for the managed rows.
        provider_match = provider_filter(_parse_csv(params.get("provider")))
        if provider_match is not None:
            queryset = queryset.filter(provider_match)

        for param, column in V2_COLUMN_FILTERS.items():
            values = _parse_csv(params.get(param))
            if values:
                queryset = queryset.filter(**{f"{column}__in": values})

        error_category = params.get("error_category")
        if error_category:
            categories = ERROR_CATEGORIES.intersection(_parse_csv(error_category))
            queryset = queryset.filter(error_category__in=categories)

        error_classes = _parse_csv(params.get("error_class"))
        if error_classes:
            queryset = queryset.filter(_has_attempt_in(error_classes))

        for tag in RequestLogTag:
            values = _parse_csv(params.get(tag.value))
            if values:
                queryset = queryset.filter(_metadata_matches_any(tag.value, values))

        # Custom tags: any listed value of a key matches, and every key must match
        tag_values = defaultdict(list)
        for key, value in _parse_tags(params.get("tags")):
            tag_values[key].append(value)
        for key, values in tag_values.items():
            queryset = queryset.filter(_metadata_matches_any(key, values))

        account_pool_ids = _parse_csv(params.get("account_pool_id"))
        if account_pool_ids:
            if connection.vendor == "postgresql":
                queryset = queryset.filter(
                    _metadata_matches_any("account_pool_id", account_pool_ids)
                )
            else:
                queryset = queryset.filter(
                    metadata__account_pool_id__in=account_pool_ids
                )

        if self._status_codes is not None:
            queryset = queryset.filter(status_code__in=self._status_codes)

        min_status_code = _parse_int(params.get("min_status_code"))
        if min_status_code is not None:
            queryset = queryset.filter(status_code__gte=min_status_code)

        max_status_code = _parse_int(params.get("max_status_code"))
        if max_status_code is not None:
            queryset = queryset.filter(status_code__lte=max_status_code)

        # Boolean filters
        is_error = params.get("is_error")
        if is_error not in (None, ""):
            queryset = queryset.filter(is_error=_parse_bool(is_error))

        cache_hit = params.get("cache_hit")
        if cache_hit not in (None, ""):
            queryset = queryset.filter(cache_hit=_parse_bool(cache_hit))

        fallback_used = params.get("fallback_used")
        if fallback_used not in (None, ""):
            queryset = queryset.filter(fallback_used=_parse_bool(fallback_used))

        guardrail_triggered = params.get("guardrail_triggered")
        if guardrail_triggered not in (None, ""):
            queryset = queryset.filter(
                guardrail_triggered=_parse_bool(guardrail_triggered)
            )

        is_stream = params.get("is_stream")
        if is_stream not in (None, ""):
            queryset = queryset.filter(is_stream=_parse_bool(is_stream))

        # Date range filters
        started_after = params.get("started_after")
        if started_after:
            dt = _parse_started_at(started_after)
            if dt:
                queryset = queryset.filter(started_at__gte=dt)

        started_before = params.get("started_before")
        if started_before:
            dt = _parse_started_at(started_before)
            if dt:
                queryset = queryset.filter(started_at__lte=dt)

        # Numeric range filters
        min_latency = _parse_int(params.get("min_latency"))
        if min_latency is not None:
            queryset = queryset.filter(latency_ms__gte=min_latency)

        max_latency = _parse_int(params.get("max_latency"))
        if max_latency is not None:
            queryset = queryset.filter(latency_ms__lte=max_latency)

        min_cost = params.get("min_cost")
        if min_cost is not None:
            try:
                queryset = queryset.filter(cost__gte=float(min_cost))
            except (ValueError, TypeError):
                pass

        max_cost = params.get("max_cost")
        if max_cost is not None:
            try:
                queryset = queryset.filter(cost__lte=float(max_cost))
            except (ValueError, TypeError):
                pass

        min_tokens = _parse_int(params.get("min_tokens"))
        if min_tokens is not None:
            queryset = queryset.filter(total_tokens__gte=min_tokens)

        max_tokens = _parse_int(params.get("max_tokens"))
        if max_tokens is not None:
            queryset = queryset.filter(total_tokens__lte=max_tokens)

        search_query = params.get("q") or params.get("search")
        queryset = _apply_search(queryset, search_query)

        # Ordering
        ordering = params.get("ordering")
        if ordering:
            allowed = {
                "started_at",
                "-started_at",
                "latency_ms",
                "-latency_ms",
                "cost",
                "-cost",
                "total_tokens",
                "-total_tokens",
                "status_code",
                "-status_code",
            }
            if ordering in allowed:
                queryset = queryset.order_by(ordering)

        return queryset

    @validated_request(
        query_serializer=AgentccRequestLogQuerySerializer,
        auto_schema=ExplicitQueryAutoSchema,
    )
    def list(self, request, *args, **kwargs):
        self._status_codes = request.validated_query_data.get("status_code")
        try:
            queryset = self.get_queryset()
            page = self.paginate_queryset(queryset)
            if page is not None:
                serializer = AgentccRequestLogSerializer(page, many=True)
                return self.get_paginated_response(serializer.data)
            serializer = AgentccRequestLogSerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except APIException:
            # The paginator's typed refusals (page size, invalid page).
            raise
        except Exception as e:
            logger.exception("request_log_list_error", error=str(e))
            return self._gm.bad_request("Could not load request logs")

    def retrieve(self, request, *args, **kwargs):
        self._status_codes = self._validated_status_codes(request.query_params)
        try:
            instance = self.get_object()
            return self._gm.success_response(
                AgentccRequestLogDetailSerializer(
                    instance, context=self.get_serializer_context()
                ).data
            )
        except Exception as e:
            logger.exception("request_log_retrieve_error", error=str(e))
            return self._gm.not_found("Request log not found")

    @action(detail=False, methods=["get"])
    def search(self, request):
        """Full-text search across model, provider, error_message, request_id."""
        self._status_codes = self._validated_status_codes(request.query_params)
        try:
            q = request.query_params.get("q", "").strip()
            if not q or len(q) < 2:
                return self._gm.bad_request(
                    "Search query must be at least 2 characters"
                )

            queryset = self.get_queryset()

            page = self.paginate_queryset(queryset)
            if page is not None:
                serializer = AgentccRequestLogSerializer(page, many=True)
                return self.get_paginated_response(serializer.data)
            serializer = AgentccRequestLogSerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except APIException:
            # The paginator's typed refusals (page size, invalid page).
            raise
        except Exception as e:
            logger.exception("request_log_search_error", error=str(e))
            return self._gm.bad_request("Could not search request logs")

    @validated_request(
        responses={
            200: AgentccRequestLogMetadataValuesResponseSerializer,
            400: AgentccErrorResponseSerializer,
        },
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="metadata-values",
        pagination_class=None,
    )
    def metadata_values(self, request):
        """Provider, model, application, service and custom tags seen in recent requests."""
        try:
            tag_keys = (
                AgentccCustomPropertySchema.no_workspace_objects.filter(
                    organization=get_request_organization(request)
                )
                .exclude(name__in=[tag.value for tag in RequestLogTag])
                .order_by("name")
                .values_list("name", flat=True)
            )
            values = get_metadata_values(self._get_authorized_queryset(), tag_keys)
            return self._gm.success_response(
                AgentccRequestLogMetadataValuesSerializer(values).data
            )
        except Exception as e:
            logger.exception("request_log_metadata_values_error", error=str(e))
            return self._gm.bad_request("Could not load filter options")

    @validated_request(
        query_serializer=AgentccRequestVolumeQuerySerializer,
        auto_schema=ExplicitQueryAutoSchema,
        responses={
            200: AgentccRequestVolumeResponseSerializer,
            400: AgentccErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    def volume(self, request):
        """Requests and errors per time bucket, under the list's own filters.

        The Logs page's volume strip: every filter the list takes (search
        included) narrows the counts, so the strip and the table count the
        same requests. ``start``, ``end`` and ``granularity`` set the window;
        day buckets are days in ``tz``.
        """
        try:
            period_start, period_end, granularity = parse_time_range(
                request.query_params
            )
            result = get_request_volume(
                self.get_queryset(),
                period_start,
                period_end,
                granularity,
                zone=parse_time_zone(request.query_params),
            )
            return self._gm.success_response(
                AgentccRequestVolumeSerializer(result).data
            )
        except ChartWindowTooLarge as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("request_log_volume_error", error=str(e))
            return self._gm.bad_request("Could not count requests over time")

    @action(detail=False, methods=["get"])
    def sessions(self, request):
        """Aggregate request logs by session_id."""
        self._status_codes = self._validated_status_codes(request.query_params)
        try:
            queryset = self.get_queryset().exclude(
                Q(session_id="") | Q(session_id__isnull=True)
            )

            ordering = request.query_params.get("ordering") or "-last_request_at"
            allowed_ordering = {
                "last_request_at",
                "-last_request_at",
                "request_count",
                "-request_count",
                "total_cost",
                "-total_cost",
            }
            if ordering not in allowed_ordering:
                ordering = "-last_request_at"

            sessions = (
                queryset.values("session_id")
                .annotate(
                    request_count=Count("id"),
                    total_cost=Coalesce(
                        Sum("cost"), Value(0), output_field=DecimalField()
                    ),
                    total_tokens=Coalesce(Sum("total_tokens"), Value(0)),
                    avg_latency=Coalesce(
                        Avg("latency_ms"), Value(0), output_field=FloatField()
                    ),
                    first_request_at=Min("started_at"),
                    last_request_at=Max("started_at"),
                    error_count=Count("id", filter=Q(is_error=True)),
                    models=ArrayAgg("model", distinct=True),
                    providers=ArrayAgg("provider", distinct=True),
                )
                .order_by(ordering)
            )

            page = self.paginate_queryset(list(sessions))
            if page is not None:
                serializer = AgentccSessionSerializer(page, many=True)
                return self.get_paginated_response(serializer.data)

            result = list(sessions)
            serializer = AgentccSessionSerializer(result, many=True)
            return self._gm.success_response(serializer.data)
        except APIException:
            # The paginator's typed refusals (page size, invalid page).
            raise
        except Exception as e:
            logger.exception("request_log_sessions_error", error=str(e))
            return self._gm.bad_request("Could not load sessions")

    @action(
        detail=False,
        methods=["get"],
        url_path=r"sessions/(?P<session_id>[^/.]+)",
    )
    def session_detail(self, request, session_id=None):
        """Get all logs for a specific session."""
        self._status_codes = self._validated_status_codes(request.query_params)
        try:
            queryset = self.get_queryset().filter(session_id=session_id)
            if not queryset.exists():
                return self._gm.not_found("Session not found")

            page = self.paginate_queryset(queryset)
            if page is not None:
                serializer = AgentccRequestLogSerializer(page, many=True)
                return self.get_paginated_response(serializer.data)
            serializer = AgentccRequestLogSerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except APIException:
            # The paginator's typed refusals (page size, invalid page).
            raise
        except Exception as e:
            logger.exception("request_log_session_detail_error", error=str(e))
            return self._gm.bad_request("Could not load session details")

    @validated_request(
        query_serializer=AgentccRequestLogExportQuerySerializer,
        auto_schema=ExplicitQueryAutoSchema,
    )
    @action(detail=False, methods=["get"])
    def export(self, request):
        """Export filtered request logs as CSV or JSON (at most 10,000 rows).

        The filters are the list's, validated the same way. 0 matching rows
        answers 400 export_empty; more than the cap answers 400
        export_too_large with the count and the cap, unless max_rows asks for
        the first rows in the list's order. The console reads the list's
        count first and shows the count and the cap before it downloads.
        """
        try:
            queryset = self.get_queryset()
            count = queryset.count()

            if count == 0:
                return self._gm.custom_error_response(
                    400,
                    "No requests match these filters, so there is nothing to export.",
                    code="export_empty",
                )

            max_rows = request.validated_query_data.get("max_rows")
            if max_rows:
                # The first rows in the table's order (the list's ordering,
                # newest first by default), streamed; the console showed the
                # count and the cap before asking.
                if not queryset.query.order_by:
                    queryset = queryset.order_by("-started_at")
                queryset = queryset[: min(max_rows, MAX_EXPORT_ROWS)]
            elif count > MAX_EXPORT_ROWS:
                return self._gm.custom_error_response(
                    400,
                    f"Export limited to {MAX_EXPORT_ROWS:,} rows. "
                    f"These filters match {count:,} rows. Narrow the filters "
                    "(a date range, for example) to export them.",
                    code="export_too_large",
                )

            fmt = request.query_params.get("export_format", "csv").lower()

            if fmt == "json":
                response = StreamingHttpResponse(
                    export_json(queryset),
                    content_type="application/json",
                )
                response["Content-Disposition"] = (
                    'attachment; filename="agentcc-logs.json"'
                )
            else:
                response = StreamingHttpResponse(
                    export_csv(queryset),
                    content_type="text/csv",
                )
                response["Content-Disposition"] = (
                    'attachment; filename="agentcc-logs.csv"'
                )

            return response
        except Exception as e:
            logger.exception("request_log_export_error", error=str(e))
            return self._gm.bad_request("Could not export request logs")
