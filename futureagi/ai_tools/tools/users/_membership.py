"""Who the user tools count as a member of an organization."""

from typing import Any
from uuid import UUID

from django.db.models import F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce

from ai_tools.base import ToolContext, ToolResult

# The wording the REST routes that refuse a session support started for the
# user (key minting, switching and deleting, and the sign-in routes) give it.
SUPPORT_SESSION_MESSAGE = (
    "Sign in to the web app yourself to do this; a session started by support cannot"
)

ROSTER_ACCESS_DENIED_MESSAGE = "You do not have permission to perform this action."


def refuse_support_session(context: ToolContext) -> ToolResult | None:
    """The refusal for a session support started for the user, else None.

    Called before any read or write by the roster and profile tools
    (``list_users``, ``list_org_members``, ``list_workspace_members``,
    ``get_user``, ``get_user_permissions``), member-management tools
    (``add_workspace_member``, ``deactivate_user``, ``invite_users``,
    ``remove_user``, ``update_user_role``), and API-key mutation tools
    (``create_api_key``, ``revoke_api_key``). A context that does not say
    whether it is one (``support_session`` left unset) is refused as well:
    only an explicit ``False`` is let through.
    """
    if context.support_session is not False:
        return ToolResult.error(SUPPORT_SESSION_MESSAGE, error_code="PERMISSION_DENIED")
    return None


def roster_access_denied() -> ToolResult:
    return ToolResult.error(
        ROSTER_ACCESS_DENIED_MESSAGE, error_code="PERMISSION_DENIED"
    )


def has_org_membership(context: ToolContext) -> bool:
    """Whether the caller holds an active membership in ``context.organization``.

    Uses ``get_org_membership(..., organization=context.organization)``, the
    same resolver REST RBAC checks use, without legacy-role fallback.
    """
    if context.user is None or context.organization is None:
        return False
    from tfc.permissions.utils import get_org_membership

    membership = get_org_membership(context.user, organization=context.organization)
    return membership is not None


def has_org_admin_access(context: ToolContext) -> bool:
    """Whether the caller holds an active org Admin/Owner membership.

    Uses ``get_org_membership(..., organization=context.organization)``, the
    same resolver REST RBAC checks (``IsOrganizationAdmin`` and
    ``IsOrganizationAdminOrWorkspaceAdmin``) use, without legacy-role fallback.
    """
    if context.user is None or context.organization is None:
        return False
    from tfc.constants.levels import Level
    from tfc.permissions.utils import get_org_membership

    membership = get_org_membership(context.user, organization=context.organization)
    return bool(membership is not None and membership.level_or_legacy >= Level.ADMIN)


def resolve_target_workspace(
    context: ToolContext,
    workspace_id: UUID | None,
    *,
    is_org_admin: bool,
) -> tuple[Any, ToolResult | None]:
    """Resolve an active workspace in ``context.organization`` or return an error.

    Checks both explicit ``workspace_id`` and default ``context.workspace``
    against ``context.organization`` and ``is_active=True``.
    """
    from accounts.models.workspace import Workspace

    org = context.organization
    if org is None:
        return None, roster_access_denied()

    target_id = workspace_id
    if target_id is None:
        if context.workspace is None:
            return None, roster_access_denied()
        target_id = context.workspace.id

    workspace = Workspace.objects.filter(
        id=target_id,
        organization=org,
        is_active=True,
    ).first()
    if workspace is None:
        if workspace_id is not None and is_org_admin:
            return None, ToolResult.not_found("Workspace", str(workspace_id))
        return None, roster_access_denied()
    return workspace, None


def require_org_roster_access(context: ToolContext) -> ToolResult | None:
    """Refuse support sessions and callers below organization Admin/Owner."""
    refused = refuse_support_session(context)
    if refused is not None:
        return refused
    if not has_org_admin_access(context):
        return roster_access_denied()
    return None


def require_workspace_roster_access(
    context: ToolContext, workspace_id: UUID | None
) -> ToolResult | None:
    """Refuse support sessions and callers without Workspace Admin on ``workspace_id``.

    Organization Admins and Owners pass regardless of ``workspace_id`` so callers
    filtering ``list_users`` by a workspace outside the organization still get an
    empty result rather than an error.
    """
    refused = refuse_support_session(context)
    if refused is not None:
        return refused
    if has_org_admin_access(context):
        return None
    if context.user is None or context.organization is None or workspace_id is None:
        return roster_access_denied()

    from accounts.models.workspace import Workspace
    from tfc.constants.levels import Level
    from tfc.permissions.utils import get_effective_workspace_level

    workspace = Workspace.objects.filter(
        id=workspace_id,
        organization=context.organization,
        is_active=True,
    ).first()
    if workspace is None:
        return roster_access_denied()
    effective_level = get_effective_workspace_level(
        context.user, workspace.id, organization=context.organization
    )
    if effective_level is None or effective_level < Level.WORKSPACE_ADMIN:
        return roster_access_denied()
    return None


def _organization_id(organization):
    return getattr(organization, "pk", organization)


def org_member_user_ids(organization):
    """Ids of the users who are members of ``organization`` (an instance or id).

    The same rule as ``User.get_membership_level(organization) is not None``:
    an active, non-deleted membership of the organization, or, for an account
    with no membership row of any state (deleted rows included) for that
    organization, the legacy ``User.organization`` link. A removed member, whose
    row is inactive or deleted, is not a member whatever ``User.organization``
    still says. No organization has no members: the legacy link counts only
    when it names an organization.
    """
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User

    org_id = _organization_id(organization)
    if org_id is None:
        return User.objects.none().values("id")
    active = OrganizationMembership.no_workspace_objects.filter(
        organization_id=org_id, is_active=True
    ).values("user_id")
    with_any_row = OrganizationMembership._base_manager.filter(
        organization_id=org_id
    ).values("user_id")
    return User.objects.filter(
        Q(id__in=active) | (Q(organization_id=org_id) & ~Q(id__in=with_any_row))
    ).values("id")


def org_role_expression(organization):
    """A ``User`` annotation: the role in ``organization`` of a user who is a
    member of it, from the active membership, or the legacy role for a member
    through the legacy link. Not meaningful for users who are not members."""
    from accounts.models.organization_membership import OrganizationMembership

    role = OrganizationMembership.no_workspace_objects.filter(
        organization_id=_organization_id(organization),
        is_active=True,
        user_id=OuterRef("pk"),
    ).values("role")[:1]
    return Coalesce(Subquery(role), F("organization_role"))
