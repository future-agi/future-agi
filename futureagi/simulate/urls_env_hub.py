"""Track E Env Hub extension URLs (upstream prepare + read-only Hub MCP)."""

from __future__ import annotations

from simulate.urls_env_hub_mcp import urlpatterns as mcp_urlpatterns
from simulate.urls_env_hub_upstream import urlpatterns as upstream_urlpatterns

urlpatterns = [
    *upstream_urlpatterns,
    *mcp_urlpatterns,
]
