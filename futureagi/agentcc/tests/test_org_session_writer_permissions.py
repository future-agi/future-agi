"""Org-level writer checks for gateway-ingested AgentCC sessions."""

import uuid

import pytest
from rest_framework import status
from rest_framework.permissions import BasePermission

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_rbac_regressions import (
    _admin_client,
    _jwt_client,
    _make_workspace_user,
    _member_client,
)
from agentcc import permissions as agentcc_permissions
from agentcc.models.session import AgentccSession
from agentcc.services.log_ingestion import _ensure_sessions_exist
from agentcc.views.session import _ORG_SESSION_WRITE_DENIED
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture(autouse=True)
def _reset_workspace_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


def _ingest_org_session(organization, session_id=None):
    """Create a gateway-ingested org-level session (workspace=None)."""
    sid = session_id or f"gw-org-{uuid.uuid4().hex[:8]}"
    _ensure_sessions_exist(organization, [{"session_id": sid}])
    session = AgentccSession.no_workspace_objects.get(
        organization=organization,
        session_id=sid,
    )
    assert session.workspace_id is None
    assert session.status == AgentccSession.ACTIVE
    return session


def _default_ws_writer_client(organization, workspace, ws_role, ws_level):
    """Real JWT client for an org Viewer who can write in the default workspace."""
    user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=ws_role,
        ws_level=ws_level,
        prefix="session-org-viewer",
    )
    return _jwt_client(user, organization, workspace)


def _owner_client(organization, workspace):
    """Real JWT client for an organization Owner in the default workspace."""
    user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="session-org-owner",
    )
    return _jwt_client(user, organization, workspace)


@pytest.mark.parametrize(
    "ws_role,ws_level",
    [
        pytest.param(
            OrganizationRoles.WORKSPACE_MEMBER,
            Level.WORKSPACE_MEMBER,
            id="default-ws-member",
        ),
        pytest.param(
            OrganizationRoles.WORKSPACE_ADMIN,
            Level.WORKSPACE_ADMIN,
            id="default-ws-admin",
        ),
    ],
)
def test_default_workspace_writer_cannot_modify_ingested_org_session(
    organization, workspace, ws_role, ws_level
):
    assert workspace.is_default is True
    session = _ingest_org_session(organization)
    original_name = session.name
    client = _default_ws_writer_client(organization, workspace, ws_role, ws_level)

    # Reading the gateway-ingested org session remains allowed in default workspace.
    detail = client.get(f"/agentcc/sessions/{session.id}/")
    assert detail.status_code == status.HTTP_200_OK, detail.json()

    patch_resp = client.patch(
        f"/agentcc/sessions/{session.id}/",
        {"name": "renamed-by-ws-writer"},
        format="json",
    )
    assert patch_resp.status_code == status.HTTP_403_FORBIDDEN, patch_resp.json()
    assert patch_resp.json()["code"] == "permission_denied"
    assert patch_resp.json()["detail"] == _ORG_SESSION_WRITE_DENIED

    put_resp = client.put(
        f"/agentcc/sessions/{session.id}/",
        {
            "session_id": session.session_id,
            "name": "renamed-via-put",
            "status": AgentccSession.CLOSED,
        },
        format="json",
    )
    assert put_resp.status_code == status.HTTP_403_FORBIDDEN, put_resp.json()
    assert put_resp.json()["code"] == "permission_denied"
    assert put_resp.json()["detail"] == _ORG_SESSION_WRITE_DENIED

    close_resp = client.post(f"/agentcc/sessions/{session.id}/close/")
    assert close_resp.status_code == status.HTTP_403_FORBIDDEN, close_resp.json()
    assert close_resp.json()["code"] == "permission_denied"
    assert close_resp.json()["detail"] == _ORG_SESSION_WRITE_DENIED

    delete_resp = client.delete(f"/agentcc/sessions/{session.id}/")
    assert delete_resp.status_code == status.HTTP_403_FORBIDDEN, delete_resp.json()
    assert delete_resp.json()["code"] == "permission_denied"
    assert delete_resp.json()["detail"] == _ORG_SESSION_WRITE_DENIED

    session.refresh_from_db()
    assert session.name == original_name
    assert session.status == AgentccSession.ACTIVE
    assert session.deleted is False


def test_default_workspace_writer_can_modify_workspace_scoped_session(
    organization, workspace
):
    client = _default_ws_writer_client(
        organization,
        workspace,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    )

    create_resp = client.post(
        "/agentcc/sessions/",
        {"session_id": f"ws-sess-{uuid.uuid4().hex[:8]}", "name": "Workspace Session"},
        format="json",
    )
    assert create_resp.status_code == status.HTTP_200_OK, create_resp.json()
    session_pk = create_resp.json()["result"]["id"]
    session = AgentccSession.no_workspace_objects.get(id=session_pk)
    assert session.workspace_id == workspace.id

    patch_resp = client.patch(
        f"/agentcc/sessions/{session.id}/",
        {"name": "Renamed Workspace Session"},
        format="json",
    )
    assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.json()

    close_resp = client.post(f"/agentcc/sessions/{session.id}/close/")
    assert close_resp.status_code == status.HTTP_200_OK, close_resp.json()

    session.refresh_from_db()
    assert session.name == "Renamed Workspace Session"
    assert session.status == AgentccSession.CLOSED

    delete_resp = client.delete(f"/agentcc/sessions/{session.id}/")
    assert delete_resp.status_code == status.HTTP_200_OK, delete_resp.json()
    session.refresh_from_db()
    assert session.deleted is True


@pytest.mark.parametrize(
    "make_client",
    [
        pytest.param(_member_client, id="org-member"),
        pytest.param(_admin_client, id="org-admin"),
        pytest.param(_owner_client, id="org-owner"),
    ],
)
def test_org_level_writer_can_rename_close_and_delete_ingested_org_session(
    organization, workspace, make_client
):
    session = _ingest_org_session(organization)
    client = make_client(organization, workspace)

    patch_resp = client.patch(
        f"/agentcc/sessions/{session.id}/",
        {"name": "Renamed Org Session"},
        format="json",
    )
    assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.json()
    assert patch_resp.json()["result"]["name"] == "Renamed Org Session"

    put_resp = client.put(
        f"/agentcc/sessions/{session.id}/",
        {
            "session_id": session.session_id,
            "name": "Updated Org Session",
            "status": AgentccSession.ACTIVE,
            "metadata": {"source": "org-writer"},
        },
        format="json",
    )
    assert put_resp.status_code == status.HTTP_200_OK, put_resp.json()
    assert put_resp.json()["result"]["name"] == "Updated Org Session"

    close_resp = client.post(f"/agentcc/sessions/{session.id}/close/")
    assert close_resp.status_code == status.HTTP_200_OK, close_resp.json()
    assert close_resp.json()["result"]["status"] == AgentccSession.CLOSED

    session.refresh_from_db()
    assert session.name == "Updated Org Session"
    assert session.metadata == {"source": "org-writer"}
    assert session.status == AgentccSession.CLOSED

    delete_resp = client.delete(f"/agentcc/sessions/{session.id}/")
    assert delete_resp.status_code == status.HTTP_200_OK, delete_resp.json()
    session.refresh_from_db()
    assert session.deleted is True


def test_multi_org_owner_denied_in_second_org_where_org_viewer(user):
    org_b = Organization.objects.create(name="Secondary Session Org")
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_b,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=True,
    )
    workspace_b = Workspace.objects.create(
        name="Secondary Default Workspace",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace_b,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=org_membership,
        is_active=True,
    )

    session = _ingest_org_session(org_b)
    original_name = session.name
    client = _jwt_client(user, org_b, workspace_b)

    patch_resp = client.patch(
        f"/agentcc/sessions/{session.id}/",
        {"name": "cross-org-rename"},
        format="json",
    )
    assert patch_resp.status_code == status.HTTP_403_FORBIDDEN, patch_resp.json()
    assert patch_resp.json()["code"] == "permission_denied"

    close_resp = client.post(f"/agentcc/sessions/{session.id}/close/")
    assert close_resp.status_code == status.HTTP_403_FORBIDDEN, close_resp.json()
    assert close_resp.json()["code"] == "permission_denied"

    session.refresh_from_db()
    assert session.name == original_name
    assert session.status == AgentccSession.ACTIVE


def test_central_gateway_write_permission_switch_governs_org_sessions(
    organization, workspace, monkeypatch
):
    class _OrgAdminOnly(BasePermission):
        message = "Organization Admin role or above is required."

        def has_permission(self, request, view):
            org = getattr(request, "organization", None)
            if org is None:
                return False
            level = request.user.get_membership_level(org)
            return isinstance(level, int) and level >= Level.ADMIN

    monkeypatch.setattr(
        agentcc_permissions,
        "GATEWAY_SETTINGS_WRITE_PERMISSION",
        _OrgAdminOnly,
        raising=False,
    )

    session = _ingest_org_session(organization)
    original_name = session.name
    member_client = _member_client(organization, workspace)

    patch_resp = member_client.patch(
        f"/agentcc/sessions/{session.id}/",
        {"name": "blocked-by-admin-switch"},
        format="json",
    )
    assert patch_resp.status_code == status.HTTP_403_FORBIDDEN, patch_resp.json()
    assert patch_resp.json()["detail"] == _OrgAdminOnly.message

    close_resp = member_client.post(f"/agentcc/sessions/{session.id}/close/")
    assert close_resp.status_code == status.HTTP_403_FORBIDDEN, close_resp.json()
    assert close_resp.json()["detail"] == _OrgAdminOnly.message

    session.refresh_from_db()
    assert session.name == original_name
    assert session.status == AgentccSession.ACTIVE

    admin_client = _admin_client(organization, workspace)
    ok_patch = admin_client.patch(
        f"/agentcc/sessions/{session.id}/",
        {"name": "Admin Renamed Session"},
        format="json",
    )
    assert ok_patch.status_code == status.HTTP_200_OK, ok_patch.json()

    ok_close = admin_client.post(f"/agentcc/sessions/{session.id}/close/")
    assert ok_close.status_code == status.HTTP_200_OK, ok_close.json()
    session.refresh_from_db()
    assert session.name == "Admin Renamed Session"
    assert session.status == AgentccSession.CLOSED
