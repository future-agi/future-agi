"""Dashboard API endpoints for MCP usage analytics."""

from datetime import timedelta

from django.db.models import Avg, Count, Q
from django.db.models.functions import TruncDay, TruncHour
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from mcp_server.models.session import MCPSession
from mcp_server.models.usage import MCPUsageRecord
from mcp_server.serializers.contracts import (
    MCPAnalyticsSummaryResponseSerializer,
    MCPAnalyticsTimelineResponseSerializer,
    MCPAnalyticsToolsResponseSerializer,
    MCPErrorResponseSerializer,
)
from mcp_server.session_manager import active_session_filter
from tfc.utils.api_errors import build_error_envelope

DEFAULT_DAYS = 7
MAX_DAYS = 3650
MAX_LATENCY_PERCENTILE_SAMPLE = 10_000


def _compute_percentiles(
    sorted_values: list[int | float], percentiles: tuple[float, ...] = (0.50, 0.95)
) -> dict[float, float]:
    """Compute linear-interpolated percentiles on pre-sorted latency samples."""
    count = len(sorted_values)
    if count == 0:
        return dict.fromkeys(percentiles, 0.0)
    out: dict[float, float] = {}
    for p in percentiles:
        idx = p * (count - 1)
        lo = int(idx)
        hi = min(lo + 1, count - 1)
        frac = idx - lo
        val = float(sorted_values[lo]) * (1.0 - frac) + float(sorted_values[hi]) * frac
        out[p] = round(val, 1)
    return out


def _bounded_latency_percentiles(usage_qs) -> tuple[float, float]:
    """Compute (p50, p95) latency from a strictly bounded ordered column slice."""
    samples = list(
        usage_qs.order_by("latency_ms").values_list("latency_ms", flat=True)[
            :MAX_LATENCY_PERCENTILE_SAMPLE
        ]
    )
    pcts = _compute_percentiles(samples, (0.50, 0.95))
    return pcts[0.50], pcts[0.95]


def _query_usage_buckets(usage_qs, *, hourly: bool) -> list[dict]:
    """Return SQL-aggregated time buckets without loading raw usage rows."""
    trunc_expr = TruncHour("called_at") if hourly else TruncDay("called_at")
    executed_filter = ~Q(response_status="rate_limited")
    rows = (
        usage_qs.annotate(bucket=trunc_expr)
        .values("bucket")
        .annotate(
            call_count=Count("id", filter=executed_filter),
            error_count=Count("id", filter=Q(response_status="error")),
            rate_limited_count=Count("id", filter=Q(response_status="rate_limited")),
            avg_latency_ms=Avg("latency_ms", filter=executed_filter),
        )
        .order_by("bucket")
    )
    return [
        {
            "timestamp": row["bucket"],
            "call_count": row["call_count"],
            "error_count": row["error_count"],
            "rate_limited_count": row.get("rate_limited_count") or 0,
            "avg_latency_ms": round(row["avg_latency_ms"] or 0, 1),
        }
        for row in rows
    ]


def _parse_days(request):
    """Return ``(days, None)`` or ``(None, error_response)`` for ``?days=``."""
    raw = request.query_params.get("days")
    if raw is None or raw == "":
        return DEFAULT_DAYS, None

    message = f"Invalid days: must be an integer between 1 and {MAX_DAYS}"
    try:
        days = int(raw)
        if not 1 <= days <= MAX_DAYS:
            raise ValueError(message)
    except (ValueError, TypeError):
        return None, Response(
            build_error_envelope(
                message,
                status_code=400,
                details={"days": [message]},
            ),
            status=400,
        )
    return days, None


class MCPAnalyticsSummaryView(APIView):
    """Usage summary (total calls, sessions, latency)."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: MCPAnalyticsSummaryResponseSerializer,
            403: MCPErrorResponseSerializer,
        },
    )
    def get(self, request):
        organization = getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )
        if not organization:
            return Response(
                build_error_envelope("No organization context", status_code=403),
                status=403,
            )

        days, error = _parse_days(request)
        if error is not None:
            return error
        now = timezone.now()
        since = now - timedelta(days=days)

        usage_qs = MCPUsageRecord.objects.filter(
            organization=organization,
            called_at__gte=since,
        )

        executed_filter = ~Q(response_status="rate_limited")
        agg = usage_qs.aggregate(
            total_calls=Count("id", filter=executed_filter),
            avg_latency_ms=Avg("latency_ms", filter=executed_filter),
            error_count=Count("id", filter=Q(response_status="error")),
            rate_limited_count=Count("id", filter=Q(response_status="rate_limited")),
        )

        total_sessions = MCPSession.objects.filter(
            organization=organization,
            started_at__gte=since,
        ).count()

        active_sessions = MCPSession.objects.filter(
            active_session_filter(now), organization=organization
        ).count()

        total = agg["total_calls"] or 0
        error_count = agg["error_count"] or 0
        rate_limited_count = agg.get("rate_limited_count") or 0
        error_rate = (error_count / total * 100) if total > 0 else 0.0
        executed_qs = usage_qs.exclude(response_status="rate_limited")
        p50_latency_ms, p95_latency_ms = _bounded_latency_percentiles(executed_qs)
        buckets = _query_usage_buckets(usage_qs, hourly=days <= 2)

        return Response(
            {
                "status": True,
                "result": {
                    "total_calls": total,
                    "total_sessions": total_sessions,
                    "avg_latency_ms": round(agg["avg_latency_ms"] or 0, 1),
                    "p50_latency_ms": p50_latency_ms,
                    "p95_latency_ms": p95_latency_ms,
                    "error_count": error_count,
                    "error_rate": round(error_rate, 2),
                    "rate_limited_count": rate_limited_count,
                    "active_sessions": active_sessions,
                    "buckets": buckets,
                },
            }
        )


class MCPAnalyticsToolsView(APIView):
    """Per-tool usage breakdown."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: MCPAnalyticsToolsResponseSerializer,
            403: MCPErrorResponseSerializer,
        },
    )
    def get(self, request):
        organization = getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )
        if not organization:
            return Response(
                build_error_envelope("No organization context", status_code=403),
                status=403,
            )

        days, error = _parse_days(request)
        if error is not None:
            return error
        since = timezone.now() - timedelta(days=days)

        executed_filter = ~Q(response_status="rate_limited")
        breakdown = (
            MCPUsageRecord.objects.filter(
                organization=organization,
                called_at__gte=since,
            )
            .values("tool_name")
            .annotate(
                call_count=Count("id", filter=executed_filter),
                avg_latency_ms=Avg("latency_ms", filter=executed_filter),
                error_count=Count("id", filter=Q(response_status="error")),
                rate_limited_count=Count(
                    "id", filter=Q(response_status="rate_limited")
                ),
            )
            .order_by("-call_count", "-rate_limited_count")
        )

        tools = []
        for row in breakdown:
            total = row["call_count"]
            tools.append(
                {
                    "tool_name": row["tool_name"],
                    "call_count": total,
                    "avg_latency_ms": round(row["avg_latency_ms"] or 0, 1),
                    "error_rate": round(
                        row["error_count"] / total * 100 if total else 0, 2
                    ),
                    "rate_limited_count": row.get("rate_limited_count") or 0,
                }
            )

        return Response({"status": True, "result": tools})


class MCPAnalyticsTimelineView(APIView):
    """Tool calls over time (hourly buckets)."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: MCPAnalyticsTimelineResponseSerializer,
            403: MCPErrorResponseSerializer,
        },
    )
    def get(self, request):
        organization = getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )
        if not organization:
            return Response(
                build_error_envelope("No organization context", status_code=403),
                status=403,
            )

        days, error = _parse_days(request)
        if error is not None:
            return error
        since = timezone.now() - timedelta(days=days)

        usage_qs = MCPUsageRecord.objects.filter(
            organization=organization,
            called_at__gte=since,
        )

        return Response(
            {
                "status": True,
                "result": _query_usage_buckets(usage_qs, hourly=True),
            }
        )
