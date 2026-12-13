"""MCP registry routes, included ahead of the agentcc router."""

from django.urls import path

from agentcc.views.mcp_registry import MCPRegistryDetailView, MCPRegistryListView

urlpatterns = [
    path("mcp-registry/", MCPRegistryListView.as_view(), name="agentcc-mcp-registry"),
    path(
        "mcp-registry/<int:entry_id>/",
        MCPRegistryDetailView.as_view(),
        name="agentcc-mcp-registry-entry",
    ),
]
