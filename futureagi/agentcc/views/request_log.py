import math
from collections import defaultdict
from typing import cast

import structlog
from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import (
    Avg,
    Count,
    F,
    FloatField,
    Max,
    Min,
    Q,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.http import Http404, QueryDict
from django.utils.dateparse import parse_datetime
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ReadOnlyModelViewSet

from accounts.permissions import RefusesMcpKey
from accounts.stream_access import (
    IncrementalStreamingHttpResponse,
    stream_while_member,
)
from accounts.utils import get_request_organization
from agentcc.models import AgentccCustomPropertySchema, AgentccRequestLog
from agentcc.models.request_log import RequestLogTag
from agentcc.request_log_scope import OrganizationRequestLogScopeMixin
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.serializers.request_log import (
    AgentccRequestLogDetailSerializer,
    AgentccRequestLogMetadataValuesResponseSerializer,
    AgentccRequestLogMetadataValuesSerializer,
    AgentccRequestLogSerializer,
    AgentccRequestVolumeQuerySerializer,
    AgentccRequestVolumeResponseSerializer,
    AgentccRequestVolumeSerializer,
    AgentccSessionSerializer,
)
from agentcc.serializers.request_queries import (
    GatewayRequestLogQuerySerializer,
    GatewayRequestLogStatusQuerySerializer,
)
from agentcc.services.analytics import (
    ChartWindowTooLarge,
    InvalidGranularity,
    get_request_volume,
    parse_time_zone,
    parse_volume_time_range,
)
from agentcc.services.cost_pricing import (
    COST_SOURCE_UNPRICED,
    PRICED_LOG_Q,
    UNPRICED_LOG_Q,
    effective_cost_expression,
)
from agentcc.services.export import MAX_EXPORT_ROWS, export_csv, export_json
from agentcc.services.failed_attempts import (
    failed_provider_matches,
    with_failed_attempts,
)
from agentcc.services.read_time_limit import limit_read_time
from agentcc.services.request_log_metadata import TAG_SEPARATOR, get_metadata_values
from tfc.utils.api_contracts import ExplicitQueryAutoSchema, validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


def _parse_bool(value):
    """Parse a string boolean query param."""
    if value is None:
        return None
    # Same spellings the query serializer's BooleanField accepts as true.
    return str(value).strip().lower() in ("true", "t", "1", "yes", "y", "on")


def _parse_int(value, default=None):
    """Parse an integer query param safely."""
    if value is None:
        return default
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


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


def _custom_property_names(organization):
    """The organization's custom properties, in name order; application and
    service have fields of their own."""
    return (
        AgentccCustomPropertySchema.no_workspace_objects.filter(
            organization=organization
        )
        .exclude(name__in=[tag.value for tag in RequestLogTag])
        .order_by("name")
        .values_list("name", flat=True)
    )


def _number_property_names(organization):
    return _custom_property_names(organization).filter(
        property_type=AgentccCustomPropertySchema.TYPE_NUMBER
    )


# Query param: column of the log entry v2 list filters.
V2_LIST_FILTERS = {
    "credential_type": "credential_type",
    "agent_id": "agent_id",
    "run_id": "agent_run_id",
    "step": "agent_step",
    "policy_variant": "policy_variant",
    "env": "agent_env",
}


def _error_category_q(categories):
    """Rows in any of the categories: the column, or for a row without one the
    metadata key that rows stored before the column existed carry. The volume
    strip (get_request_volume) reads a row's category the same way."""
    return Q(error_category__in=categories) | Q(
        error_category__isnull=True, metadata__error_category__in=categories
    )


def _error_class_q(error_classes):
    """Rows whose metadata or any recorded attempt carries one of the error classes."""
    match = Q()
    for error_class in error_classes:
        match |= Q(metadata__contains={"error_class": error_class})
        match |= Q(metadata__contains={"attempts": [{"error_class": error_class}]})
    return match


def _apply_search(queryset, raw_query, organization, since):
    """Apply request-log search semantics shared by list/search/export paths."""
    q = (raw_query or "").strip()
    if len(q) < 2:
        return queryset

    return queryset.filter(
        Q(model__icontains=q)
        | Q(provider__icontains=q)
        | Q(error_message__icontains=q)
        | Q(request_id__icontains=q)
        | Q(user_id__icontains=q)
        | Q(session_id__icontains=q)
        | failed_provider_matches(q, organization, since)
    )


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

    def get_queryset(self):
        queryset = super().get_queryset()
        return self._apply_filters(queryset)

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

        providers = _parse_csv(params.get("provider"))
        if providers:
            queryset = queryset.filter(provider__in=providers)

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
            queryset = queryset.filter(
                _metadata_matches_any("account_pool_id", account_pool_ids)
            )

        billing_modes = _parse_csv(params.get("billing_mode"))
        if billing_modes:
            # A log entry v2 stores the mode in its column; an older row
            # carries it only in metadata.
            queryset = queryset.filter(
                Q(billing_mode__in=billing_modes)
                | _metadata_matches_any("billing_mode", billing_modes)
            )

        error_categories = _parse_csv(params.get("error_category"))
        if error_categories:
            queryset = queryset.filter(_error_category_q(error_categories))

        error_classes = _parse_csv(params.get("error_class"))
        if error_classes:
            queryset = queryset.filter(_error_class_q(error_classes))

        # Log entry v2 filters: any listed value matches.
        for param, column in V2_LIST_FILTERS.items():
            values = _parse_csv(params.get(param))
            if values:
                queryset = queryset.filter(**{f"{column}__in": values})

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

        metadata_error = params.get("metadata_error")
        if metadata_error not in (None, ""):
            has_error = (
                Q(metadata__has_key="metadata_error")
                & ~Q(metadata__metadata_error="")
                & ~Q(metadata__metadata_error=None)
            )
            queryset = (
                queryset.filter(has_error)
                if _parse_bool(metadata_error)
                else queryset.exclude(has_error)
            )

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

        account_pool_raw = params.get("account_pool_id")
        if account_pool_raw:
            account_pool_ids = [
                part.strip()
                for part in str(account_pool_raw).split(",")
                if part.strip()
            ]
            if account_pool_ids:
                queryset = queryset.filter(
                    metadata__account_pool_id__in=account_pool_ids
                )

        is_unpriced = params.get("is_unpriced")
        if is_unpriced not in (None, ""):
            queryset = queryset.filter(
                UNPRICED_LOG_Q if _parse_bool(is_unpriced) else PRICED_LOG_Q
            )

        cost_sources = _parse_csv(params.get("cost_source"))
        if cost_sources:
            cost_source_match = Q()
            for source in cost_sources:
                if source == COST_SOURCE_UNPRICED:
                    cost_source_match |= UNPRICED_LOG_Q
                else:
                    cost_source_match |= Q(metadata__contains={"cost_source": source})
            queryset = queryset.filter(cost_source_match)

        # Date range filters
        since = None
        started_after = params.get("started_after")
        if started_after:
            since = parse_datetime(started_after)
            if since:
                queryset = queryset.filter(started_at__gte=since)

        started_before = params.get("started_before")
        if started_before:
            dt = parse_datetime(started_before)
            if dt:
                queryset = queryset.filter(started_at__lte=dt)

        # Numeric range filters
        min_latency = _parse_int(params.get("min_latency"))
        if min_latency is not None:
            queryset = queryset.filter(latency_ms__gte=min_latency)

        max_latency = _parse_int(params.get("max_latency"))
        if max_latency is not None:
            queryset = queryset.filter(latency_ms__lte=max_latency)

        has_cost_range = False
        min_cost = params.get("min_cost")
        if min_cost is not None:
            try:
                parsed_min = float(min_cost)
                if math.isfinite(parsed_min):
                    queryset = queryset.filter(cost__gte=parsed_min)
                    has_cost_range = True
            except (ValueError, TypeError):
                pass

        max_cost = params.get("max_cost")
        if max_cost is not None:
            try:
                parsed_max = float(max_cost)
                if math.isfinite(parsed_max):
                    queryset = queryset.filter(cost__lte=parsed_max)
                    has_cost_range = True
            except (ValueError, TypeError):
                pass

        if has_cost_range:
            queryset = queryset.filter(PRICED_LOG_Q)

        min_tokens = _parse_int(params.get("min_tokens"))
        if min_tokens is not None:
            queryset = queryset.filter(total_tokens__gte=min_tokens)

        max_tokens = _parse_int(params.get("max_tokens"))
        if max_tokens is not None:
            queryset = queryset.filter(total_tokens__lte=max_tokens)

        search_query = params.get("q") or params.get("search")
        queryset = _apply_search(
            queryset, search_query, get_request_organization(self.request), since
        )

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
                if ordering == "cost":
                    queryset = queryset.annotate(
                        _effective_cost=effective_cost_expression()
                    ).order_by(
                        F("_effective_cost").asc(nulls_last=True),
                        "-started_at",
                        "id",
                    )
                elif ordering == "-cost":
                    queryset = queryset.annotate(
                        _effective_cost=effective_cost_expression()
                    ).order_by(
                        F("_effective_cost").desc(nulls_last=True),
                        "-started_at",
                        "id",
                    )
                elif ordering in ("started_at", "-started_at"):
                    queryset = queryset.order_by(ordering, "id")
                else:
                    queryset = queryset.order_by(ordering, "-started_at", "id")

        return queryset

    @validated_request(
        query_serializer=GatewayRequestLogQuerySerializer,
        auto_schema=ExplicitQueryAutoSchema,
    )
    @limit_read_time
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
        except (Http404, NotFound) as e:
            return self._gm.not_found(str(e))
        except Exception as e:
            logger.exception("request_log_list_error", error=str(e))
            return self._gm.bad_request(str(e))

    def retrieve(self, request, *args, **kwargs):
        self._status_codes = self._validated_status_codes(request.query_params)
        try:
            instance = self.get_object()
            return self._gm.success_response(
                AgentccRequestLogDetailSerializer(
                    instance, context=self.get_serializer_context()
                ).data
            )
        except (Http404, NotFound):
            return self._gm.not_found("Request log not found")
        except Exception as e:
            logger.exception("request_log_retrieve_error", error=str(e))
            return self._gm.not_found("Request log not found")

    @action(detail=False, methods=["get"])
    @limit_read_time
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
        except (Http404, NotFound) as e:
            return self._gm.not_found(str(e))
        except Exception as e:
            logger.exception("request_log_search_error", error=str(e))
            return self._gm.bad_request(str(e))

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
    @limit_read_time
    def metadata_values(self, request):
        """Provider, model, application, service and custom tags seen in recent requests."""
        try:
            values = get_metadata_values(
                super().get_queryset(),
                _custom_property_names(get_request_organization(request)),
            )
            return self._gm.success_response(
                AgentccRequestLogMetadataValuesSerializer(values).data
            )
        except Exception as e:
            logger.exception("request_log_metadata_values_error", error=str(e))
            return self._gm.bad_request("Could not load filter options")

    @validated_request(
        auto_schema=ExplicitQueryAutoSchema,
        query_serializer=AgentccRequestVolumeQuerySerializer,
        responses={
            200: AgentccRequestVolumeResponseSerializer,
            400: AgentccErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    @limit_read_time
    def volume(self, request):
        """Requests, errors and refusals per time bucket, under the list's own filters."""
        self._status_codes = self._validated_status_codes(request.query_params)
        try:
            period_start, period_end, granularity = parse_volume_time_range(
                request.query_params
            )
            queryset = self.get_queryset()
            # get_queryset applied the error_category filter.
            result = get_request_volume(
                queryset,
                period_start,
                period_end,
                granularity,
                zone=parse_time_zone(request.query_params),
            )
            return self._gm.success_response(
                AgentccRequestVolumeSerializer(result).data
            )
        except (ChartWindowTooLarge, InvalidGranularity) as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("request_log_volume_error", error=str(e))
            return self._gm.bad_request("Could not count requests over time")

    @action(detail=False, methods=["get"])
    @limit_read_time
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

            sessions_qs = queryset.values("session_id").annotate(
                request_count=Count("id"),
                priced_request_count=Count("id", filter=PRICED_LOG_Q),
                unpriced_request_count=Count("id", filter=UNPRICED_LOG_Q),
                total_cost=Sum("cost", filter=PRICED_LOG_Q),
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
            if ordering == "total_cost":
                sessions = sessions_qs.order_by(
                    F("total_cost").asc(nulls_last=True),
                    "-last_request_at",
                    "session_id",
                )
            elif ordering == "-total_cost":
                sessions = sessions_qs.order_by(
                    F("total_cost").desc(nulls_last=True),
                    "-last_request_at",
                    "session_id",
                )
            else:
                sessions = sessions_qs.order_by(ordering, "session_id")

            # Page on the ids, so only the sort key is computed for every session
            # and the other columns only for the sessions of the page.
            page = self.paginate_queryset(sessions.values_list("session_id", flat=True))
            if page is not None:
                serializer = AgentccSessionSerializer(
                    sessions.filter(session_id__in=page), many=True
                )
                return self.get_paginated_response(serializer.data)

            result = list(sessions)
            serializer = AgentccSessionSerializer(result, many=True)
            return self._gm.success_response(serializer.data)
        except (Http404, NotFound) as e:
            return self._gm.not_found(str(e))
        except Exception as e:
            logger.exception("request_log_sessions_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(
        detail=False,
        methods=["get"],
        url_path=r"sessions/(?P<session_id>[^/.]+)",
    )
    @limit_read_time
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
        except (Http404, NotFound) as e:
            return self._gm.not_found(str(e))
        except Exception as e:
            logger.exception("request_log_session_detail_error", error=str(e))
            return self._gm.bad_request(str(e))

    # Reads rows while streaming, after an MCP key's closing mark, and a row's
    # error_message is upstream free text that can quote a simulation's prompt.
    @action(
        detail=False,
        methods=["get"],
        permission_classes=[IsAuthenticated, RefusesMcpKey],
    )
    def export(self, request):
        """Export filtered request logs as CSV or JSON."""
        self._status_codes = self._validated_status_codes(request.query_params)
        try:
            queryset = self.get_queryset()
            count = queryset.count()

            if count == 0:
                return self._gm.bad_request("No data to export")

            raw_max_rows = request.query_params.get("max_rows", "")
            if raw_max_rows:
                if (
                    not (raw_max_rows.isascii() and raw_max_rows.isdigit())
                    or int(raw_max_rows) < 1
                ):
                    return self._gm.bad_request(
                        "max_rows must be a positive whole number"
                    )
                limit = min(int(raw_max_rows), MAX_EXPORT_ROWS)
                queryset = queryset[:limit]
            elif count > MAX_EXPORT_ROWS:
                return self._gm.bad_request(
                    f"Export limited to {MAX_EXPORT_ROWS:,} rows. "
                    f"Current filter returns {count:,} rows. Please narrow your filters."
                )

            fmt = request.query_params.get("export_format", "csv").lower()
            # The export stops once the requester leaves the organization.
            organization = get_request_organization(request)
            property_names = list(_custom_property_names(organization))
            queryset = with_failed_attempts(queryset)

            if fmt == "json":
                response = IncrementalStreamingHttpResponse(
                    stream_while_member(
                        export_json(queryset, property_names), request, organization
                    ),
                    content_type="application/json",
                )
                response["Content-Disposition"] = (
                    'attachment; filename="agentcc-logs.json"'
                )
            else:
                response = IncrementalStreamingHttpResponse(
                    stream_while_member(
                        export_csv(
                            queryset,
                            property_names,
                            number_names=set(_number_property_names(organization)),
                        ),
                        request,
                        organization,
                    ),
                    content_type="text/csv",
                )
                response["Content-Disposition"] = (
                    'attachment; filename="agentcc-logs.csv"'
                )

            return response
        except Exception as e:
            logger.exception("request_log_export_error", error=str(e))
            return self._gm.bad_request(str(e))
