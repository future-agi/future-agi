"""Authentication-strength permissions used by account-management endpoints."""

from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission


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
    """Disallow credentials bound to a SAML organization from widening access."""

    message = "Sign in with your password or OAuth to manage authentication factors or connected apps"

    def has_permission(self, request, view):
        if getattr(request, "auth_scope", None) is not None:
            raise PermissionDenied(self.message, code="saml_scoped_session")
        return True
