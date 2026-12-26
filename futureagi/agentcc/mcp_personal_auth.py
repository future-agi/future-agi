"""Individual principal authentication and permission checks for per-user MCP routes.

Keeps person-owned user/MCP keys and bearer sessions separate from service or
organization-wide API keys so shared system keys cannot impersonate an
individual member.
"""

from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.permissions import BasePermission

from accounts.api_key_policy import reject_if_retired
from accounts.authentication import (
    APIKeyAuthentication,
    _has_nul,
    get_org_api_key_for_secret,
)
from accounts.key_scopes import refuse_scoped_key_request
from accounts.middleware.require_2fa import enforce_org_2fa_for_request
from accounts.models import OrgApiKey, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.waitlist.gate import enforce_waitlist_gate

PERSON_KEY_TYPES = frozenset({"user", "mcp"})


def is_individual(user: object) -> bool:
    """Return whether ``user`` is a persisted, currently active person."""
    return (
        isinstance(user, User)
        and User.objects.filter(pk=user.pk, is_active=True).exists()
    )


def is_individual_member(
    user: object, org: object, *, allow_legacy: bool = True
) -> bool:
    """Return whether ``user`` is an active individual member of ``org``."""
    if org is None or not is_individual(user):
        return False
    assert isinstance(user, User)
    org_pk = getattr(org, "pk", None)
    if org_pk is None:
        return False
    # Include soft-deleted history: a removed member is not a legacy account.
    memberships = OrganizationMembership.all_objects.filter(
        user_id=user.pk, organization_id=org_pk
    )
    if memberships.filter(is_active=True, deleted=False).exists():
        return True
    return bool(
        allow_legacy
        and not memberships.exists()
        and User.objects.filter(pk=user.pk, organization_id=org_pk).exists()
    )


class PersonalConnectionAuthentication(APIKeyAuthentication):
    """Authenticate only an individual member for per-user MCP connect routes.

    Person-owned API keys (``user`` / ``mcp``) authenticate strictly as their own
    active member; system/org keys are refused with ``individual_required``.
    Own-account start and disconnect skip workspace DATA-write permission while
    preserving organization and workspace membership checks.
    """

    def _authenticate_key_pair(self, request, api_key: str, secret_key: str):
        if _has_nul(api_key, secret_key):
            raise AuthenticationFailed("Invalid API key")
        try:
            key = get_org_api_key_for_secret(
                OrgApiKey.no_workspace_objects.select_related(
                    "organization", "workspace", "user", "minted_by"
                ),
                api_key,
                secret_key,
            )
        except OrgApiKey.DoesNotExist as exc:
            raise AuthenticationFailed("Invalid API key") from exc
        self._reject_if_expired(key)
        reject_if_retired(key)
        if not key.enabled:
            raise AuthenticationFailed("Invalid API key")
        if key.type not in PERSON_KEY_TYPES:
            raise AuthenticationFailed(
                "Sign in as an individual to manage an account.",
                code="individual_required",
            )
        user = key.user
        if not is_individual_member(user, key.organization, allow_legacy=False):
            raise PermissionDenied(
                "Not a member of this organization.", code="not_member"
            )
        refuse_scoped_key_request(request, key)
        request.org_api_key = key
        self._bind_user_context(user)
        self._set_workspace_context(request, user)
        return user, None

    def _set_workspace_context(self, request, user):
        from agentcc.views.mcp_connect import MCPConnectStartView, MCPDisconnectView
        from tfc.middleware.workspace_context import set_workspace_context

        view = (getattr(request, "parser_context", None) or {}).get("view")
        own_start = (
            isinstance(view, MCPConnectStartView)
            and request.method == "POST"
            and isinstance(request.data, dict)
            and request.data.get("mode", "user") == "user"
        )
        own_disconnect = False
        if isinstance(view, MCPDisconnectView) and request.method == "DELETE":
            from agentcc.serializers.mcp_connect import MCPDisconnectQuerySerializer

            selector = MCPDisconnectQuerySerializer(data=request.query_params)
            own_disconnect = (
                not selector.is_valid() or selector.validated_data["mode"] == "user"
            )
        if not (own_start or own_disconnect):
            return super()._set_workspace_context(request, user)
        organization = self._resolve_organization(request, user)
        # The organization's own rules, in the order the parent class applies them.
        enforce_org_2fa_for_request(user, organization, request=request)
        enforce_waitlist_gate(request, organization)
        workspace = self._get_requested_workspace(request, user, organization)
        if not workspace:
            workspace = self._get_scoped_default_workspace(user, organization)
        if workspace and not self._user_has_workspace_access(user, workspace):
            raise PermissionDenied("Access denied to this workspace")
        request.workspace = workspace
        request.organization = organization
        set_workspace_context(workspace=workspace, organization=organization, user=user)

    def _resolve_organization(self, request, user):
        if not is_individual(user):
            raise PermissionDenied(
                "An individual is required.", code="individual_required"
            )
        key = getattr(request, "org_api_key", None)
        if key is not None and (
            key.type not in PERSON_KEY_TYPES or key.user_id != user.pk
        ):
            raise PermissionDenied(
                "An individual is required.", code="individual_required"
            )
        org = super()._resolve_organization(request, user)
        requested = request.headers.get("X-Organization-Id") or request.GET.get(
            "organization_id"
        )
        if requested and (org is None or str(org.pk) != requested):
            raise PermissionDenied(
                "Not a member of this organization.", code="not_member"
            )
        if not is_individual_member(user, org, allow_legacy=key is None):
            raise PermissionDenied(
                "Not a member of this organization.", code="not_member"
            )
        return org

    def _get_or_create_default_workspace(self, user, organization):  # type: ignore[override]
        return self._get_scoped_default_workspace(user, organization)


class IsIndividualPrincipal(BasePermission):
    """Require an active individual user, not an org/system API key."""

    message = "Sign in as an individual to manage an account."
    code = "individual_required"

    def has_permission(self, request, view) -> bool:
        key = getattr(request, "org_api_key", None)
        return is_individual(request.user) and (
            key is None
            or (key.type in PERSON_KEY_TYPES and key.user_id == request.user.pk)
        )
