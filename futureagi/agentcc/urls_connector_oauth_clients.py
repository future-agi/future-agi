"""Organization-managed connector OAuth client and catalog OAuth app routes."""

from django.urls import path

from agentcc.views.connector_mcp_oauth_app import (
    MCPOAuthAppView,
    MCPOAuthDiscoveryView,
)
from agentcc.views.connector_oauth_clients import (
    OAuthClientDetailView,
    OAuthClientListView,
    OAuthClientRotateView,
)

urlpatterns = [
    path(
        "connectors/oauth-clients/",
        OAuthClientListView.as_view(),
        name="agentcc-connector-oauth-clients",
    ),
    path(
        "connectors/oauth-clients/<uuid:credential_id>/",
        OAuthClientDetailView.as_view(),
        name="agentcc-connector-oauth-client-detail",
    ),
    path(
        "connectors/oauth-clients/<uuid:credential_id>/rotate/",
        OAuthClientRotateView.as_view(),
        name="agentcc-connector-oauth-client-rotate",
    ),
    path(
        "connectors/apps/<str:app_id>/oauth/",
        MCPOAuthAppView.as_view(),
        name="agentcc-connector-mcp-oauth",
    ),
    path(
        "connectors/apps/<str:app_id>/oauth/discovery/",
        MCPOAuthDiscoveryView.as_view(),
        name="agentcc-connector-mcp-oauth-discovery",
    ),
]
