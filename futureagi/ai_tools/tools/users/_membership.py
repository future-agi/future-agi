"""Who the user tools count as a member of an organization."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, ClassVar
from uuid import UUID

from django.db.models import F, OuterRef, Subquery
from django.db.models.functions import Coalesce

from accounts.services.workspace_members import org_member_user_ids
from ai_tools.base import BaseTool, ToolContext, ToolResult

if TYPE_CHECKING:
    from accounts.models.organization import Organization
    from accounts.models.user import User

__all__ = [
    "SUPPORT_SESSION_MESSAGE",
    "ids_in_another_organization",
    "org_member_user_ids",
    "org_role_expression",
    "refuse_support_session",
]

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


class ForOrganizationAdmins(BaseTool):
    """A tool that only an Owner or Admin of the organization may use.

    The same check stands before the question to the person and in the call itself, so
    nobody is asked to agree to what they may not do.
    """

    refused_to_others: ClassVar[str]

    def refusal_to(self, context: ToolContext) -> ToolResult | None:
        from accounts.services.organization_access import is_organization_admin

        refused = refuse_support_session(context)
        if refused is not None:
            return refused
        if not is_organization_admin(context.user, context.organization):
            return ToolResult.error(
                self.refused_to_others, error_code="PERMISSION_DENIED"
            )
        return None

    def refusal_before_run(
        self, raw_params: dict | None, context: ToolContext
    ) -> ToolResult | None:
        refused = super().refusal_before_run(raw_params, context)
        return refused if refused is not None else self.refusal_to(context)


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


# An older account can belong to an organization through the link on the account alone.
_COUNTS_THE_LINK = frozenset({"remove_user"})


def ids_in_another_organization(
    tool_name: str, users: Iterable[User], organization: Organization
) -> set[UUID]:
    """Those of ``users`` whose account stays on when ``tool_name`` takes them out of
    ``organization``. Anybody else can no longer sign in afterwards.

    The tools decide by this, and Falcon's question before them says it.
    """
    from accounts.models.organization_membership import OrganizationMembership

    users = list(users)
    members = OrganizationMembership.no_workspace_objects.filter(
        user__in=users, is_active=True
    ).exclude(organization=organization)
    found = set(members.values_list("user_id", flat=True))
    if tool_name in _COUNTS_THE_LINK:
        here = (None, organization.id)
        found |= {user.pk for user in users if user.organization_id not in here}
    return found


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
