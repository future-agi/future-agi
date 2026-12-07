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


class RefusesApiKey(BasePermission):
    """Refuse a request made with an organization API key. Consent to a
    connected app is given by a person in a signed-in session."""

    message = "Connected apps are approved in a signed-in session, not with an API key"

    def has_permission(self, request, view):
        if getattr(request, "org_api_key", None) is not None:
            raise PermissionDenied(self.message, code="api_key_consent_refused")
        return True
