"""Authentication-strength permissions used by account-management endpoints."""

from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.views import APIView

from accounts.services.key_acting import get_key_acting

# The one answer a closed endpoint gives a key acting for a user who has left
# the key's organization.
KEY_ACTING_CLOSED = "This endpoint is not available to this API key."


class RequiresIndependentAuth(BasePermission):
    """Disallow credentials bound to a SAML organization from widening access."""

    message = "Sign in with your password or OAuth to manage authentication factors or connected apps"

    def has_permission(self, request, view):
        if getattr(request, "auth_scope", None) is not None:
            raise PermissionDenied(self.message, code="saml_scoped_session")
        return True


class ClosedToActingKeys(BasePermission):
    """Refuse a key whose user has left the key's organization.

    Such a key works only inside the workspace taken from it. Member, invite,
    API key, workspace and organization management stay closed to it. List
    this class first in ``permission_classes``: it answers with one fixed 403
    before any other permission or any view code runs, on the REST API and on
    MCP tool calls alike.
    """

    message = KEY_ACTING_CLOSED

    def has_permission(self, request: Request, view: APIView) -> bool:
        if get_key_acting() is not None:
            raise PermissionDenied(self.message)
        return True
