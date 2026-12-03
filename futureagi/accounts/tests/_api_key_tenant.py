"""Synthetic organizations for tests of the user an API key acts as."""

from __future__ import annotations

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


def add_user(
    organization: Organization,
    *,
    level: int | None,
    active: bool = True,
    days_old: int = 0,
) -> User:
    """A user of ``organization`` created ``days_old`` days ago.

    With a ``level`` the user holds an active membership at that level. Without
    one the user has only the legacy organization link and the owner role.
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
        OrganizationMembership.no_workspace_objects.create(
            user=user,
            organization=organization,
            role=role,
            level=level,
            is_active=True,
        )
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


def user_key_tenant(*, key_type: str, active: bool) -> tuple[OrgApiKey, User]:
    """A key bound to an owner whose account is active only if ``active``."""
    organization = make_organization()
    user = add_user(organization, level=Level.OWNER, active=active)
    return make_key(organization, user, key_type=key_type, user=user), user


def system_key_tenant(*, owner_active: bool) -> tuple[OrgApiKey, User]:
    """A system key and the newest owner of its organization.

    The earliest user is an active member and the next a deactivated owner, so
    neither the first user nor the first owner is the one the key acts as. The
    returned owner is active only if ``owner_active``.
    """
    organization = make_organization()
    member = add_user(organization, level=Level.MEMBER, days_old=3)
    add_user(organization, level=Level.OWNER, active=False, days_old=2)
    owner = add_user(organization, level=Level.OWNER, active=owner_active, days_old=1)
    return make_key(organization, member, key_type="system"), owner
