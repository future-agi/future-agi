"""Tests verifying WorkspaceMembershipView.post shares one locked membership snapshot."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.urls import reverse

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.views import workspace as workspace_views
from accounts.views.workspace import WorkspaceMembershipView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


class _ChainStub:
    """Records select_for_update calls and returns fixed rows."""

    def __init__(self, rows, lock_log: list[str], label: str) -> None:
        self._rows = list(rows)
        self._lock_log = lock_log
        self._label = label

    def select_for_update(self, *args, **kwargs):
        self._lock_log.append(self._label)
        return self

    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def values_list(self, field: str, flat: bool = False):
        return [getattr(r, field) for r in self._rows]

    def __iter__(self):
        return iter(self._rows)


def test_lock_member_targets_acquires_canonical_lock_order_and_classifies_rows(
    monkeypatch,
):
    """_lock_member_targets locks User -> OrganizationInvite -> OrganizationMembership -> WorkspaceMembership."""
    org = SimpleNamespace(pk=uuid.uuid4(), id=None)
    org.id = org.pk
    ws = SimpleNamespace(pk=uuid.uuid4(), id=None)
    ws.id = ws.pk

    active_uid = uuid.uuid4()
    removed_uid = uuid.uuid4()
    legacy_uid = uuid.uuid4()
    other_org_uid = uuid.uuid4()

    active_user = SimpleNamespace(
        pk=active_uid, id=active_uid, email="Active@Example.com", organization_id=org.pk
    )
    removed_user = SimpleNamespace(
        pk=removed_uid,
        id=removed_uid,
        email="removed@example.com",
        organization_id=org.pk,
    )
    legacy_user = SimpleNamespace(
        pk=legacy_uid, id=legacy_uid, email="legacy@example.com", organization_id=org.pk
    )
    other_org_user = SimpleNamespace(
        pk=other_org_uid,
        id=other_org_uid,
        email="member-via-m2m@example.com",
        organization_id=uuid.uuid4(),
    )

    tombstone_active = SimpleNamespace(
        pk=uuid.uuid4(),
        user_id=active_uid,
        is_active=False,
        deleted=True,
        level_or_legacy=Level.VIEWER,
    )
    live_active = SimpleNamespace(
        pk=uuid.uuid4(),
        user_id=active_uid,
        is_active=True,
        deleted=False,
        level_or_legacy=Level.MEMBER,
    )
    tombstone_removed = SimpleNamespace(
        pk=uuid.uuid4(),
        user_id=removed_uid,
        is_active=False,
        deleted=True,
        level_or_legacy=Level.MEMBER,
    )
    m2m_active = SimpleNamespace(
        pk=uuid.uuid4(),
        user_id=other_org_uid,
        is_active=True,
        deleted=False,
        level_or_legacy=Level.ADMIN,
    )

    lock_log: list[str] = []
    users = [active_user, removed_user, legacy_user, other_org_user]
    memberships = [tombstone_active, live_active, tombstone_removed, m2m_active]

    user_mgr = _ChainStub(users, lock_log, "user")
    org_mem_live_mgr = _ChainStub([live_active, m2m_active], lock_log, "org_mem_live")
    org_mem_all_mgr = _ChainStub(memberships, lock_log, "org_mem_all")
    ws_mem_mgr = _ChainStub([], lock_log, "ws_mem")

    monkeypatch.setattr(workspace_views, "User", SimpleNamespace(objects=user_mgr))
    monkeypatch.setattr(
        workspace_views,
        "OrganizationMembership",
        SimpleNamespace(
            no_workspace_objects=org_mem_live_mgr,
            all_objects=org_mem_all_mgr,
        ),
    )
    monkeypatch.setattr(
        workspace_views,
        "WorkspaceMembership",
        SimpleNamespace(_base_manager=ws_mem_mgr),
    )
    invites_of: list = []

    def _pending_for(account):
        invites_of.append(account.pk)
        return _ChainStub([], lock_log, "invite")

    monkeypatch.setattr(
        workspace_views,
        "OrganizationInvite",
        SimpleNamespace(pending_for=_pending_for),
    )

    view = WorkspaceMembershipView()
    locked = view._lock_member_targets(
        org,
        ws,
        [
            "active@example.com",
            "removed@example.com",
            "legacy@example.com",
            "member-via-m2m@example.com",
        ],
    )

    # Invitations are read only for accounts with no active membership here.
    assert invites_of == [removed_uid, legacy_uid]
    assert lock_log == ["user", "invite", "invite", "org_mem_all", "ws_mem"]
    assert locked.target_ids == {active_uid, removed_uid, legacy_uid, other_org_uid}
    assert locked.org_users_by_email["active@example.com"] is active_user
    assert locked.org_users_by_email["removed@example.com"] is removed_user
    assert locked.org_users_by_email["legacy@example.com"] is legacy_user
    assert "member-via-m2m@example.com" not in locked.org_users_by_email
    assert (
        locked.active_org_memberships_by_email["member-via-m2m@example.com"]
        is m2m_active
    )
    assert removed_uid in locked.removed_org_member_ids
    assert active_uid not in locked.removed_org_member_ids
    assert legacy_uid not in locked.removed_org_member_ids
    assert locked.live_org_memberships == [live_active, m2m_active]


def test_sub_admin_grant_refusal_reuses_locked_targets_without_requerying(monkeypatch):
    """When locked_targets is supplied, _sub_admin_grant_refusal reads only that snapshot."""
    org = SimpleNamespace(pk=uuid.uuid4())
    ws = SimpleNamespace(id=uuid.uuid4())
    admin_uid = uuid.uuid4()

    def _boom(*args, **kwargs):
        raise AssertionError(
            "unexpected unlocked query when locked_targets was supplied"
        )

    monkeypatch.setattr(
        workspace_views, "User", SimpleNamespace(objects=SimpleNamespace(filter=_boom))
    )
    monkeypatch.setattr(
        workspace_views,
        "OrganizationMembership",
        SimpleNamespace(no_workspace_objects=SimpleNamespace(filter=_boom)),
    )

    locked = workspace_views._LockedMemberTargets(
        target_ids={admin_uid},
        users_by_id={
            admin_uid: SimpleNamespace(pk=admin_uid, email="boss@example.com")
        },
        org_users_by_email={},
        live_org_memberships=[
            SimpleNamespace(
                user_id=admin_uid,
                is_active=True,
                deleted=False,
                level_or_legacy=Level.ADMIN,
            )
        ],
        active_org_memberships_by_email={},
        removed_org_member_ids=frozenset(),
    )

    view = WorkspaceMembershipView()
    view._gm = MagicMock()
    view._gm.forbidden_response.side_effect = lambda msg: ("FORBIDDEN", msg)
    monkeypatch.setattr(workspace_views, "get_error_message", lambda code: code)

    refusal = view._sub_admin_grant_refusal(
        org,
        ws,
        [{"email": "boss@example.com", "role": OrganizationRoles.WORKSPACE_MEMBER}],
        locked_targets=locked,
    )

    assert refusal == ("FORBIDDEN", "WS_ROLE_MODIFY_FORBIDDEN")


def test_sub_admin_grant_refusal_rejects_ws_admin_role_before_locking(monkeypatch):
    """A workspace admin requesting WORKSPACE_ADMIN is refused before touching row locks."""
    org = SimpleNamespace(pk=uuid.uuid4())
    ws = SimpleNamespace(id=uuid.uuid4())

    view = WorkspaceMembershipView()
    view._gm = MagicMock()
    view._gm.forbidden_response.side_effect = lambda msg: ("FORBIDDEN", msg)
    monkeypatch.setattr(workspace_views, "get_error_message", lambda code: code)
    monkeypatch.setattr(
        view,
        "_lock_member_targets",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not lock")),
    )

    refusal = view._sub_admin_grant_refusal(
        org,
        ws,
        [{"email": "member@example.com", "role": OrganizationRoles.WORKSPACE_ADMIN}],
    )

    assert refusal == ("FORBIDDEN", "WS_ROLE_ASSIGN_FORBIDDEN")


def test_lock_member_targets_empty_emails_skips_queries(monkeypatch):
    """Empty email lists return an empty locked snapshot without hitting the database."""
    org = SimpleNamespace(pk=uuid.uuid4())
    ws = SimpleNamespace(id=uuid.uuid4())

    def _boom(*args, **kwargs):
        raise AssertionError("should not query for empty emails")

    monkeypatch.setattr(
        workspace_views, "User", SimpleNamespace(objects=SimpleNamespace(filter=_boom))
    )

    view = WorkspaceMembershipView()
    locked = view._lock_member_targets(org, ws, [])

    assert locked.target_ids == set()
    assert locked.org_users_by_email == {}
    assert locked.removed_org_member_ids == frozenset()


@pytest.mark.django_db
def test_post_members_refuses_removed_org_member_using_locked_state(api_client):
    """A user whose org membership is soft-deleted is refused on POST /members/."""
    org = Organization.objects.create(name="Locked State Org")
    owner = User.objects.create_user(
        email="owner-lock@example.com",
        password="testpassword123",
        name="Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name="Default WS",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    removed = User.objects.create_user(
        email="removed-lock@example.com",
        password="testpassword123",
        name="Removed Member",
        organization=org,
        is_active=True,
    )
    OrganizationMembership.all_objects.create(
        user=removed,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
        deleted=True,
    )

    api_client.force_authenticate(user=owner)
    url = reverse("workspace_members", kwargs={"workspace_id": str(ws.id)})
    response = api_client.post(
        url,
        data={
            "users": [
                {
                    "email": removed.email,
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                }
            ]
        },
        format="json",
        HTTP_X_ORGANIZATION_ID=str(org.id),
    )

    assert response.status_code == 400
    assert "User does not have an active organization membership" in str(
        response.data["result"]
    )
    assert not WorkspaceMembership.no_workspace_objects.filter(
        workspace=ws, user=removed
    ).exists()


@pytest.mark.django_db
def test_post_members_attaches_live_member_beside_tombstone(api_client):
    """A member with a live active row beside a soft-deleted tombstone is attached cleanly."""
    org = Organization.objects.create(name="Tombstone Beside Live Org")
    owner = User.objects.create_user(
        email="owner-tomb@example.com",
        password="testpassword123",
        name="Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name="Default WS",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    member = User.objects.create_user(
        email="live-member@example.com",
        password="testpassword123",
        name="Live Member",
        organization=org,
        is_active=True,
    )
    OrganizationMembership.all_objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
        deleted=True,
    )
    OrganizationMembership.all_objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
        deleted=False,
    )

    api_client.force_authenticate(user=owner)
    url = reverse("workspace_members", kwargs={"workspace_id": str(ws.id)})
    response = api_client.post(
        url,
        data={
            "users": [
                {
                    "email": member.email,
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                }
            ]
        },
        format="json",
        HTTP_X_ORGANIZATION_ID=str(org.id),
    )

    assert response.status_code == 201
    assert response.data["result"]["added_users"][0]["action"] == "added"
    assert WorkspaceMembership.no_workspace_objects.filter(
        workspace=ws, user=member, is_active=True
    ).exists()
