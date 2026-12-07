"""Authentication-strength permissions used by account-management endpoints."""

from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission


class RequiresIndependentAuth(BasePermission):
    """Disallow credentials bound to a SAML organization from widening access."""

    message = "Sign in with your password or OAuth to manage authentication factors or connected apps"

    def has_permission(self, request, view):
        if getattr(request, "auth_scope", None) is not None:
            raise PermissionDenied(self.message, code="saml_scoped_session")
        return True


class RefusesMcpKey(BasePermission):
    """Refuse a dedicated MCP key before a streaming view's body runs.

    A dedicated MCP key marks its organization's held-back cases as read when it
    authenticates and again when its response is ready. A streamed body is read
    after that closing mark, so a streaming view that can return held-back case
    content (scenario documents, transcripts, goals, ideal outcomes, evidence
    cases, exports) refuses the key instead. Every other caller is unaffected.
    """

    message = "This export isn't available for MCP keys."

    def has_permission(self, request, view):
        if getattr(getattr(request, "org_api_key", None), "type", None) == "mcp":
            raise PermissionDenied(self.message, code="mcp_key_route_refused")
        return True


# Streaming or file responses a dedicated MCP key may still receive, by view and
# handler. Each returns no held-back case content, and builds its whole body before
# the response exists, so nothing is read after the closing mark:
# - the run comparison CSV: run name, rank, average cost and latency, and eval and
#   annotation scores per run (tracer/views/project_version.py, get_export_data);
# - the Users CSV: USERS_EXPORT_COLUMNS, per-user counts, cost and timing from an
#   already-materialized page (tracer/services/users_list_manager.py).
# Every other streaming view reachable by an API key uses RefusesMcpKey.
MCP_KEY_STREAMING_ALLOWED = frozenset(
    {
        "tracer.views.project_version.ProjectVersionView.get_export_data",
        "tracer.views.trace.UsersView.get",
    }
)
