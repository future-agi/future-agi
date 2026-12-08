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
