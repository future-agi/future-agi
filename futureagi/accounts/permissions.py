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


class NotFromInviteLink(BasePermission):
    """Refuse a session started by opening an invite link.

    Whoever opened the link set the account's password, and may not hold its
    address. A second factor added from that session would outlast a reset
    of the password by mail, and one removed from it would leave the account
    to the password alone. So factors are added and removed only from a
    session started some other way: signing in, a passkey or OAuth.
    """

    message = "Sign in again to manage authentication factors"

    def has_permission(self, request, view):
        from accounts.models.auth_token import AUTH_ORIGIN_INVITE_LINK
        from accounts.services.token_service import session_origin

        if session_origin(request) == AUTH_ORIGIN_INVITE_LINK:
            raise PermissionDenied(self.message, code="sign_in_again")
        return True
