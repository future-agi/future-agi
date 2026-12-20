"""MCP analytics routes under /agentcc/."""

from django.urls import re_path

from agentcc.views.mcp_analytics import MCPAnalyticsView

urlpatterns = [
    re_path(
        r"^mcp/analytics/?$",
        MCPAnalyticsView.as_view(),
        name="agentcc-mcp-analytics",
    ),
    re_path(
        r"^gateways/(?P<gateway_id>[^/]+)/mcp-analytics/?$",
        MCPAnalyticsView.as_view(),
        name="agentcc-gateway-mcp-analytics",
    ),
]
