"""URL configuration for the Read-Only Environment Hub MCP endpoint."""

from __future__ import annotations

from django.urls import path

from simulate.views.env_hub_mcp import HubMcpView

urlpatterns = [
    path(
        "api/hub/public/mcp/",
        HubMcpView.as_view(),
        name="env-hub-public-mcp",
    ),
]
