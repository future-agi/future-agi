import hmac
from typing import TYPE_CHECKING

from rest_framework import status
from rest_framework.exceptions import ErrorDetail, PermissionDenied
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated

from agentcc.admin_token import insecure_admin_token_allowed, usable_admin_token
from agentcc.services.gateway_client import (
    AGENTCC_ADMIN_TOKEN,
    AGENTCC_ADMIN_TOKEN_PREVIOUS,
)
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import get_current_organization
from tfc.permissions.utils import VIEWER_READ_ONLY_CODE, viewer_denied_message
from tfc.utils.api_errors import build_error_envelope, error_details
from tfc.utils.refusals import RefusalError

GATEWAY_ADMIN_MESSAGE = (
    "Only an organization Owner or Admin can change the gateway's configuration."
)

# The refusal a Member or Viewer gets for a gateway config write. The same
# code and text for every object, existing, missing or another organization's:
# the role check runs before any lookup and names no object.
GATEWAY_ADMIN_ONLY = "GATEWAY_ADMIN_ONLY"
GATEWAY_ADMIN_CAUSE = (
    "Only Owners and Admins of this organization can change gateway settings."
)
GATEWAY_ADMIN_NEXT = "Ask an Owner or Admin of this organization to make the change."

AGENTCC_ALLOW_INSECURE_ADMIN_TOKEN = insecure_admin_token_allowed()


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


def _legacy_denied_body() -> dict:
    """The 403 body these writes returned before the refusal envelope: DRF's
    ``PermissionDenied(GATEWAY_ADMIN_MESSAGE)`` through the global handler."""
    data = {"detail": ErrorDetail(GATEWAY_ADMIN_MESSAGE, code="permission_denied")}
    return build_error_envelope(
        data,
        status_code=status.HTTP_403_FORBIDDEN,
        code="permission_denied",
        details=error_details(data),
    )


class GatewayAdminRefused(RefusalError, PermissionDenied):
    """403 GATEWAY_ADMIN_ONLY: a refusal, not an error. Still a
    ``PermissionDenied`` with the old message, so a caller catching that keeps
    working, and the response keeps every legacy field."""

    status_code = status.HTTP_403_FORBIDDEN

    def __init__(self):
        super().__init__(
            kind="auth",
            code=GATEWAY_ADMIN_ONLY,
            cause=GATEWAY_ADMIN_CAUSE,
            next=GATEWAY_ADMIN_NEXT,
            status=status.HTTP_403_FORBIDDEN,
            legacy=_legacy_denied_body(),
        )
        self.detail = ErrorDetail(GATEWAY_ADMIN_MESSAGE, code="permission_denied")


def require_gateway_admin(request) -> None:
    """Raise 403 GATEWAY_ADMIN_ONLY unless ``is_gateway_admin(request)``; for a
    view that checks inside an action rather than through
    ``permission_classes``."""
    if not is_gateway_admin(request):
        raise GatewayAdminRefused()


class IsOrgGatewayAdminRole(BasePermission):
    """The role check alone: True for an org Owner or Admin, False otherwise,
    never raising. For use inside a composed permission (``A | (B & this)``),
    where a raise would skip the other operands and DRF's own denial; such a
    route keeps DRF's default 403 body."""

    def has_permission(self, request, view):
        return is_gateway_admin(request)


class IsOrgGatewayAdmin(BasePermission):
    """Allow organization Owners and Admins to modify gateway configuration."""

    message = GATEWAY_ADMIN_MESSAGE

    def has_permission(self, request, view):
        return is_gateway_admin(request)


if TYPE_CHECKING:
    from rest_framework.views import APIView as _PermissionMixinBase
else:
    _PermissionMixinBase = object


class IsAdminToken(BasePermission):
    """Authenticate requests using the gateway admin token."""

    def has_permission(self, request, view):
        allow_insecure = insecure_admin_token_allowed()
        current = usable_admin_token(AGENTCC_ADMIN_TOKEN, allow_insecure)
        previous = usable_admin_token(AGENTCC_ADMIN_TOKEN_PREVIOUS, allow_insecure)
        auth = request.headers.get("Authorization", "")
        token = auth[7:].encode() if auth.startswith("Bearer ") else b""
        current_match = hmac.compare_digest(token, current.encode())
        previous_match = hmac.compare_digest(token, previous.encode())
        return bool(current and token) and (current_match or previous_match)


class IsStaffOrAdminToken(BasePermission):
    """A Future AGI staff user, or a caller holding the gateway admin token.

    The token is read from the ``Authorization`` header, which the default
    authentication class reads as a user token first: a view that takes the
    admin token sets ``authentication_classes`` that leave the header alone.
    """

    def has_permission(self, request, view):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated and user.is_staff:
            return True
        return IsAdminToken().has_permission(request, view)


class GatewayAdminActionsMixin(_PermissionMixinBase):
    """Adds ``IsOrgGatewayAdmin`` to the ViewSet actions named in
    ``gateway_admin_actions``; every other action keeps the view's
    ``permission_classes``."""

    gateway_admin_actions: frozenset[str] = frozenset()

    def get_permissions(self):
        permissions = list(super().get_permissions())
        # Schema generation builds views without an action.
        if getattr(self, "action", None) in self.gateway_admin_actions:
            permissions.append(IsOrgGatewayAdmin())
        return permissions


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

    code = VIEWER_READ_ONLY_CODE
    message = (
        "Changing gateway settings needs the Member role or above in the organization."
    )

    def has_permission(self, request, view):
        level = _organization_level(request)
        return level is not None and level >= Level.MEMBER


class IsOrganizationAdminOrAbove(BasePermission):
    """The user is an Admin or Owner of the request's organization."""

    code = VIEWER_READ_ONLY_CODE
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
# Owners, use IsOrganizationAdminOrAbove instead. The gateway's own
# configuration (the gateway, org-config and provider credential writes) also
# needs IsOrgGatewayAdmin, which those viewsets add in get_permissions.
GATEWAY_SETTINGS_WRITE_PERMISSION = IsOrganizationMemberOrAbove


class GatewaySettingsWritePermissionMixin(_PermissionMixinBase):
    """Reads keep the viewset's own permissions; every other method also needs
    GATEWAY_SETTINGS_WRITE_PERMISSION, read from this module on each request.

    List it first in the viewset's bases.
    """

    def get_permissions(self):
        permissions = list(super().get_permissions())
        if getattr(getattr(self, "request", None), "method", "") in SAFE_METHODS:
            return permissions
        other = [p for p in permissions if not isinstance(p, IsAuthenticated)]
        return [IsAuthenticated(), GATEWAY_SETTINGS_WRITE_PERMISSION(), *other]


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
