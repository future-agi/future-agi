import hmac
from typing import TYPE_CHECKING

from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated

from agentcc.services.gateway_client import (
    AGENTCC_ADMIN_TOKEN,
    AGENTCC_ADMIN_TOKEN_PREVIOUS,
)
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import get_current_organization

if TYPE_CHECKING:
    from rest_framework.views import APIView as _PermissionMixinBase
else:
    _PermissionMixinBase = object


class IsAdminToken(BasePermission):
    """Authenticate requests using the gateway admin token."""

    def has_permission(self, request, view):
        auth = request.headers.get("Authorization", "")
        token = auth[7:].encode() if auth.startswith("Bearer ") else b""
        current_match = hmac.compare_digest(token, AGENTCC_ADMIN_TOKEN.encode())
        previous_match = hmac.compare_digest(
            token, AGENTCC_ADMIN_TOKEN_PREVIOUS.encode()
        )
        return bool(AGENTCC_ADMIN_TOKEN and token) and (current_match or previous_match)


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


class GatewaySettingsWritePermissionMixin(_PermissionMixinBase):
    """Reads keep the viewset's own permissions; every other method needs
    GATEWAY_SETTINGS_WRITE_PERMISSION, read from this module on each request.

    List it first in the viewset's bases.
    """

    def get_permissions(self):
        if getattr(self.request, "method", "") in SAFE_METHODS:
            return super().get_permissions()
        return [IsAuthenticated(), GATEWAY_SETTINGS_WRITE_PERMISSION()]
