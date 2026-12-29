"""Regression tests for locked actor/target role updates, retryable serialization
conflicts, case-insensitive invite deduplication, and surviving cross-org invites.
"""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from django.db import OperationalError
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services import member_role_service
from accounts.views.rbac_views import (
    InviteCreateAPIView,
    WorkspaceMemberRoleUpdateAPIView,
)
from accounts.views.signup import update_user
from accounts.views.workspace_management import UserRoleUpdateAPIView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def _make_org_and_ws(suffix: str):
    org = Organization.objects.create(name=f"lock-invite-org-{suffix}")
    ws = Workspace.objects.create(
        name=f"default-{suffix}",
        display_name="Default",
        organization=org,
        is_default=True,
        is_active=True,
    )
    return org, ws


def _make_member(
    org: Organization,
    ws: Workspace | None,
    email: str,
    org_role: str,
    org_level: int,
    ws_level: int | None = None,
) -> User:
    user = User.objects.create(
        email=email,
        name=email.split("@")[0],
        organization=org,
        organization_role=org_role,
        is_active=True,
    )
    org_membership = OrganizationMembership.objects.create(
        user=user,
        organization=org,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    if ws is not None and ws_level is not None:
        WorkspaceMembership.no_workspace_objects.create(
            workspace=ws,
            user=user,
            organization_membership=org_membership,
            role=Level.to_ws_role(ws_level),
            level=ws_level,
            is_active=True,
        )
    return user


def test_workspace_member_role_update_refuses_deactivated_actor_under_lock():
    org, ws = _make_org_and_ws("ws-role-lock")
    actor = _make_member(
        org,
        ws,
        "ws-actor@example.com",
        OrganizationRoles.ADMIN,
        Level.ADMIN,
        Level.WORKSPACE_ADMIN,
    )
    target = _make_member(
        org,
        ws,
        "ws-target@example.com",
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        Level.WORKSPACE_MEMBER,
    )

    # Deactivate the actor in DB while keeping the in-memory request.user active,
    # simulating a concurrent deactivation right before row locks are taken.
    User.objects.filter(pk=actor.pk).update(is_active=False)

    factory = APIRequestFactory()
    req = factory.post(
        f"/accounts/workspace/{ws.id}/members/role/",
        {"user_id": str(target.id), "ws_level": Level.WORKSPACE_VIEWER},
        format="json",
    )
    force_authenticate(req, user=actor)
    req.organization = org
    req.workspace = ws

    resp = WorkspaceMemberRoleUpdateAPIView.as_view()(req, workspace_id=ws.id)
    assert resp.status_code == status.HTTP_403_FORBIDDEN

    seat = WorkspaceMembership.no_workspace_objects.get(workspace=ws, user=target)
    assert seat.level == Level.WORKSPACE_MEMBER


def test_update_user_enters_cooperative_writer_before_locks_and_rechecks_actor():
    org, ws = _make_org_and_ws("update-user-lock")
    owner = _make_member(
        org,
        ws,
        "owner-upd@example.com",
        OrganizationRoles.OWNER,
        Level.OWNER,
        Level.WORKSPACE_ADMIN,
    )
    target = _make_member(
        org,
        ws,
        "target-upd@example.com",
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        Level.WORKSPACE_MEMBER,
    )

    events: list[str] = []
    real_lock = member_role_service.lock_member_role_rows

    @contextmanager
    def tracked_writer():
        events.append("writer_enter")
        yield
        events.append("writer_exit")

    def tracked_lock(*args, **kwargs):
        events.append("lock_rows")
        return real_lock(*args, **kwargs)

    factory = APIRequestFactory()
    req = factory.post(
        "/accounts/update-user/",
        {"user_id": str(target.id), "organization_role": OrganizationRoles.ADMIN},
        format="json",
    )
    force_authenticate(req, user=owner)
    req.organization = org
    req.workspace = ws

    with (
        patch(
            "tracer.services.derived_metrics.pg_response_hooks.cooperative_pg_response_writer",
            tracked_writer,
        ),
        patch(
            "accounts.services.member_role_service.lock_member_role_rows",
            side_effect=tracked_lock,
        ),
    ):
        resp = update_user(req)

    assert resp.status_code == status.HTTP_200_OK
    assert events.index("writer_enter") < events.index("lock_rows")

    # A concurrently deactivated actor must be refused under lock.
    User.objects.filter(pk=owner.pk).update(is_active=False)
    req2 = factory.post(
        "/accounts/update-user/",
        {"user_id": str(target.id), "organization_role": OrganizationRoles.MEMBER},
        format="json",
    )
    force_authenticate(req2, user=owner)
    req2.organization = org
    req2.workspace = ws
    resp2 = update_user(req2)
    assert resp2.status_code == status.HTTP_403_FORBIDDEN
    target.refresh_from_db()
    assert target.organization_role == OrganizationRoles.ADMIN


@pytest.mark.parametrize("sqlstate", ["40P01", "40001"])
def test_user_role_update_retries_deadlock_and_serialization_failure(sqlstate):
    org, ws = _make_org_and_ws(f"retry-{sqlstate}")
    owner = _make_member(
        org,
        ws,
        f"owner-{sqlstate}@example.com",
        OrganizationRoles.OWNER,
        Level.OWNER,
        Level.WORKSPACE_ADMIN,
    )
    target = _make_member(
        org,
        ws,
        f"target-{sqlstate}@example.com",
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        Level.WORKSPACE_MEMBER,
    )

    class _FakePgErr(Exception):
        def __init__(self, code: str):
            super().__init__(code)
            self.sqlstate = code

    real_apply = UserRoleUpdateAPIView._apply_role_update_locked
    attempts = [0]

    def flaky_apply(self, **kwargs):
        attempts[0] += 1
        if attempts[0] == 1:
            err = OperationalError(f"simulated {sqlstate}")
            err.__cause__ = _FakePgErr(sqlstate)
            raise err
        return real_apply(self, **kwargs)

    client = APIClient()
    client.force_authenticate(user=owner)
    with patch.object(
        UserRoleUpdateAPIView,
        "_apply_role_update_locked",
        autospec=True,
        side_effect=flaky_apply,
    ):
        resp = client.post(
            "/accounts/user/role/update/",
            {
                "user_id": str(target.id),
                "new_role": OrganizationRoles.ADMIN,
                "workspace_id": str(ws.id),
            },
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org.id),
            HTTP_X_WORKSPACE_ID=str(ws.id),
        )

    assert resp.status_code == status.HTTP_200_OK, resp.json()
    assert attempts[0] == 2


def test_user_role_update_sees_concurrent_actor_demotion_under_lock():
    org, ws = _make_org_and_ws("contended-actor")
    admin = _make_member(
        org,
        ws,
        "contended-admin@example.com",
        OrganizationRoles.ADMIN,
        Level.ADMIN,
        Level.WORKSPACE_ADMIN,
    )
    target = _make_member(
        org,
        ws,
        "contended-target@example.com",
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.VIEWER,
        Level.WORKSPACE_VIEWER,
    )

    # Demote the actor in DB right before the locked decision runs.
    OrganizationMembership.objects.filter(user=admin, organization=org).update(
        role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )

    client = APIClient()
    client.force_authenticate(user=admin)
    resp = client.post(
        "/accounts/user/role/update/",
        {
            "user_id": str(target.id),
            "new_role": OrganizationRoles.MEMBER,
            "workspace_id": str(ws.id),
        },
        format="json",
        HTTP_X_ORGANIZATION_ID=str(org.id),
        HTTP_X_WORKSPACE_ID=str(ws.id),
    )
    assert resp.status_code == status.HTTP_403_FORBIDDEN


def test_invite_create_mixed_case_stored_email_reuses_single_pending_invite():
    org, ws = _make_org_and_ws("mixed-case-invite")
    admin = _make_member(
        org,
        ws,
        "inviter-mixed@example.com",
        OrganizationRoles.ADMIN,
        Level.ADMIN,
        Level.WORKSPACE_ADMIN,
    )
    mixed_email = "Mixed.Case@Example.com"
    existing_user = User.objects.create(
        email=mixed_email,
        name="Mixed",
        organization=org,
        invited_by=admin,
        is_active=False,
    )
    OrganizationMembership.objects.create(
        user=existing_user,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    existing_invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=mixed_email.lower(),
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(ws.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=admin,
        accepted_by=existing_user,
    )

    factory = APIRequestFactory()
    req = factory.post(
        "/accounts/organization/invite/",
        {
            "emails": [mixed_email.lower()],
            "org_level": Level.MEMBER,
            "workspace_access": [
                {"workspace_id": str(ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
        },
        format="json",
    )
    force_authenticate(req, user=admin)
    req.organization = org
    req.workspace = ws

    resp = InviteCreateAPIView.as_view()(req)
    assert resp.status_code == status.HTTP_200_OK

    pending = list(
        OrganizationInvite.objects.filter(
            organization=org,
            target_email__iexact=mixed_email,
            status=InviteStatus.PENDING,
        )
    )
    assert len(pending) == 1
    assert pending[0].pk == existing_invite.pk
    mem = OrganizationMembership.all_objects.get(user=existing_user, organization=org)
    assert mem.is_active is False


def test_deleted_never_joined_invitee_surviving_other_org_invite_accepts_cleanly():
    org1, ws1 = _make_org_and_ws("del-inv-1")
    org2, ws2 = _make_org_and_ws("del-inv-2")
    inviter1 = _make_member(
        org1,
        ws1,
        "inviter1@example.com",
        OrganizationRoles.OWNER,
        Level.OWNER,
        Level.WORKSPACE_ADMIN,
    )
    inviter2 = _make_member(
        org2,
        ws2,
        "inviter2@example.com",
        OrganizationRoles.OWNER,
        Level.OWNER,
        Level.WORKSPACE_ADMIN,
    )
    invitee_email = "surviving-invitee@example.com"
    never_joined = User.objects.create(
        email=invitee_email,
        name="Never Joined",
        organization=org1,
        invited_by=inviter1,
        is_active=False,
    )
    OrganizationInvite.objects.create(
        organization=org1,
        target_email=invitee_email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(ws1.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=inviter1,
        accepted_by=never_joined,
    )
    surviving_invite = OrganizationInvite.objects.create(
        organization=org2,
        target_email=invitee_email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(ws2.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=inviter2,
        accepted_by=never_joined,
    )

    # Delete the never-joined account and its first inviter.
    never_joined.delete()
    inviter1.delete()

    surviving_invite.refresh_from_db()
    assert surviving_invite.status == InviteStatus.CANCELLED
