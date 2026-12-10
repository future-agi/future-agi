import hmac

from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated

from agentcc.services.gateway_client import AGENTCC_ADMIN_TOKEN
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import get_current_organization


class IsAdminToken(BasePermission):
    """Authenticate requests using the gateway admin token."""

    def has_permission(self, request, view):
        if not AGENTCC_ADMIN_TOKEN:
            return False
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
            # Compared as bytes: compare_digest refuses non-ASCII str input.
            return bool(token) and hmac.compare_digest(
                token.encode(), AGENTCC_ADMIN_TOKEN.encode()
            )
        return False


def _organization_level(request):
    """The user's role level in the request's organization, or None.

    Gateway settings belong to the whole organization; the organization role
    decides who may change them. The level is read as sign-in reads it, an
    account from before membership rows included.
    """
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return None
    organization = (
        getattr(request, "organization", None)
        or get_current_organization()
        or getattr(user, "organization", None)
    )
    if organization is None:
        return None
    return user.get_membership_level(organization)


class IsOrganizationMemberOrAbove(BasePermission):
    """The user is a Member, Admin or Owner of the request's organization."""

    message = (
        "Changing gateway settings needs the Member role or above in the organization."
    )

    def has_permission(self, request, view):
        level = _organization_level(request)
        return level is not None and level >= Level.MEMBER


class IsOrganizationAdminOrAbove(BasePermission):
    """The user is an Admin or Owner of the request's organization."""

    message = (
        "Changing gateway settings needs the Admin role or above in the organization."
    )

    def has_permission(self, request, view):
        level = _organization_level(request)
        return level is not None and level >= Level.ADMIN


# Who may change gateway settings: every non-read request to the viewsets
# that use GatewaySettingsWritePermissionMixin. Reads stay open to every
# signed-in member. IsOrganizationMemberOrAbove lets organization Members,
# Admins and Owners make changes; to limit changes to organization Admins and
# Owners, use IsOrganizationAdminOrAbove instead.
GATEWAY_SETTINGS_WRITE_PERMISSION = IsOrganizationMemberOrAbove


class GatewaySettingsWritePermissionMixin:
    """Reads keep the viewset's own permissions; every other method needs
    GATEWAY_SETTINGS_WRITE_PERMISSION, read from this module on each request.

    List it first in the viewset's bases.
    """

    def get_permissions(self):
        if getattr(self.request, "method", None) in SAFE_METHODS:
            return super().get_permissions()
        return [IsAuthenticated(), GATEWAY_SETTINGS_WRITE_PERMISSION()]
