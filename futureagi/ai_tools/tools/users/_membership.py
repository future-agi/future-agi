"""Who the user tools count as a member of an organization."""

from django.db.models import F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce

from ai_tools.base import ToolContext, ToolResult

# The wording the REST routes that refuse a session support started for the
# user (key minting, switching and deleting, and the sign-in routes) give it.
SUPPORT_SESSION_MESSAGE = (
    "Sign in to the web app yourself to do this; a session started by support cannot"
)


def refuse_support_session(context: ToolContext) -> ToolResult | None:
    """The refusal for a session support started for the user, else None.

    Every tool that changes members, roles, invites, seats or API keys calls
    this first in ``execute``, before any read or write. Of the REST routes,
    those that invite, change a role, or mint, switch or delete a key turn
    such a session away too; the others are not guarded here. A context that
    does not say whether it is one (``support_session`` left unset) is
    refused as well: only an explicit ``False`` is let through.
    """
    if context.support_session is not False:
        return ToolResult.error(SUPPORT_SESSION_MESSAGE, error_code="PERMISSION_DENIED")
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
