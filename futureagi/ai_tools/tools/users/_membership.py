"""Who the user tools count as a member of an organization."""

from uuid import UUID

from django.db.models import F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce

from ai_tools.base import ToolContext, ToolResult

# The wording the REST routes that refuse a session support started for the
# user (key minting, switching and deleting, and the sign-in routes) give it.
SUPPORT_SESSION_MESSAGE = (
    "Sign in to the web app yourself to do this; a session started by support cannot"
)

WORKSPACE_ROSTER_DENIED_MESSAGE = (
    "You do not have permission to list this workspace's members. "
    "Only Organization Admins and Workspace Admins of the workspace "
    "can list its members."
)

ORG_ROSTER_DENIED_MESSAGE = (
    "You do not have permission to view the organization's members. "
    "Only Owner or Admin roles can view organization members."
)


def refuse_support_session(context: ToolContext) -> ToolResult | None:
    """The refusal for a session support started for the user, else None.

    Every tool that reads or changes members, roles, invites, seats or API
    keys calls this first in ``execute``, before any read or write. A context
    that does not say whether it is one (``support_session`` left unset) is
    refused as well: only an explicit ``False`` is let through.
    """
    if context.support_session is not False:
        return ToolResult.error(SUPPORT_SESSION_MESSAGE, error_code="PERMISSION_DENIED")
    return None


def workspace_roster_denied() -> ToolResult:
    return ToolResult.error(
        WORKSPACE_ROSTER_DENIED_MESSAGE, error_code="PERMISSION_DENIED"
    )


def _has_org_admin_access(context: ToolContext) -> bool:
    if context.user is None or context.organization is None:
        return False
    from accounts.services.organization_access import is_organization_admin

    return is_organization_admin(context.user, context.organization)


def require_org_roster_access(context: ToolContext) -> ToolResult | None:
    """Refuse support sessions and callers below organization Admin/Owner."""
    refused = refuse_support_session(context)
    if refused is not None:
        return refused
    if not _has_org_admin_access(context):
        return ToolResult.error(
            ORG_ROSTER_DENIED_MESSAGE, error_code="PERMISSION_DENIED"
        )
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
    if _has_org_admin_access(context):
        return None
    if context.user is None or context.organization is None or workspace_id is None:
        return workspace_roster_denied()

    from accounts.models.workspace import Workspace
    from tfc.constants.levels import Level
    from tfc.permissions.utils import get_effective_workspace_level

    workspace = Workspace.objects.filter(
        id=workspace_id,
        organization=context.organization,
        is_active=True,
    ).first()
    if workspace is None:
        return workspace_roster_denied()
    effective_level = get_effective_workspace_level(
        context.user, workspace.id, organization=context.organization
    )
    if effective_level is None or effective_level < Level.WORKSPACE_ADMIN:
        return workspace_roster_denied()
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
