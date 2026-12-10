"""
A soft-deleted membership can sit beside a live one for the same user and
organization (the unique constraint covers live rows only). Invite accept and
the target-user rank check must pick the live row instead of raising.
"""

from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from rest_framework.request import Request as DRFRequest
from rest_framework.test import APIRequestFactory

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.permissions.rbac import CanManageTargetUser

User = get_user_model()

factory = APIRequestFactory()


@pytest.fixture(autouse=True)
def _clear_context():
    yield
    clear_workspace_context()


@pytest.fixture
def org(db):
    return Organization.objects.create(name="Tomb Org", display_name="Tomb Org")


def _make_user(org, email, role, level):
    user = User.objects.create_user(
        email=email,
        password="testpass123",
        name=email.split("@")[0],
        organization=org,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=role,
        level=level,
        is_active=True,
    )
    return user


def _add_tombstone(user, org, role, level):
    return OrganizationMembership.all_objects.create(
        user=user,
        organization=org,
        role=role,
        level=level,
        is_active=False,
        deleted=True,
    )


def _invite(org, email, level, invited_by):
    return OrganizationInvite.objects.create(
        organization=org,
        target_email=email,
        level=level,
        invited_by=invited_by,
        status=InviteStatus.PENDING,
    )


def _rows(user, org):
    return OrganizationMembership.all_objects.filter(user=user, organization=org)


@pytest.mark.django_db
class TestAcceptWithTombstoneBesideLive:
    def test_applies_invite_to_live_row_and_leaves_tombstone(self, org):
        inviter = _make_user(org, "own1@test.com", OrganizationRoles.OWNER, Level.OWNER)
        user = _make_user(org, "u1@test.com", OrganizationRoles.MEMBER, Level.MEMBER)
        live_id = _rows(user, org).get(deleted=False).id
        tomb = _add_tombstone(user, org, OrganizationRoles.OWNER, Level.OWNER)

        invite = _invite(org, user.email, Level.ADMIN, inviter)
        invite.accept(user)

        live = _rows(user, org).get(deleted=False)
        assert live.id == live_id
        assert live.level == Level.ADMIN
        assert live.invited_by_id == inviter.id
        assert _rows(user, org).count() == 2
        tomb.refresh_from_db()
        assert tomb.deleted is True
        assert tomb.level == Level.OWNER
        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED

    def test_does_not_revive_tombstone_when_live_exists(self, org):
        inviter = _make_user(org, "own2@test.com", OrganizationRoles.OWNER, Level.OWNER)
        user = _make_user(
            org, "u2@test.com", OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER
        )
        tomb = _add_tombstone(user, org, OrganizationRoles.OWNER, Level.OWNER)

        _invite(org, user.email, Level.MEMBER, inviter).accept(user)

        tomb.refresh_from_db()
        assert tomb.deleted is True
        assert tomb.is_active is False
        assert _rows(user, org).filter(deleted=False).count() == 1

    def test_only_tombstone_is_restored(self, org):
        inviter = _make_user(org, "own3@test.com", OrganizationRoles.OWNER, Level.OWNER)
        user = User.objects.create_user(
            email="u3@test.com",
            password="testpass123",
            name="u3",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
        )
        tomb = _add_tombstone(
            user, org, OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER
        )

        _invite(org, user.email, Level.MEMBER, inviter).accept(user)

        tomb.refresh_from_db()
        assert tomb.deleted is False
        assert tomb.deleted_at is None
        assert tomb.is_active is True
        assert tomb.level == Level.MEMBER
        assert _rows(user, org).count() == 1

    def test_no_row_creates_one(self, org):
        inviter = _make_user(org, "own4@test.com", OrganizationRoles.OWNER, Level.OWNER)
        user = User.objects.create_user(
            email="u4@test.com",
            password="testpass123",
            name="u4",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
        )

        _invite(org, user.email, Level.ADMIN, inviter).accept(user)

        row = _rows(user, org).get()
        assert row.deleted is False
        assert row.level == Level.ADMIN
        assert row.role == Level.to_org_string(Level.ADMIN)


@pytest.mark.django_db
class TestCanManageTargetUserWithTombstone:
    def _check(self, actor, target, org):
        wsgi_req = factory.get("/test/")
        req = DRFRequest(wsgi_req)
        req.user = actor
        set_workspace_context(organization=org, user=actor)
        view = SimpleNamespace(kwargs={"user_id": str(target.id)})
        return CanManageTargetUser().has_permission(req, view)

    def test_live_member_ranks_below_admin_despite_owner_tombstone(self, org):
        actor = _make_user(org, "adm1@test.com", OrganizationRoles.ADMIN, Level.ADMIN)
        target = _make_user(org, "t1@test.com", OrganizationRoles.MEMBER, Level.MEMBER)
        _add_tombstone(target, org, OrganizationRoles.OWNER, Level.OWNER)

        assert self._check(actor, target, org) is True

    def test_live_admin_blocks_admin_despite_member_tombstone(self, org):
        actor = _make_user(org, "adm2@test.com", OrganizationRoles.ADMIN, Level.ADMIN)
        target = _make_user(org, "t2@test.com", OrganizationRoles.ADMIN, Level.ADMIN)
        _add_tombstone(target, org, OrganizationRoles.MEMBER, Level.MEMBER)

        assert self._check(actor, target, org) is False

    def test_lone_tombstone_is_still_ranked(self, org):
        actor = _make_user(org, "adm3@test.com", OrganizationRoles.ADMIN, Level.ADMIN)
        target = User.objects.create_user(
            email="t3@test.com",
            password="testpass123",
            name="t3",
            organization=org,
            organization_role=OrganizationRoles.OWNER,
        )
        _add_tombstone(target, org, OrganizationRoles.OWNER, Level.OWNER)

        assert self._check(actor, target, org) is False
