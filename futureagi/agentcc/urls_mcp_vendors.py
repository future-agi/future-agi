"""Internal gateway MCP vendor credential routes."""

from django.urls import path

from agentcc.views.mcp_internal_vendor_credentials import vendor_credential

urlpatterns = [
    path(
        "mcp/vendors/internal/credential/",
        vendor_credential,
        name="mcp-vendor-internal",
    ),
]
