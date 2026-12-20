"""Synthetic organizations for tests of the user an API key acts as."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from uuid import uuid4

from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context


def make_organization() -> Organization:
    clear_workspace_context()
    return Organization.objects.create(name=f"Synthetic org {uuid4().hex[:8]}")


def join(
    user: User, organization: Organization, *, level: int, active: bool = True
) -> OrganizationMembership:
    """Give ``user`` a membership of ``organization`` at ``level``."""
    return OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=Level.LEVEL_TO_ORG_STRING[level],
        level=level,
        is_active=active,
    )


def add_user(
    organization: Organization,
    *,
    level: int | None,
    active: bool = True,
    membership_active: bool = True,
    days_old: int = 0,
) -> User:
    """A user linked to ``organization``, created ``days_old`` days ago.

    With a ``level`` the user holds a membership of ``organization`` at that
    level, active only if ``membership_active``. Without one the user has only
    the legacy organization link and the owner role, and no membership row.
    """
    role = Level.LEVEL_TO_ORG_STRING[level] if level else OrganizationRoles.OWNER
    user = User.objects.create_user(
        email=f"synthetic-{uuid4().hex[:12]}@example.invalid",
        name="Synthetic User",
        organization=organization,
        organization_role=role,
        is_active=active,
    )
    if level is not None:
        join(user, organization, level=level, active=membership_active)
    User.objects.filter(pk=user.pk).update(
        created_at=timezone.now() - timedelta(days=days_old)
    )
    user.refresh_from_db()
    return user


def make_key(
    organization: Organization,
    created_by: User,
    *,
    key_type: str,
    user: User | None = None,
) -> OrgApiKey:
    """A key of ``key_type`` in a new default workspace of ``organization``."""
    workspace = Workspace.no_workspace_objects.create(
        name="Synthetic Workspace",
        organization=organization,
        created_by=created_by,
        is_active=True,
        is_default=True,
    )
    return OrgApiKey.no_workspace_objects.create(
        name=f"Synthetic {key_type} key",
        organization=organization,
        workspace=workspace,
        type=key_type,
        user=user,
    )


def user_key_tenant(
    *, key_type: str, active: bool, membership_active: bool = True
) -> tuple[OrgApiKey, User]:
    """A key bound to an owner of its organization.

    The owner's account is active only if ``active`` and their membership only
    if ``membership_active``; an inactive membership is a removed member.
    """
    organization = make_organization()
    user = add_user(
        organization,
        level=Level.OWNER,
        active=active,
        membership_active=membership_active,
    )
    return make_key(organization, user, key_type=key_type, user=user), user


def _owner_elsewhere(organization: Organization) -> User:
    """An owner of ``organization`` whose own organization is another one.

    That other organization has this user as its active owner.
    """
    user = add_user(make_organization(), level=Level.OWNER, days_old=4)
    join(user, organization, level=Level.OWNER)
    return user


def _member_elsewhere(organization: Organization) -> User:
    """A user linked to ``organization`` whose only membership is elsewhere."""
    user = add_user(organization, level=None, days_old=4)
    join(user, make_organization(), level=Level.OWNER)
    return user


def _later_members(organization: Organization) -> None:
    """Active members who joined after the earliest user, an Owner among them.

    A refused case adds them so that a rule moving past the earliest user
    would act as one of them instead of refusing the key.
    """
    add_user(organization, level=Level.OWNER, days_old=2)
    add_user(organization, level=Level.MEMBER, days_old=1)


def _earliest_member(organization: Organization) -> tuple[User, User | None]:
    admin = add_user(organization, level=Level.ADMIN, days_old=3)
    add_user(organization, level=Level.OWNER, days_old=2)
    return admin, admin


def _ignores_owner_linked_elsewhere(
    organization: Organization,
) -> tuple[User, User | None]:
    # An earlier Owner of the organization whose own organization is another
    # one is never the user the key acts as.
    first = _owner_elsewhere(organization)
    member = add_user(organization, level=Level.MEMBER, days_old=1)
    return first, member


def _refused_inactive_user(organization: Organization) -> tuple[User, User | None]:
    # A deactivated earliest Member, with a later Owner.
    first = add_user(organization, level=Level.MEMBER, active=False, days_old=3)
    _later_members(organization)
    return first, None


def _refused_inactive_membership(
    organization: Organization,
) -> tuple[User, User | None]:
    first = add_user(
        organization, level=Level.MEMBER, membership_active=False, days_old=3
    )
    _later_members(organization)
    return first, None


def _refused_deleted_membership(
    organization: Organization,
) -> tuple[User, User | None]:
    # no_workspace_objects already leaves out deleted rows, so this case also
    # passes without the explicit deleted=False filter; it keeps the rule if that
    # manager changes.
    first = add_user(organization, level=Level.MEMBER, days_old=3)
    OrganizationMembership.no_workspace_objects.filter(
        user=first, organization=organization
    ).update(deleted=True, deleted_at=timezone.now())
    _later_members(organization)
    return first, None


def _refused_without_membership(
    organization: Organization,
) -> tuple[User, User | None]:
    # A pre-membership account: the legacy link and owner role, no row.
    first = add_user(organization, level=None, days_old=3)
    _later_members(organization)
    return first, None


def _refused_membership_elsewhere(
    organization: Organization,
) -> tuple[User, User | None]:
    # The earliest linked user's only active membership is in another
    # organization.
    first = _member_elsewhere(organization)
    _later_members(organization)
    return first, None


def _owner_elsewhere_without_linked_user(
    organization: Organization,
) -> tuple[User, User | None]:
    # The only member's own organization is another one; with no linked user,
    # the system key falls back to the earliest active membership.
    owner = _owner_elsewhere(organization)
    return owner, owner


# Each case builds an organization's users and returns the user to create the
# key's workspace and the user the system key should act as (``None``: refused).
SYSTEM_KEY_CASES: dict[str, Callable[[Organization], tuple[User, User | None]]] = {
    "earliest_member": _earliest_member,
    "ignores_owner_linked_elsewhere": _ignores_owner_linked_elsewhere,
    "refused_inactive_user": _refused_inactive_user,
    "refused_inactive_membership": _refused_inactive_membership,
    "refused_deleted_membership": _refused_deleted_membership,
    "refused_without_membership": _refused_without_membership,
    "refused_membership_elsewhere": _refused_membership_elsewhere,
    "owner_elsewhere_without_linked_user": _owner_elsewhere_without_linked_user,
}

# The cases whose key acts as a Member with no workspace seat in the key's
# organization. Authentication marks such a request: it reaches only the
# routes named in accounts.no_workspace_access, and every other route answers
# the ``no_workspace_access`` refusal.
SEATLESS_SYSTEM_KEY_CASES = frozenset({"ignores_owner_linked_elsewhere"})


def system_key_tenant(case: str) -> tuple[OrgApiKey, User | None]:
    """A system key built for ``case`` and the user it should act as."""
    organization = make_organization()
    creator, expected = SYSTEM_KEY_CASES[case](organization)
    return make_key(organization, creator, key_type="system"), expected
