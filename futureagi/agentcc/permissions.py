import hmac

from rest_framework import status
from rest_framework.exceptions import ErrorDetail, PermissionDenied
from rest_framework.permissions import BasePermission

from agentcc.admin_token import insecure_admin_token_allowed, usable_admin_token
from agentcc.services.gateway_client import AGENTCC_ADMIN_TOKEN
from tfc.constants.levels import Level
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


class IsAdminToken(BasePermission):
    """Authenticate requests using the gateway admin token.

    A token the gateway's policy refuses (empty, short, published, a
    placeholder) counts as no token, so every request is denied: these
    endpoints return every org's provider credentials, key hashes and spend.
    """

    def has_permission(self, request, view):
        expected = usable_admin_token(
            AGENTCC_ADMIN_TOKEN, AGENTCC_ALLOW_INSECURE_ADMIN_TOKEN
        )
        if not expected:
            return False
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
            # As bytes: compare_digest refuses a str with a non-ASCII
            # character (a header value is latin-1 text), which was a 500.
            return bool(token) and hmac.compare_digest(
                token.encode(), expected.encode()
            )
        return False


def may_change_gateway(user, organization) -> bool:
    """Whether ``user`` is an Owner or Admin of ``organization``: may change
    what the gateway spends, routes or enforces for it, MCP's organization
    switch included. The gateway admin check and the rule that lets a
    connector save turn MCP on (``connector_catalog.mcp_turn_on``) are this
    one test."""
    if user is None or not user.is_authenticated or organization is None:
        return False
    level = user.get_membership_level(organization)
    return level is not None and level >= Level.ADMIN


def is_gateway_admin(request) -> bool:
    """Whether the user is an Owner or Admin of the organization the request
    acts on (``request.organization``), not of their home organization."""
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
    """Org Owner or Admin: may change what the gateway spends, routes or
    enforces. The console shows these controls to the same roles.

    A signed-in user without the role gets the GATEWAY_ADMIN_ONLY refusal
    (raised here, so every view using this class answers the same body); a
    request with no user is left to DRF, which answers it as unauthenticated.
    Do not compose it with ``|`` or ``&``; use ``IsOrgGatewayAdminRole`` there.
    """

    message = GATEWAY_ADMIN_MESSAGE

    def has_permission(self, request, view):
        if is_gateway_admin(request):
            return True
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            raise GatewayAdminRefused()
        return False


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


class GatewayAdminActionsMixin:
    """Adds ``IsOrgGatewayAdmin`` to the ViewSet actions named in
    ``gateway_admin_actions``; every other action keeps the view's
    ``permission_classes``."""

    gateway_admin_actions: frozenset[str] = frozenset()

    def get_permissions(self):
        permissions = super().get_permissions()
        # Schema generation builds views without an action.
        if getattr(self, "action", None) in self.gateway_admin_actions:
            permissions.append(IsOrgGatewayAdmin())
        return permissions
