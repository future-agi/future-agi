"""Workspace scoping for SharedLink list, retrieve, create, and update endpoints."""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.sign_in import SignedInClient
from tracer.models.dashboard import Dashboard
from tracer.models.project import Project
from tracer.models.shared_link import (
    AccessType,
    ResourceType,
    SharedLink,
    SharedLinkAccess,
)
from tracer.views.shared_link import _scope_shared_links_for_caller

LINKS_URL = "/tracer/shared-links/"
LOGIN_URL = "/accounts/token/"
PASSWORD = "testpassword123"


def _make_user(
    organization,
    *,
    org_role=OrganizationRoles.MEMBER,
    org_level=Level.MEMBER,
    workspaces=(),
    prefix="sl-user",
):
    user = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name=prefix,
        organization=organization,
        organization_role=org_role,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    for ws in workspaces:
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=ws,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=org_membership,
            is_active=True,
        )
    return user


def _jwt_client(user, organization, workspace=None):
    """Real JWT client authenticated through POST /accounts/token/."""
    clear_workspace_context()
    client = SignedInClient()
    login = client.post(
        LOGIN_URL,
        {"email": user.email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    creds = {
        "HTTP_AUTHORIZATION": f"Bearer {login.data['access']}",
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
    }
    if workspace is not None:
        creds["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**creds)
    return client


def _make_project(organization, workspace, name):
    return Project.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _make_link(
    organization,
    workspace,
    created_by,
    resource_type,
    resource_id,
    *,
    access_type=AccessType.PUBLIC,
):
    return SharedLink.no_workspace_objects.create(
        resource_type=resource_type,
        resource_id=str(resource_id),
        access_type=access_type,
        created_by=created_by,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def org_setup(db):
    clear_workspace_context()
    org = Organization.objects.create(name=f"SL Org {uuid.uuid4().hex[:6]}")
    owner = _make_user(
        org,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        prefix="sl-owner",
    )
    admin = _make_user(
        org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        prefix="sl-admin",
    )
    default_ws = Workspace.no_workspace_objects.create(
        name=f"Default WS {uuid.uuid4().hex[:6]}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    ws_a = Workspace.no_workspace_objects.create(
        name=f"Restricted WS A {uuid.uuid4().hex[:6]}",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    ws_b = Workspace.no_workspace_objects.create(
        name=f"Restricted WS B {uuid.uuid4().hex[:6]}",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    return SimpleNamespace(
        org=org,
        owner=owner,
        admin=admin,
        default_ws=default_ws,
        ws_a=ws_a,
        ws_b=ws_b,
    )


@pytest.mark.django_db
def test_a_shared_link_opens_while_its_workspace_exists(org_setup):
    s = org_setup
    project = _make_project(s.org, s.ws_a, "shared-proj")
    dashboard = Dashboard.no_workspace_objects.create(
        name="Shared Dash", workspace=s.ws_a, created_by=s.owner
    )
    own = [
        _make_link(s.org, s.ws_a, s.owner, ResourceType.PROJECT.value, project.id),
        _make_link(s.org, s.ws_a, s.owner, ResourceType.DASHBOARD.value, dashboard.id),
    ]
    legacy_project = _make_project(s.org, None, "legacy-proj")
    others = [
        _make_link(
            s.org, s.default_ws, s.owner, ResourceType.PROJECT.value, legacy_project.id
        ),
        # A link of the organization, without a workspace of its own.
        _make_link(s.org, None, s.owner, ResourceType.PROJECT.value, legacy_project.id),
    ]
    unbound = [
        _make_link(s.org, None, s.owner, ResourceType.PROJECT.value, project.id),
        _make_link(s.org, None, s.owner, ResourceType.DASHBOARD.value, dashboard.id),
    ]
    own += unbound
    # A new link is given a workspace when it is saved; older ones have none.
    SharedLink.no_workspace_objects.filter(
        pk__in=[link.pk for link in (*unbound, others[1])]
    ).update(workspace=None)

    def opened(links):
        return [
            APIClient().get(f"/tracer/shared/{link.token}/").status_code
            for link in links
        ]

    assert opened(own + others) == [200] * 6

    deleted = _jwt_client(s.owner, s.org, s.default_ws).delete(
        f"/accounts/workspaces/{s.ws_a.id}/"
    )
    assert deleted.status_code == status.HTTP_200_OK, deleted.content

    assert opened(own) == [404] * 4
    assert opened(others) == [200, 200]


@pytest.mark.django_db
def test_default_workspace_member_hides_unpinned_links_from_restricted_workspace(
    org_setup,
):
    s = org_setup
    default_project = _make_project(s.org, s.default_ws, "default-proj")
    legacy_project = _make_project(s.org, None, "legacy-proj")
    restricted_project = _make_project(s.org, s.ws_a, "restricted-proj")
    restricted_dashboard = Dashboard.no_workspace_objects.create(
        name=f"Restricted Dash {uuid.uuid4().hex[:6]}",
        workspace=s.ws_a,
        created_by=s.owner,
    )

    default_link = _make_link(
        s.org, s.default_ws, s.owner, ResourceType.PROJECT.value, default_project.id
    )
    unpinned_default_link = _make_link(
        s.org, None, s.owner, ResourceType.PROJECT.value, default_project.id
    )
    unpinned_legacy_link = _make_link(
        s.org, None, s.owner, ResourceType.PROJECT.value, legacy_project.id
    )
    restricted_link = _make_link(
        s.org, s.ws_a, s.owner, ResourceType.PROJECT.value, restricted_project.id
    )
    unpinned_restricted_proj = _make_link(
        s.org,
        None,
        s.owner,
        ResourceType.PROJECT.value,
        restricted_project.id,
        access_type=AccessType.RESTRICTED,
    )
    SharedLinkAccess.no_workspace_objects.create(
        shared_link=unpinned_restricted_proj,
        email="restricted-acl@example.com",
        granted_by=s.owner,
    )
    unpinned_restricted_dash = _make_link(
        s.org, None, s.owner, ResourceType.DASHBOARD.value, restricted_dashboard.id
    )

    default_member = _make_user(
        s.org, workspaces=[s.default_ws], prefix="default-member"
    )
    client = _jwt_client(default_member, s.org, s.default_ws)

    list_resp = client.get(LINKS_URL)
    assert list_resp.status_code == status.HTTP_200_OK, list_resp.content
    listed_ids = {row["id"] for row in list_resp.json()["result"]}
    assert listed_ids == {
        str(default_link.id),
        str(unpinned_default_link.id),
        str(unpinned_legacy_link.id),
    }
    raw_list = list_resp.content.decode("utf-8", errors="replace")
    for hidden in (
        restricted_link,
        unpinned_restricted_proj,
        unpinned_restricted_dash,
    ):
        assert str(hidden.id) not in listed_ids
        assert hidden.token not in raw_list

    for hidden in (
        restricted_link,
        unpinned_restricted_proj,
        unpinned_restricted_dash,
    ):
        detail_resp = client.get(f"{LINKS_URL}{hidden.id}/")
        assert detail_resp.status_code == status.HTTP_404_NOT_FOUND, detail_resp.content
        raw_detail = detail_resp.content.decode("utf-8", errors="replace")
        assert hidden.token not in raw_detail
        assert "restricted-acl@example.com" not in raw_detail

    patch_resp = client.patch(
        f"{LINKS_URL}{unpinned_restricted_proj.id}/",
        {"access_type": AccessType.PUBLIC},
        format="json",
    )
    assert patch_resp.status_code == status.HTTP_404_NOT_FOUND
    unpinned_restricted_proj.refresh_from_db()
    assert unpinned_restricted_proj.access_type == AccessType.RESTRICTED

    delete_resp = client.delete(f"{LINKS_URL}{unpinned_restricted_proj.id}/")
    assert delete_resp.status_code == status.HTTP_404_NOT_FOUND
    unpinned_restricted_proj.refresh_from_db()
    assert unpinned_restricted_proj.is_active is True

    # Direct queryset scoping on an unfiltered manager still excludes
    # restricted-workspace links even when workspace=None rows are present.
    direct_req = SimpleNamespace(
        user=default_member, organization=s.org, workspace=s.default_ws
    )
    direct_ids = set(
        _scope_shared_links_for_caller(
            SharedLink.no_workspace_objects.all(), direct_req
        ).values_list("id", flat=True)
    )
    assert direct_ids == {
        default_link.id,
        unpinned_default_link.id,
        unpinned_legacy_link.id,
    }
    assert restricted_link.id not in direct_ids


@pytest.mark.django_db
def test_sibling_workspace_member_lists_and_retrieves_only_own_workspace_links(
    org_setup,
):
    s = org_setup
    proj_a = _make_project(s.org, s.ws_a, "proj-a")
    proj_b = _make_project(s.org, s.ws_b, "proj-b")
    proj_default = _make_project(s.org, s.default_ws, "proj-default")

    link_a = _make_link(s.org, s.ws_a, s.owner, ResourceType.PROJECT.value, proj_a.id)
    link_b = _make_link(s.org, s.ws_b, s.owner, ResourceType.PROJECT.value, proj_b.id)
    link_default = _make_link(
        s.org, s.default_ws, s.owner, ResourceType.PROJECT.value, proj_default.id
    )
    link_unpinned = _make_link(
        s.org, None, s.owner, ResourceType.PROJECT.value, proj_b.id
    )

    member_a = _make_user(s.org, workspaces=[s.ws_a], prefix="member-a")
    client_a = _jwt_client(member_a, s.org, s.ws_a)

    list_resp = client_a.get(LINKS_URL)
    assert list_resp.status_code == status.HTTP_200_OK, list_resp.content
    listed_ids = {row["id"] for row in list_resp.json()["result"]}
    assert listed_ids == {str(link_a.id)}
    raw_list = list_resp.content.decode("utf-8", errors="replace")
    for hidden in (link_b, link_default, link_unpinned):
        assert hidden.token not in raw_list

    own_detail = client_a.get(f"{LINKS_URL}{link_a.id}/")
    assert own_detail.status_code == status.HTTP_200_OK
    assert own_detail.json()["result"]["id"] == str(link_a.id)

    for hidden in (link_b, link_default, link_unpinned):
        resp = client_a.get(f"{LINKS_URL}{hidden.id}/")
        assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.content

    client_wrong_ws = _jwt_client(member_a, s.org, s.ws_b)
    forbidden_list = client_wrong_ws.get(LINKS_URL)
    assert forbidden_list.status_code == status.HTTP_403_FORBIDDEN
    assert link_b.token not in forbidden_list.content.decode("utf-8", errors="replace")


@pytest.mark.django_db
def test_seatless_member_cannot_list_or_retrieve_shared_links(org_setup):
    s = org_setup
    proj_a = _make_project(s.org, s.ws_a, "seatless-proj-a")
    link_a = _make_link(s.org, s.ws_a, s.owner, ResourceType.PROJECT.value, proj_a.id)
    seatless = _make_user(s.org, workspaces=[], prefix="seatless-member")

    client = _jwt_client(seatless, s.org)
    list_resp = client.get(LINKS_URL)
    assert list_resp.status_code == status.HTTP_403_FORBIDDEN
    assert link_a.token not in list_resp.content.decode("utf-8", errors="replace")

    detail_resp = client.get(f"{LINKS_URL}{link_a.id}/")
    assert detail_resp.status_code == status.HTTP_403_FORBIDDEN
    assert link_a.token not in detail_resp.content.decode("utf-8", errors="replace")

    # Defense-in-depth: direct queryset scoping without workspace or with an
    # inaccessible workspace returns no rows for non-admin callers.
    unmarked_no_ws = SimpleNamespace(user=seatless, organization=s.org, workspace=None)
    assert not _scope_shared_links_for_caller(
        SharedLink.no_workspace_objects.all(), unmarked_no_ws
    ).exists()

    unauthorized_ws = SimpleNamespace(
        user=seatless, organization=s.org, workspace=s.ws_a
    )
    assert not _scope_shared_links_for_caller(
        SharedLink.no_workspace_objects.all(), unauthorized_ws
    ).exists()


@pytest.mark.django_db
def test_owner_create_without_workspace_pins_link_to_resource_workspace(
    org_setup, monkeypatch
):
    s = org_setup
    proj_a = _make_project(s.org, s.ws_a, "owner-pinned-proj")
    default_member = _make_user(
        s.org, workspaces=[s.default_ws], prefix="pin-default-member"
    )
    member_a = _make_user(s.org, workspaces=[s.ws_a], prefix="pin-ws-a-member")

    monkeypatch.setattr(
        APIKeyAuthentication, "_get_user_default_workspace", lambda *a, **kw: None
    )
    owner_client = _jwt_client(s.owner, s.org)
    create_resp = owner_client.post(
        LINKS_URL,
        {
            "resource_type": ResourceType.PROJECT.value,
            "resource_id": str(proj_a.id),
            "access_type": AccessType.PUBLIC,
        },
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.content
    created_id = create_resp.json()["result"]["id"]
    created_link = SharedLink.no_workspace_objects.get(id=created_id)
    assert created_link.workspace_id == s.ws_a.id

    monkeypatch.undo()
    default_client = _jwt_client(default_member, s.org, s.default_ws)
    default_ids = {row["id"] for row in default_client.get(LINKS_URL).json()["result"]}
    assert created_id not in default_ids
    default_detail = default_client.get(f"{LINKS_URL}{created_id}/")
    assert default_detail.status_code == status.HTTP_404_NOT_FOUND

    member_a_client = _jwt_client(member_a, s.org, s.ws_a)
    member_a_ids = {
        row["id"] for row in member_a_client.get(LINKS_URL).json()["result"]
    }
    assert created_id in member_a_ids
    member_a_detail = member_a_client.get(f"{LINKS_URL}{created_id}/")
    assert member_a_detail.status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_org_admin_sees_selected_workspace_and_all_workspaces_without_selection(
    org_setup, monkeypatch
):
    s = org_setup
    proj_a = _make_project(s.org, s.ws_a, "admin-proj-a")
    proj_b = _make_project(s.org, s.ws_b, "admin-proj-b")
    link_a = _make_link(s.org, s.ws_a, s.owner, ResourceType.PROJECT.value, proj_a.id)
    link_b = _make_link(s.org, s.ws_b, s.owner, ResourceType.PROJECT.value, proj_b.id)

    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:6]}")
    other_owner = _make_user(
        other_org,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        prefix="other-owner",
    )
    other_ws = Workspace.no_workspace_objects.create(
        name=f"Other WS {uuid.uuid4().hex[:6]}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_owner,
    )
    other_proj = _make_project(other_org, other_ws, "other-proj")
    other_link = _make_link(
        other_org, other_ws, other_owner, ResourceType.PROJECT.value, other_proj.id
    )

    admin_ws_a = _jwt_client(s.admin, s.org, s.ws_a)
    ws_a_ids = {row["id"] for row in admin_ws_a.get(LINKS_URL).json()["result"]}
    assert ws_a_ids == {str(link_a.id)}

    admin_ws_b = _jwt_client(s.admin, s.org, s.ws_b)
    ws_b_ids = {row["id"] for row in admin_ws_b.get(LINKS_URL).json()["result"]}
    assert ws_b_ids == {str(link_b.id)}

    monkeypatch.setattr(
        APIKeyAuthentication, "_get_user_default_workspace", lambda *a, **kw: None
    )
    admin_all = _jwt_client(s.admin, s.org)
    all_ids = {row["id"] for row in admin_all.get(LINKS_URL).json()["result"]}
    assert {str(link_a.id), str(link_b.id)} <= all_ids
    assert str(other_link.id) not in all_ids


@pytest.mark.django_db
def test_default_workspace_member_hides_unpinned_missing_or_unverified_trace_links(
    org_setup,
):
    s = org_setup
    unverified_trace_link = _make_link(
        s.org, None, s.owner, ResourceType.TRACE.value, uuid.uuid4()
    )
    missing_project_link = _make_link(
        s.org, None, s.owner, ResourceType.PROJECT.value, uuid.uuid4()
    )
    default_member = _make_user(
        s.org, workspaces=[s.default_ws], prefix="fail-closed-member"
    )

    member_client = _jwt_client(default_member, s.org, s.default_ws)
    listed_ids = {row["id"] for row in member_client.get(LINKS_URL).json()["result"]}
    assert str(unverified_trace_link.id) not in listed_ids
    assert str(missing_project_link.id) not in listed_ids
    trace_detail = member_client.get(f"{LINKS_URL}{unverified_trace_link.id}/")
    assert trace_detail.status_code == status.HTTP_404_NOT_FOUND
    missing_detail = member_client.get(f"{LINKS_URL}{missing_project_link.id}/")
    assert missing_detail.status_code == status.HTTP_404_NOT_FOUND

    owner_client = _jwt_client(s.owner, s.org, s.default_ws)
    owner_ids = {row["id"] for row in owner_client.get(LINKS_URL).json()["result"]}
    assert {str(unverified_trace_link.id), str(missing_project_link.id)} <= owner_ids
