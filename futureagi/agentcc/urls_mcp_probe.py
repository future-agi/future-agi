"""MCP connection-test route, included ahead of the agentcc router."""

from django.urls import path

from agentcc.views.mcp_probe import MCPProbeView

urlpatterns = [
    path("mcp/probe/", MCPProbeView.as_view(), name="agentcc-mcp-probe"),
]
