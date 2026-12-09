"""MCP tool-call ingestion and explorer routes, under /agentcc/mcp/."""

from django.urls import path, re_path

from agentcc.views.mcp_analytics import MCPAnalyticsView
from agentcc.views.mcp_run_guard import (
    MCPRunGuardView,
    MCPRunResumeView,
    MCPRunStopView,
)
from agentcc.views.mcp_tool_calls import (
    MCPToolCallDetailView,
    MCPToolCallExportView,
    MCPToolCallListView,
)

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
    path(
        "mcp/runs/<path:run_id>/guard/",
        MCPRunGuardView.as_view(),
        name="agentcc-mcp-run-guard",
    ),
    path(
        "mcp/runs/<path:run_id>/stop/",
        MCPRunStopView.as_view(),
        name="agentcc-mcp-run-stop",
    ),
    path(
        "mcp/runs/<path:run_id>/resume/",
        MCPRunResumeView.as_view(),
        name="agentcc-mcp-run-resume",
    ),
    path(
        "mcp/tool-calls/",
        MCPToolCallListView.as_view(),
        name="agentcc-mcp-tool-calls",
    ),
    path(
        "mcp/tool-calls/export/",
        MCPToolCallExportView.as_view(),
        name="agentcc-mcp-tool-calls-export",
    ),
    path(
        "mcp/tool-calls/<int:pk>/",
        MCPToolCallDetailView.as_view(),
        name="agentcc-mcp-tool-call-detail",
    ),
]
