"""Per-user upstream OAuth connect routes, under /agentcc/mcp/connect/ (M25x).

Also the gateway's internal per-user token endpoint,
/agentcc/internal/mcp/upstream-token/, and the personal-key toggle,
/agentcc/mcp/keys/{key_id}/personal/, and the member's own accounts,
GET /agentcc/mcp/connect/, and the tools on the member's own account,
GET /agentcc/mcp/connect/{server_id}/tools/. Included ahead of the router in
agentcc/urls.py. The fixed paths come before the ones that take a server id.
"""

from django.urls import path, re_path

from agentcc.views.mcp_connect import (
    MCPAccountToolsView,
    MCPConnectStartView,
    MCPDisconnectView,
    MCPOwnConnectionListView,
    client_metadata_document,
    connect_callback,
)
from agentcc.views.mcp_internal_tokens import (
    connector_trigger_delivery,
    poll_targets,
    upstream_token,
)
from agentcc.views.mcp_personal_keys import MCPPersonalKeyView

urlpatterns = [
    re_path(
        r"^internal/connector-triggers/deliveries/(?P<org_id>[^/]+)/(?P<agent_id>[^/]+)/?$",
        connector_trigger_delivery,
        name="agentcc-internal-connector-trigger-delivery",
    ),
    path(
        "internal/mcp/connector-triggers/poll-targets/",
        poll_targets,
        name="agentcc-mcp-internal-poll-targets",
    ),
    path(
        "internal/mcp/upstream-token/",
        upstream_token,
        name="agentcc-mcp-internal-upstream-token",
    ),
    path(
        "mcp/connect/",
        MCPOwnConnectionListView.as_view(),
        name="agentcc-mcp-connect-list",
    ),
    path(
        "mcp/connect/callback/",
        connect_callback,
        name="agentcc-mcp-connect-callback",
    ),
    re_path(
        r"^mcp/connect/callback/(?P<part>[0-9a-f]{16})/$",
        connect_callback,
        name="agentcc-mcp-connect-issuer-callback",
    ),
    path(
        "mcp/connect/client.json",
        client_metadata_document,
        name="agentcc-mcp-connect-client-metadata",
    ),
    re_path(
        r"^mcp/connect/client/(?P<part>[0-9a-f]{16})\.json$",
        client_metadata_document,
        name="agentcc-mcp-connect-issuer-client-metadata",
    ),
    path(
        "mcp/connect/<str:server_id>/start/",
        MCPConnectStartView.as_view(),
        name="agentcc-mcp-connect-start",
    ),
    path(
        "mcp/connect/<str:server_id>/tools/",
        MCPAccountToolsView.as_view(),
        name="agentcc-mcp-connect-tools",
    ),
    path(
        "mcp/connect/<str:server_id>/",
        MCPDisconnectView.as_view(),
        name="agentcc-mcp-connect-disconnect",
    ),
    path(
        "mcp/keys/<uuid:key_id>/personal/",
        MCPPersonalKeyView.as_view(),
        name="agentcc-mcp-personal-key",
    ),
]
