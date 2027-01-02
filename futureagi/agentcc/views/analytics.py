from typing import Any

import structlog
from django.db.models import QuerySet
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import GenericViewSet

from agentcc.models import (
    AgentccRequestLog,
    AgentccRequestMetricBucket,
    AgentccToolCall,
)
from agentcc.request_log_scope import (
    OrganizationRequestLogScopeMixin,
    reads_organization_request_logs,
)
from agentcc.serializers.contracts import GuardrailRulesResponseSerializer
from agentcc.serializers.request_log import AgentccRequestLogSerializer
from agentcc.serializers.request_queries import GatewayOverviewQuerySerializer
from agentcc.services.analytics import (
    ChartWindowTooLarge,
    get_cache_savings,
    get_cost_breakdown,
    get_error_breakdown,
    get_guardrail_overview,
    get_guardrail_rules,
    get_guardrail_trends,
    get_latency_stats,
    get_model_comparison,
    get_overview_kpis,
    get_usage_timeseries,
    latency_percentiles,
    parse_time_range,
)
from agentcc.services.read_time_limit import limit_read_time
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import withholds_workspace_rows
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


class GuardrailRulesQuerySerializer(GatewayOverviewQuerySerializer):
    """The overview's time range and key filter, without its other options.

    An agent gets a refusal for a value that cannot be read. The web app and
    direct callers keep the answer for the default range.
    """

    granularity = None  # type: ignore[assignment]
    cache_savings = None  # type: ignore[assignment]

    def to_internal_value(self, data):
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError:
            if getattr(self.context["request"], "mcp_response", False):
                raise
            return {}


def unseen_traffic_note(request, *, owners_see_it: bool = True) -> dict[str, str]:
    """``{"note": ...}`` for an MCP answer that cannot show the gateway's traffic.

    Ingestion writes logs and sessions with no workspace, so any workspace but the
    default one reads none of them (see ``request_log_scope``) and an agent reports
    "no traffic". The web app gets nothing: its answer stays as it is.
    """
    workspace = getattr(request, "workspace", None)
    if (
        not getattr(request, "mcp_response", False)
        or workspace is None
        or workspace.is_default
        or (owners_see_it and reads_organization_request_logs(request))
    ):
        return {}
    who = (
        ", or with an organization-wide API key of an Owner or Admin,"
        if owners_see_it
        else ""
    )
    return {
        "note": (
            "Gateway traffic is stored for the organization, not for a workspace, "
            "and shows only in the default workspace. This connection uses another "
            "workspace, so an empty answer or zeros here do not mean there was no "
            f"traffic. Connect with the default workspace{who} to see it."
        )
    }


def _parse_int(value, default):
    if value is None:
        return default
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


class AgentccAnalyticsViewSet(OrganizationRequestLogScopeMixin, GenericViewSet):
    """Analytics endpoints for the Agentcc gateway dashboard.

    All endpoints are read-only GET actions that aggregate data from
    AgentccRequestLog. They read the rows the Logs view reads
    (``OrganizationRequestLogScopeMixin``): an active Owner or Admin counts
    the organization's logs, which ingestion writes with no workspace,
    whichever workspace is selected; anyone else gets the shared mixin's
    organization and workspace scope.
    """

    permission_classes = [IsAuthenticated]
    serializer_class = AgentccRequestLogSerializer  # for mixin model discovery
    # Swapped for the counter table while get_metric_buckets scopes it.
    queryset: QuerySet[Any] = AgentccRequestLog.no_workspace_objects.all()
    _gm = GeneralMethods()

    def get_queryset(self):
        queryset = super().get_queryset()
        api_key_id = self.request.query_params.get("api_key_id")
        if api_key_id:
            queryset = queryset.filter(api_key_id=api_key_id)
        return queryset

    def get_metric_buckets(self):
        """Counters of requests whose log is not stored, scoped as the request logs are.

        The request logs' organization and workspace scoping is applied to the
        counter table, with the same api_key_id filter.
        """
        request_logs = self.queryset
        self.queryset = AgentccRequestMetricBucket.no_workspace_objects.all()
        try:
            return self.get_queryset()
        finally:
            self.queryset = request_logs

    def get_tool_calls(self):
        """MCP tool calls scoped to the caller's org and optional api_key_id."""
        request = self.request
        if withholds_workspace_rows(request):
            return AgentccToolCall.objects.none()
        org = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)
        if org is None:
            return AgentccToolCall.objects.none()
        if not reads_organization_request_logs(request) and not getattr(
            workspace, "is_default", False
        ):
            return AgentccToolCall.objects.none()
        qs = AgentccToolCall.objects.filter(organization=org)
        api_key_id = request.query_params.get("api_key_id")
        if api_key_id:
            qs = qs.filter(api_key_id=api_key_id)
        return qs

    @validated_request(query_serializer=GatewayOverviewQuerySerializer)
    @action(detail=False, methods=["get"], pagination_class=None)
    @limit_read_time
    def overview(self, request):
        """KPI cards with trend comparison."""
        try:
            period_start, period_end, _ = parse_time_range(request.query_params)
            asked = (
                get_cache_savings
                if request.validated_query_data.get("cache_savings")
                else get_overview_kpis
            )
            result = asked(
                self.get_queryset(),
                period_start,
                period_end,
                metric_buckets=self.get_metric_buckets(),
            )
            return self._gm.success_response({**result, **unseen_traffic_note(request)})
        except Exception as e:
            logger.exception("analytics_overview_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=False, methods=["get"], url_path="usage-timeseries")
    @limit_read_time
    def usage_timeseries(self, request):
        """Time-bucketed usage data for charts."""
        try:
            period_start, period_end, granularity = parse_time_range(
                request.query_params
            )
            group_by = request.query_params.get("group_by")
            result = get_usage_timeseries(
                self.get_queryset(),
                period_start,
                period_end,
                granularity,
                group_by,
                metric_buckets=self.get_metric_buckets(),
            )
            return self._gm.success_response(result)
        except ChartWindowTooLarge as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("analytics_usage_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=False, methods=["get"], url_path="cost-breakdown")
    @limit_read_time
    def cost_breakdown(self, request):
        """Cost breakdown by dimension."""
        try:
            period_start, period_end, _ = parse_time_range(request.query_params)
            group_by = request.query_params.get("group_by", "model")
            top_n = _parse_int(request.query_params.get("top_n"), 10)
            org_id = getattr(getattr(request, "organization", None), "id", None)
            result = get_cost_breakdown(
                self.get_queryset(),
                period_start,
                period_end,
                group_by,
                top_n,
                organization_id=org_id,
                metric_buckets=self.get_metric_buckets(),
            )
            return self._gm.success_response(result)
        except Exception as e:
            logger.exception("analytics_cost_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=False, methods=["get"], url_path="latency-stats")
    @limit_read_time
    def latency_stats(self, request):
        """Latency percentiles and timeseries."""
        try:
            period_start, period_end, granularity = parse_time_range(
                request.query_params
            )
            group_by = request.query_params.get("group_by")
            result = get_latency_stats(
                self.get_queryset(),
                period_start,
                period_end,
                granularity,
                group_by,
                metric_buckets=self.get_metric_buckets(),
            )
            return self._gm.success_response(result)
        except ChartWindowTooLarge as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("analytics_latency_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=False, methods=["get"], url_path="error-breakdown")
    @limit_read_time
    def error_breakdown(self, request):
        """Error analysis with breakdown and timeseries."""
        try:
            period_start, period_end, granularity = parse_time_range(
                request.query_params
            )
            group_by = request.query_params.get("group_by", "status_code")
            top_n = _parse_int(request.query_params.get("top_n"), 10)
            result = get_error_breakdown(
                self.get_queryset(),
                period_start,
                period_end,
                granularity,
                group_by,
                top_n,
                metric_buckets=self.get_metric_buckets(),
            )
            return self._gm.success_response(result)
        except ChartWindowTooLarge as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("analytics_error_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=False, methods=["get"], url_path="model-comparison")
    @limit_read_time
    def model_comparison(self, request):
        """Side-by-side model performance comparison."""
        try:
            period_start, period_end, _ = parse_time_range(request.query_params)
            models_param = request.query_params.get("models")
            models_list = None
            if models_param:
                models_list = [m.strip() for m in models_param.split(",") if m.strip()]

            result = get_model_comparison(
                self.get_queryset(),
                period_start,
                period_end,
                models_list,
                metric_buckets=self.get_metric_buckets(),
            )
            return self._gm.success_response(result)
        except Exception as e:
            logger.exception("analytics_model_comparison_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=False, methods=["get"], url_path="guardrail-overview")
    @limit_read_time
    def guardrail_overview(self, request):
        """Guardrail aggregate KPIs."""
        try:
            period_start, period_end, _ = parse_time_range(request.query_params)
            result = get_guardrail_overview(
                self.get_queryset(),
                period_start,
                period_end,
                tool_calls=self.get_tool_calls(),
            )
            return self._gm.success_response(result)
        except Exception as e:
            logger.exception("analytics_guardrail_overview_error", error=str(e))
            return self._gm.bad_request(str(e))

    @validated_request(
        query_serializer=GuardrailRulesQuerySerializer,
        responses={200: GuardrailRulesResponseSerializer},
        serializer_context=lambda request: {"request": request},
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="guardrail-rules",
        pagination_class=None,
    )
    @limit_read_time
    def guardrail_rules(self, request):
        """Rules that fired in the time range, with how often each one did."""
        try:
            period_start, period_end, _ = parse_time_range(request.query_params)
            result = get_guardrail_rules(self.get_queryset(), period_start, period_end)
            return self._gm.success_response({**result, **unseen_traffic_note(request)})
        except Exception as e:
            logger.exception("analytics_guardrail_rules_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=False, methods=["get"], url_path="guardrail-trends")
    @limit_read_time
    def guardrail_trends(self, request):
        """Time-bucketed guardrail trigger trends."""
        try:
            period_start, period_end, granularity = parse_time_range(
                request.query_params
            )
            result = get_guardrail_trends(
                self.get_queryset(), period_start, period_end, granularity
            )
            return self._gm.success_response(result)
        except ChartWindowTooLarge as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("analytics_guardrail_trends_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=False, methods=["get"], url_path="attribution")
    @limit_read_time
    def attribution(self, request):
        """Per-user and per-API-key usage attribution with org-scoped enrichment."""
        from django.db.models import Avg, Count, Max, Q, Sum  # noqa: PLC0415
        from django.db.models.functions import TruncDay, TruncHour  # noqa: PLC0415
        from django.utils import timezone  # noqa: PLC0415

        from agentcc.services.attribution_enrichment import (  # noqa: PLC0415
            api_key_info_for,
            format_iso_utc,
            parse_analytics_window,
            resolve_api_keys,
            resolve_users,
            user_info_for,
        )

        range_key, scope_key, cutoff, error_msg = parse_analytics_window(
            request.query_params
        )
        if error_msg:
            return self._gm.bad_request(error_msg)

        qs = self.get_queryset().filter(started_at__gte=cutoff)
        account_pool_id = (request.query_params.get("account_pool_id") or "").strip()
        if account_pool_id:
            qs = qs.filter(metadata__account_pool_id=account_pool_id)
        gateway_id = (request.query_params.get("gateway_id") or "").strip()
        if gateway_id:
            qs = qs.filter(metadata__gateway_id=gateway_id)
        if scope_key == "personal" and getattr(request.user, "id", None):
            qs = qs.filter(user_id=str(request.user.id))

        org_id = getattr(request.user, "organization_id", None) or getattr(
            getattr(request.user, "current_organization", None), "id", None
        )
        totals = qs.aggregate(
            total_requests=Count("id"),
            error_count=Count("id", filter=Q(is_error=True)),
            total_cost=Sum("cost"),
            total_tokens=Sum("total_tokens"),
            avg_latency_ms=Avg("latency_ms"),
            unique_users=Count("user_id", distinct=True, filter=~Q(user_id="")),
            unique_api_keys=Count(
                "api_key_id", distinct=True, filter=~Q(api_key_id="")
            ),
        )
        total_requests = totals["total_requests"] or 0
        error_count = totals["error_count"] or 0

        p95_latency_ms = latency_percentiles(qs, (0.95,))[0.95] or 0.0

        trunc_expr = (
            TruncHour("started_at") if range_key == "24h" else TruncDay("started_at")
        )
        bucket_rows = (
            qs.annotate(bucket=trunc_expr)
            .values("bucket")
            .annotate(
                request_count=Count("id"),
                error_count=Count("id", filter=Q(is_error=True)),
                total_cost=Sum("cost"),
                avg_latency_ms=Avg("latency_ms"),
            )
            .order_by("bucket")
        )
        buckets = [
            {
                "timestamp": format_iso_utc(row["bucket"]),
                "request_count": row["request_count"],
                "error_count": row["error_count"],
                "total_cost": float(row["total_cost"] or 0),
                "avg_latency_ms": round(float(row["avg_latency_ms"] or 0), 2),
            }
            for row in bucket_rows
        ]

        user_rows = list(
            qs.exclude(user_id="")
            .values("user_id")
            .annotate(
                request_count=Count("id"),
                error_count=Count("id", filter=Q(is_error=True)),
                total_cost=Sum("cost"),
                total_tokens=Sum("total_tokens"),
                avg_latency_ms=Avg("latency_ms"),
                last_seen=Max("started_at"),
            )
            .order_by("-request_count")[:50]
        )
        key_rows = list(
            qs.exclude(api_key_id="")
            .values("api_key_id")
            .annotate(
                request_count=Count("id"),
                error_count=Count("id", filter=Q(is_error=True)),
                total_cost=Sum("cost"),
                total_tokens=Sum("total_tokens"),
                avg_latency_ms=Avg("latency_ms"),
                last_seen=Max("started_at"),
            )
            .order_by("-request_count")[:50]
        )

        resolved_users = (
            resolve_users(org_id, [r["user_id"] for r in user_rows]) if org_id else {}
        )
        resolved_keys = (
            resolve_api_keys(org_id, [r["api_key_id"] for r in key_rows])
            if org_id
            else {}
        )

        by_user = [
            {
                "user_id": row["user_id"],
                **user_info_for(resolved_users, row["user_id"]),
                "request_count": row["request_count"],
                "error_count": row["error_count"],
                "total_cost": float(row["total_cost"] or 0),
                "total_tokens": int(row["total_tokens"] or 0),
                "avg_latency_ms": round(float(row["avg_latency_ms"] or 0), 2),
                "last_seen": format_iso_utc(row["last_seen"]),
            }
            for row in user_rows
        ]
        by_api_key = [
            {
                "api_key_id": row["api_key_id"],
                **api_key_info_for(resolved_keys, row["api_key_id"]),
                "request_count": row["request_count"],
                "error_count": row["error_count"],
                "total_cost": float(row["total_cost"] or 0),
                "total_tokens": int(row["total_tokens"] or 0),
                "avg_latency_ms": round(float(row["avg_latency_ms"] or 0), 2),
                "last_seen": format_iso_utc(row["last_seen"]),
            }
            for row in key_rows
        ]

        return self._gm.success_response(
            {
                "range": range_key,
                "scope": scope_key,
                "generated_at": format_iso_utc(timezone.now()),
                "summary": {
                    "total_requests": total_requests,
                    "error_count": error_count,
                    "error_rate": (
                        round(error_count / total_requests, 4)
                        if total_requests
                        else 0.0
                    ),
                    "total_cost": float(totals["total_cost"] or 0),
                    "total_tokens": int(totals["total_tokens"] or 0),
                    "avg_latency_ms": round(float(totals["avg_latency_ms"] or 0), 2),
                    "p95_latency_ms": p95_latency_ms,
                    "unique_users": int(totals["unique_users"] or 0),
                    "unique_api_keys": int(totals["unique_api_keys"] or 0),
                },
                "buckets": buckets,
                "by_user": by_user,
                "by_api_key": by_api_key,
            }
        )
