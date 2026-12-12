import hmac

from rest_framework.permissions import BasePermission

from agentcc.services.gateway_client import (
    AGENTCC_ADMIN_TOKEN,
    AGENTCC_ADMIN_TOKEN_PREVIOUS,
)
from tfc.constants.levels import Level

GATEWAY_ADMIN_MESSAGE = (
    "Only an organization Owner or Admin can change the gateway's configuration."
)
MEMBERSHIP_REQUIRED = "Organization membership is required."


def may_change_gateway(user, organization) -> bool:
    """Return True when ``user`` is an Owner or Admin of ``organization``."""
    if user is None or not user.is_authenticated or organization is None:
        return False
    level = user.get_membership_level(organization)
    return level is not None and level >= Level.ADMIN


def is_gateway_admin(request) -> bool:
    """Return True when the caller is an Owner or Admin of ``request.organization``."""
    return may_change_gateway(
        getattr(request, "user", None), getattr(request, "organization", None)
    )


class IsOrgGatewayAdmin(BasePermission):
    """Allow organization Owners and Admins to modify gateway configuration."""

    message = GATEWAY_ADMIN_MESSAGE

    def has_permission(self, request, view):
        return is_gateway_admin(request)


class IsOrgMember(BasePermission):
    """Allow active members of ``request.organization``, Viewer and up."""

    message = MEMBERSHIP_REQUIRED

    def has_permission(self, request, view):
        user = getattr(request, "user", None)
        organization = getattr(request, "organization", None)
        if user is None or not user.is_authenticated or organization is None:
            return False
        level = user.get_membership_level(organization)
        return level is not None and level >= Level.VIEWER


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
