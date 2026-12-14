"""Organization Admin/Owner check shared by the gateway settings endpoints."""

from rest_framework.permissions import SAFE_METHODS, BasePermission

from tfc.constants.levels import Level

GATEWAY_ADMIN_REQUIRED = (
    "Organization Admin or Owner role is required to change gateway settings."
)


def is_org_admin(user, org) -> bool:
    """Whether ``user`` is an Admin or Owner of the resolved ``org``.

    Checks the resolved ``org`` only and never falls back to
    ``user.organization`` or workspace-level roles.
    """
    if org is None or user is None or not getattr(user, "is_authenticated", False):
        return False
    get_membership_level = getattr(user, "get_membership_level", None)
    if get_membership_level is None:
        return False
    level = get_membership_level(org)
    return level is not None and level >= Level.ADMIN


class IsOrgAdminForGatewayWrites(BasePermission):
    """Reads stay open; every write needs organization Admin or Owner.

    Gateway configuration (providers, routing, guardrails, budgets, MCP)
    applies across the whole organization, so workspace-level write access
    must not be enough to change it.
    """

    message = GATEWAY_ADMIN_REQUIRED

    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return is_org_admin(
            getattr(request, "user", None), getattr(request, "organization", None)
        )
