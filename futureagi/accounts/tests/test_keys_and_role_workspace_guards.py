"""Regression tests for organization key access, system key creation races,
workspace role ceiling on org demotion, and last-workspace removal parity.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models import Organization, OrgApiKey, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.member_role_service import update_member_role
from accounts.views.keys import GetKeysView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.error_codes import get_error_message

pytestmark = pytest.mark.django_db


def _make_org_and_workspaces(suffix: str):
    org = Organization.objects.create(name=f"guard-org-{suffix}")
    ws_default = Workspace.objects.create(
        name=f"default-{suffix}",
        display_name="Default",
        organization=org,
        is_default=True,
        is_active=True,
    )
    ws_second = Workspace.objects.create(
        name=f"second-{suffix}",
        display_name="Second",
        organization=org,
        is_default=False,
        is_active=True,
    )
    return org, ws_default, ws_second


def _make_member(
    org: Organization,
    email: str,
    org_role: str,
    org_level: int,
    workspaces: list[tuple[Workspace, int]] | None = None,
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
    for ws, ws_level in workspaces or []:
        WorkspaceMembership.no_workspace_objects.create(
            workspace=ws,
            user=user,
            organization_membership=org_membership,
            role=Level.to_ws_role(ws_level),
            level=ws_level,
            is_active=True,
        )
    return user


def test_get_keys_refuses_saml_scoped_admin_session():
    org, ws_default, _ = _make_org_and_workspaces("saml-key")
    admin = _make_member(
        org,
        "saml-admin@example.com",
        OrganizationRoles.ADMIN,
        Level.ADMIN,
        [(ws_default, Level.WORKSPACE_ADMIN)],
    )
    OrgApiKey.no_workspace_objects.create(organization=org, type="system")

    factory = APIRequestFactory()
    view = GetKeysView.as_view()

    scoped_req = factory.get("/accounts/keys/")
    force_authenticate(scoped_req, user=admin)
    scoped_req.organization = org
    scoped_req.workspace = ws_default
    scoped_req.auth_scope = SimpleNamespace(organization_id=org.id)
    scoped_resp = view(scoped_req)
    assert scoped_resp.status_code == status.HTTP_403_FORBIDDEN
    assert "api_key" not in str(scoped_resp.data)

    direct_req = factory.get("/accounts/keys/")
    force_authenticate(direct_req, user=admin)
    direct_req.organization = org
    direct_req.workspace = ws_default
    direct_resp = view(direct_req)
    assert direct_resp.status_code == status.HTTP_200_OK
    assert direct_resp.data["status"] == "success"
    assert direct_resp.data["data"]["api_key"]


def test_get_keys_handles_concurrent_system_key_creation_race():
    org, ws_default, _ = _make_org_and_workspaces("key-race")
    admin = _make_member(
        org,
        "race-admin@example.com",
        OrganizationRoles.ADMIN,
        Level.ADMIN,
        [(ws_default, Level.WORKSPACE_ADMIN)],
    )
    # Pre-create the winning system key outside the inner savepoint, then hide
    # it from the first read so GetKeysView.get hits the real PostgreSQL
    # unique_system_api_key_per_org_not_deleted IntegrityError on create().
    winner = OrgApiKey.no_workspace_objects.create(organization=org, type="system")

    real_filter = OrgApiKey.no_workspace_objects.filter
    first_call = [True]

    def racing_filter(*args, **kwargs):
        if first_call[0] and kwargs.get("type") == "system":
            first_call[0] = False
            return real_filter(pk=None)
        return real_filter(*args, **kwargs)

    factory = APIRequestFactory()
    view = GetKeysView.as_view()
    req = factory.get("/accounts/keys/")
    force_authenticate(req, user=admin)
    req.organization = org
    req.workspace = ws_default

    with patch.object(
        OrgApiKey.no_workspace_objects, "filter", side_effect=racing_filter
    ):
        resp = view(req)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.data["data"]["api_key"] == winner.api_key
    assert resp.data["data"]["secret_key"] == winner.secret_key


@pytest.mark.parametrize(
    ("target_org_level", "expected_ws_level", "expected_ws_role"),
    [
        (Level.MEMBER, Level.WORKSPACE_MEMBER, OrganizationRoles.WORKSPACE_MEMBER),
        (Level.VIEWER, Level.WORKSPACE_VIEWER, OrganizationRoles.WORKSPACE_VIEWER),
    ],
)
def test_demoting_org_admin_lowers_workspace_admin_memberships(
    target_org_level, expected_ws_level, expected_ws_role
):
    org, ws_default, ws_second = _make_org_and_workspaces(f"demote-{target_org_level}")
    owner = _make_member(
        org,
        f"owner-{target_org_level}@example.com",
        OrganizationRoles.OWNER,
        Level.OWNER,
        [(ws_default, Level.WORKSPACE_ADMIN), (ws_second, Level.WORKSPACE_ADMIN)],
    )
    target = _make_member(
        org,
        f"admin-{target_org_level}@example.com",
        OrganizationRoles.ADMIN,
        Level.ADMIN,
        [(ws_default, Level.WORKSPACE_ADMIN), (ws_second, Level.WORKSPACE_ADMIN)],
    )

    update_member_role(
        organization=org,
        actor=owner,
        target_user_id=target.id,
        org_level=target_org_level,
    )

    seats = list(
        WorkspaceMembership.no_workspace_objects.filter(
            user=target, workspace__organization=org, is_active=True
        ).order_by("workspace_id")
    )
    assert len(seats) == 2
    for seat in seats:
        assert seat.level == expected_ws_level
        assert seat.role == expected_ws_role


@pytest.mark.parametrize(
    ("caller_role", "caller_level"),
    [
        (OrganizationRoles.OWNER, Level.OWNER),
        (OrganizationRoles.ADMIN, Level.ADMIN),
    ],
)
def test_org_admin_and_owner_cannot_remove_last_workspace_via_legacy_delete(
    caller_role, caller_level
):
    org, ws_default, _ = _make_org_and_workspaces(f"last-ws-{caller_level}")
    caller = _make_member(
        org,
        f"caller-{caller_level}@example.com",
        caller_role,
        caller_level,
        [(ws_default, Level.WORKSPACE_ADMIN)],
    )
    member = _make_member(
        org,
        f"member-{caller_level}@example.com",
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        [(ws_default, Level.WORKSPACE_MEMBER)],
    )

    client = APIClient()
    client.force_authenticate(user=caller)
    resp = client.delete(
        f"/accounts/workspaces/{ws_default.id}/members/{member.id}/",
        HTTP_X_ORGANIZATION_ID=str(org.id),
        HTTP_X_WORKSPACE_ID=str(ws_default.id),
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()
    assert get_error_message("CANNOT_REMOVE_LAST_WS") in str(resp.json())
    assert WorkspaceMembership.no_workspace_objects.filter(
        workspace=ws_default, user=member, is_active=True
    ).exists()
