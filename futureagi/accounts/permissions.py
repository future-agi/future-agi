"""Authentication-strength permissions used by account-management endpoints."""

from collections.abc import Mapping

from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS, BasePermission

from tfc.permissions.rbac import (
    BOUND_KEY_OTHER_WORKSPACE,
    _is_workspace_bound_key,
    bound_key_names_other_workspace,
)


class RequiresUserSignIn(BasePermission):
    """Allow only a person's own signed-in session. An API key, or a call
    made for the user by a connected app, cannot grant new access on the
    user's behalf."""

    message = "Sign in to the web app to do this; API keys and connected apps cannot"

    def has_permission(self, request, view):
        from accounts.authentication import is_browser_session

        if not is_browser_session(request):
            raise PermissionDenied(self.message, code="api_key_not_allowed")
        return True


class RequiresIndependentAuth(BasePermission):
    """Disallow credentials bound to a SAML organization, and sessions support
    started for the user, from widening access."""

    message = "Sign in with your password or OAuth to manage authentication factors or connected apps"

    def has_permission(self, request, view):
        from accounts.authentication import is_support_session

        if getattr(request, "auth_scope", None) is not None:
            raise PermissionDenied(self.message, code="saml_scoped_session")
        if is_support_session(request):
            raise PermissionDenied(self.message, code="support_session")
        return True


class RefusesSupportSession(BasePermission):
    """Turn away a session support started for the user, and nothing else.

    It signs in as the user but is not the user's own sign-in, so it may not
    change how the organization signs in, who belongs to it, or which outside
    accounts it connects, nor read the organization's key pair.
    """

    message = (
        "Sign in to the web app yourself to do this; "
        "a session started by support cannot"
    )

    def has_permission(self, request, view):
        refuse_support_session(request)
        return True


def refuse_support_session(request):
    """Raise ``support_session`` when ``request`` carries a support session."""
    from accounts.authentication import is_support_session

    if is_support_session(request):
        raise PermissionDenied(RefusesSupportSession.message, code="support_session")


class RefusesWorkspaceBoundKey(BasePermission):
    """The organization's own key is read only by organization-wide callers.

    A workspace-bound API key acts only in its own workspace, so it may not read
    the organization's system key. The system key itself, keys without a
    workspace and signed-in sessions are not limited by this check.
    """

    message = "This API key can act only in its own workspace."

    def has_permission(self, request, view):
        org_api_key = getattr(request, "org_api_key", None)
        return (
            org_api_key is None
            or org_api_key.workspace_id is None
            or org_api_key.type == "system"
        )


class RequiresPersonalSignIn(BasePermission):
    """Manage a person's sign-in methods only from that person's own sign-in.

    An organization API key acts for a person without being that person's own
    sign-in, so it may not list, add, rename or remove a passkey, or set up,
    confirm or turn off an authenticator app, or regenerate recovery codes.
    """

    message = "Sign in with your password or OAuth to manage your sign-in methods"

    def has_permission(self, request, view):
        if getattr(request, "org_api_key", None) is not None:
            raise PermissionDenied(self.message, code="api_key_session")
        return True


class RefuseOrgApiKeyChanges(BasePermission):
    """Change members, invitations and roles only from a person's own sign-in.

    An organization API key acts for a person without being that person's own
    sign-in, so it may read these routes but not invite, change a role, remove,
    reactivate, deactivate or delete anyone.
    """

    message = "Sign in to change members, invitations or roles"

    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        refuse_org_api_key_change(request)
        return True


class MemberWorkspaceScope(BasePermission):
    """Member reads and changes must agree with a key's resolved workspace."""

    message = BOUND_KEY_OTHER_WORKSPACE

    def has_permission(self, request, view):
        if not _is_workspace_bound_key(request):
            return True
        named = (
            view.kwargs.get("workspace_id"),
            request.headers.get("X-Workspace-Id"),
            *request.query_params.getlist("workspace_id"),
            *request.query_params.getlist("workspaceId"),
        )
        if any(bound_key_names_other_workspace(request, ws) for ws in named):
            return False

        data = request.data
        if isinstance(data, Mapping):
            for field in ("workspace_id", "workspaceId"):
                if field not in data:
                    continue
                values = (
                    data.getlist(field) if hasattr(data, "getlist") else (data[field],)
                )
                if any(bound_key_names_other_workspace(request, ws) for ws in values):
                    return False
        return True


def refuse_org_api_key_change(request):
    """Raise for a change to members, invitations or roles made with an API key.

    For a view whose other changes stay open to keys, called on the branch that
    changes members.
    """
    if getattr(request, "org_api_key", None) is not None:
        raise PermissionDenied(RefuseOrgApiKeyChanges.message, code="api_key_session")
    refuse_support_session(request)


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
