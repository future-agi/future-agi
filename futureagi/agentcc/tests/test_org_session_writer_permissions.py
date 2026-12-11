"""Org-level writer checks for gateway-ingested AgentCC sessions."""

import uuid
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_rbac_regressions import (
    _admin_client,
    _jwt_client,
    _make_workspace_user,
    _member_client,
)
from agentcc.models.session import AgentccSession
from agentcc.services.log_ingestion import _ensure_sessions_exist
from agentcc.views.session import _ORG_SESSION_WRITE_DENIED, AgentccSessionViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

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


def _assert_all_writes_forbidden(client, session):
    """Assert PATCH, PUT, close, and DELETE all return 403 on ``session``."""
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

    _assert_all_writes_forbidden(client, session)

    session.refresh_from_db()
    assert session.workspace_id is None
    assert session.name == original_name
    assert session.status == AgentccSession.ACTIVE
    assert session.deleted is False


def test_org_session_stays_org_level_after_member_patch_and_put(
    organization, workspace
):
    """Member PATCH/PUT must keep workspace_id=None so org Viewers stay denied."""
    assert workspace.is_default is True
    member_client = _member_client(organization, workspace)
    viewer_ws_admin = _default_ws_writer_client(
        organization,
        workspace,
        OrganizationRoles.WORKSPACE_ADMIN,
        Level.WORKSPACE_ADMIN,
    )
    viewer_ws_member = _default_ws_writer_client(
        organization,
        workspace,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    )

    # PATCH by an org Member keeps workspace_id=None and Viewer denied.
    patched_session = _ingest_org_session(organization)
    assert patched_session.workspace_id is None
    patch_resp = member_client.patch(
        f"/agentcc/sessions/{patched_session.id}/",
        {"name": "Renamed By Member"},
        format="json",
    )
    assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.json()
    patched_session.refresh_from_db()
    assert patched_session.workspace_id is None
    assert patched_session.name == "Renamed By Member"

    _assert_all_writes_forbidden(viewer_ws_admin, patched_session)
    patched_session.refresh_from_db()
    assert patched_session.workspace_id is None
    assert patched_session.name == "Renamed By Member"
    assert patched_session.status == AgentccSession.ACTIVE
    assert patched_session.deleted is False

    # PUT by an org Member keeps workspace_id=None and Viewer denied.
    put_session = _ingest_org_session(organization)
    assert put_session.workspace_id is None
    put_resp = member_client.put(
        f"/agentcc/sessions/{put_session.id}/",
        {
            "session_id": put_session.session_id,
            "name": "Updated Via Put By Member",
            "status": AgentccSession.ACTIVE,
            "metadata": {"owner": "member"},
        },
        format="json",
    )
    assert put_resp.status_code == status.HTTP_200_OK, put_resp.json()
    put_session.refresh_from_db()
    assert put_session.workspace_id is None
    assert put_session.name == "Updated Via Put By Member"

    _assert_all_writes_forbidden(viewer_ws_member, put_session)
    put_session.refresh_from_db()
    assert put_session.workspace_id is None
    assert put_session.name == "Updated Via Put By Member"
    assert put_session.status == AgentccSession.ACTIVE
    assert put_session.deleted is False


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
    """Each allowed write runs on a fresh org-level session (workspace_id=None)."""
    client = make_client(organization, workspace)

    patch_session = _ingest_org_session(organization)
    assert patch_session.workspace_id is None
    patch_resp = client.patch(
        f"/agentcc/sessions/{patch_session.id}/",
        {"name": "Renamed Org Session"},
        format="json",
    )
    assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.json()
    assert patch_resp.json()["result"]["name"] == "Renamed Org Session"
    patch_session.refresh_from_db()
    assert patch_session.workspace_id is None
    assert patch_session.name == "Renamed Org Session"

    put_session = _ingest_org_session(organization)
    assert put_session.workspace_id is None
    put_resp = client.put(
        f"/agentcc/sessions/{put_session.id}/",
        {
            "session_id": put_session.session_id,
            "name": "Updated Org Session",
            "status": AgentccSession.ACTIVE,
            "metadata": {"source": "org-writer"},
        },
        format="json",
    )
    assert put_resp.status_code == status.HTTP_200_OK, put_resp.json()
    assert put_resp.json()["result"]["name"] == "Updated Org Session"
    put_session.refresh_from_db()
    assert put_session.workspace_id is None
    assert put_session.name == "Updated Org Session"
    assert put_session.metadata == {"source": "org-writer"}

    close_session = _ingest_org_session(organization)
    assert close_session.workspace_id is None
    close_resp = client.post(f"/agentcc/sessions/{close_session.id}/close/")
    assert close_resp.status_code == status.HTTP_200_OK, close_resp.json()
    assert close_resp.json()["result"]["status"] == AgentccSession.CLOSED
    close_session.refresh_from_db()
    assert close_session.workspace_id is None
    assert close_session.status == AgentccSession.CLOSED

    delete_session = _ingest_org_session(organization)
    assert delete_session.workspace_id is None
    delete_resp = client.delete(f"/agentcc/sessions/{delete_session.id}/")
    assert delete_resp.status_code == status.HTTP_200_OK, delete_resp.json()
    delete_session.refresh_from_db()
    assert delete_session.workspace_id is None
    assert delete_session.deleted is True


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
    assert session.workspace_id is None
    assert session.name == original_name
    assert session.status == AgentccSession.ACTIVE


def test_org_session_check_uses_instance_org_and_active_membership(
    organization, workspace, user
):
    """Org check uses instance.organization and active OrganizationMembership."""
    org_b = Organization.objects.create(name="Instance Scope Org B")
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_b,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=True,
    )
    session_b = _ingest_org_session(org_b)
    original_name = session_b.name

    # Even if request/thread-local context names Org A (where user is Owner),
    # update checks session_b.organization (Org B, where user is Viewer) and denies.
    factory = APIRequestFactory()
    view = AgentccSessionViewSet.as_view({"patch": "partial_update"})
    raw_req = factory.patch(
        f"/agentcc/sessions/{session_b.id}/",
        {"name": "wrong-org-rename"},
        format="json",
    )
    force_authenticate(raw_req, user=user)
    raw_req.organization = organization
    raw_req.workspace = workspace
    set_workspace_context(organization=organization, workspace=workspace, user=user)

    with patch.object(AgentccSessionViewSet, "get_object", return_value=session_b):
        resp = view(raw_req, pk=str(session_b.id))
    assert resp.status_code == status.HTTP_403_FORBIDDEN
    session_b.refresh_from_db()
    assert session_b.name == original_name
    assert session_b.workspace_id is None

    # A legacy User.organization_role without an active OrganizationMembership row
    # is also denied by get_org_membership.
    User = get_user_model()
    legacy_only = User.objects.create_user(
        email=f"legacy-no-row-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Legacy No Row",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    session_a = _ingest_org_session(organization)
    legacy_req = factory.patch(
        f"/agentcc/sessions/{session_a.id}/",
        {"name": "legacy-fk-rename"},
        format="json",
    )
    force_authenticate(legacy_req, user=legacy_only)
    legacy_req.organization = organization
    legacy_req.workspace = workspace
    with patch.object(AgentccSessionViewSet, "get_object", return_value=session_a):
        legacy_resp = view(legacy_req, pk=str(session_a.id))
    assert legacy_resp.status_code == status.HTTP_403_FORBIDDEN
    session_a.refresh_from_db()
    assert session_a.name != "legacy-fk-rename"


def test_org_level_create_requires_member_and_keeps_workspace_null(
    organization, workspace
):
    """Creating an org-level session enforces Member+ and keeps workspace null."""
    factory = APIRequestFactory()
    view = AgentccSessionViewSet.as_view({"post": "create"})

    viewer = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="org-create-viewer",
    )
    set_workspace_context(organization=organization, workspace=workspace, user=viewer)
    req_viewer = factory.post(
        "/agentcc/sessions/",
        {"session_id": "viewer-org-sess", "name": "Denied Org Session"},
        format="json",
    )
    force_authenticate(req_viewer, user=viewer)
    req_viewer.organization = organization
    req_viewer.workspace = None
    resp_viewer = view(req_viewer)
    assert resp_viewer.status_code == status.HTTP_403_FORBIDDEN
    assert not AgentccSession.no_workspace_objects.filter(
        session_id="viewer-org-sess"
    ).exists()

    admin = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="org-create-admin",
    )
    set_workspace_context(organization=organization, workspace=workspace, user=admin)
    req_admin = factory.post(
        "/agentcc/sessions/",
        {"session_id": "admin-org-sess", "name": "Allowed Org Session"},
        format="json",
    )
    force_authenticate(req_admin, user=admin)
    req_admin.organization = organization
    req_admin.workspace = None
    resp_admin = view(req_admin)
    assert resp_admin.status_code == status.HTTP_200_OK, resp_admin.data
    created = AgentccSession.no_workspace_objects.get(session_id="admin-org-sess")
    assert created.workspace_id is None


def test_session_error_responses_return_fixed_messages(organization, workspace):
    """Unexpected errors return fixed messages without echoing exception text."""
    client = _member_client(organization, workspace)
    session = _ingest_org_session(organization)

    with patch.object(
        AgentccSessionViewSet,
        "get_object",
        side_effect=RuntimeError("sensitive-internal-detail-987"),
    ):
        resp = client.patch(
            f"/agentcc/sessions/{session.id}/",
            {"name": "trigger-error"},
            format="json",
        )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert "sensitive-internal-detail-987" not in repr(resp.json())
    assert "Failed to update session." in repr(resp.json())

    missing = client.get(f"/agentcc/sessions/{uuid.uuid4()}/")
    assert missing.status_code == status.HTTP_404_NOT_FOUND
    assert "Session not found." in repr(missing.json())
