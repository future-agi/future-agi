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


def _earliest_member(organization: Organization) -> tuple[User, User | None]:
    admin = add_user(organization, level=Level.ADMIN, days_old=3)
    add_user(organization, level=Level.OWNER, days_old=2)
    return admin, admin


def _skips_inactive_user(organization: Organization) -> tuple[User, User | None]:
    # The next earliest member acts, although a later owner exists.
    first = add_user(organization, level=Level.OWNER, active=False, days_old=3)
    member = add_user(organization, level=Level.MEMBER, days_old=2)
    add_user(organization, level=Level.OWNER, days_old=1)
    return first, member


def _skips_owner_linked_elsewhere(
    organization: Organization,
) -> tuple[User, User | None]:
    first = _owner_elsewhere(organization)
    member = add_user(organization, level=Level.MEMBER, days_old=1)
    return first, member


def _skips_inactive_membership(
    organization: Organization,
) -> tuple[User, User | None]:
    first = add_user(
        organization, level=Level.OWNER, membership_active=False, days_old=3
    )
    member = add_user(organization, level=Level.MEMBER, days_old=1)
    return first, member


def _skips_membership_elsewhere(
    organization: Organization,
) -> tuple[User, User | None]:
    first = _member_elsewhere(organization)
    member = add_user(organization, level=Level.MEMBER, days_old=1)
    return first, member


def _refused_without_active_member(
    organization: Organization,
) -> tuple[User, User | None]:
    first = add_user(organization, level=Level.OWNER, active=False, days_old=6)
    add_user(organization, level=Level.OWNER, membership_active=False, days_old=5)
    _owner_elsewhere(organization)
    _member_elsewhere(organization)
    # A pre-membership account: the legacy link and owner role, no row.
    add_user(organization, level=None, days_old=3)
    soft_deleted = add_user(organization, level=Level.OWNER, days_old=2)
    OrganizationMembership.no_workspace_objects.filter(
        user=soft_deleted, organization=organization
    ).update(deleted=True, deleted_at=timezone.now())
    return first, None


# Each case builds an organization's users and returns the user to create the
# key's workspace and the user the system key should act as (``None``: refused).
SYSTEM_KEY_CASES: dict[str, Callable[[Organization], tuple[User, User | None]]] = {
    "earliest_member": _earliest_member,
    "skips_inactive_user": _skips_inactive_user,
    "skips_owner_linked_elsewhere": _skips_owner_linked_elsewhere,
    "skips_inactive_membership": _skips_inactive_membership,
    "skips_membership_elsewhere": _skips_membership_elsewhere,
    "refused_without_active_member": _refused_without_active_member,
}


def system_key_tenant(case: str) -> tuple[OrgApiKey, User | None]:
    """A system key built for ``case`` and the user it should act as."""
    organization = make_organization()
    creator, expected = SYSTEM_KEY_CASES[case](organization)
    return make_key(organization, creator, key_type="system"), expected
