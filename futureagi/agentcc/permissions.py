import hmac

from rest_framework.permissions import SAFE_METHODS, BasePermission

from agentcc.services.gateway_client import (
    AGENTCC_ADMIN_TOKEN,
    AGENTCC_ADMIN_TOKEN_PREVIOUS,
)
from tfc.constants.levels import Level
from tfc.permissions.utils import VIEWER_READ_ONLY_CODE, viewer_denied_message

GATEWAY_ADMIN_MESSAGE = (
    "Only an organization Owner or Admin can change the gateway's configuration."
)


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


class CanManageGatewayAPIKeys(BasePermission):
    """Require an active organization writer role on gateway API key writes.

    Gateway API keys provisioned through the viewset and organization-wide key
    syncs apply at organization scope, so write methods require an active
    organization Member (or above) role in the resolved request organization
    in addition to workspace write permission when a workspace is selected.
    Read-only methods remain open to authenticated callers.
    """

    code = VIEWER_READ_ONLY_CODE
    message = viewer_denied_message(
        "manage gateway API keys",
        advice="Ask an organization admin for the Member role.",
    )

    def has_permission(self, request, view):
        if getattr(request, "method", None) in SAFE_METHODS:
            return True

        user = getattr(request, "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            return False

        organization = getattr(request, "organization", None)
        if organization is None:
            return False

        if getattr(request, "org_api_key", None) is not None:
            get_membership = getattr(user, "get_membership", None)
            if get_membership is None:
                return False
            membership = get_membership(organization)
            org_level = membership.level_or_legacy if membership is not None else None
        else:
            get_membership_level = getattr(user, "get_membership_level", None)
            if get_membership_level is None:
                return False
            org_level = get_membership_level(organization)
        if org_level is None or org_level < Level.MEMBER:
            return False

        workspace = getattr(request, "workspace", None)
        if workspace is not None:
            if getattr(workspace, "organization_id", None) != organization.id:
                return False
            can_write = getattr(user, "can_write_to_workspace", None)
            if can_write is None or not can_write(workspace):
                return False

        return True
