"""Workspace tools: who may change them, and who may only read them."""

import pytest
from rest_framework import status

from accounts.authentication import bearer_is_support_session
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.openai_tools import Tools
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.permissions.utils import VIEWER_READ_ONLY_CODE
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

LIST_URL = "/model-hub/tools/"
NEW_VALUES = {
    "name": "New lookup",
    "description": "New description",
    "config": {"parameters": {"type": "object", "properties": {}}},
    "config_type": "json",
}
BODIES = {
    "post": NEW_VALUES,
    "put": NEW_VALUES,
    "patch": {"description": "New description"},
    "delete": None,
}

every_write = pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])


@pytest.fixture
def member(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="tools-member",
    )


@pytest.fixture
def viewer(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="tools-viewer",
    )


@pytest.fixture
def tool(organization, workspace):
    return Tools.no_workspace_objects.create(
        name="Saved lookup",
        description="Saved description",
        config={"parameters": {"type": "object"}},
        config_type="json",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def support_client(member, workspace):
    """A session support started for a member who can write."""
    access = start_sos_session(member, source="tools-tests")["access"]
    assert bearer_is_support_session(member, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _write(client, method, tool):
    url = LIST_URL if method == "post" else f"{LIST_URL}{tool.pk}/"
    return getattr(client, method)(url, BODIES[method], format="json")


def _saved_tools():
    """Every saved tool, deleted ones included."""
    return list(Tools.all_objects.order_by("pk").values())


def _live_tools():
    return set(Tools.no_workspace_objects.values_list("name", "description"))


def _assert_can_read(client, tool):
    listed = client.get(LIST_URL)

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert [row["id"] for row in listed.json()["results"]] == [str(tool.pk)]

    detail = client.get(f"{LIST_URL}{tool.pk}/")

    assert detail.status_code == status.HTTP_200_OK, detail.content
    assert detail.json()["id"] == str(tool.pk)
    assert detail.json()["config"] == tool.config


@every_write
def test_signed_in_viewer_cannot_change_tools(viewer, workspace, tool, method):
    saved = _saved_tools()

    response = _write(sign_in(viewer, workspace=workspace), method, tool)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert _saved_tools() == saved


@every_write
def test_view_refuses_a_viewer_itself(auth_client, viewer, tool, method):
    # A forced sign-in skips the role check made during authentication, so the
    # refusal here comes from the view's own permissions.
    auth_client.force_authenticate(user=viewer)
    saved = _saved_tools()

    response = _write(auth_client, method, tool)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == VIEWER_READ_ONLY_CODE
    assert _saved_tools() == saved


@every_write
def test_support_session_cannot_change_tools(support_client, tool, method):
    saved = _saved_tools()

    response = _write(support_client, method, tool)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message
    assert _saved_tools() == saved


@pytest.mark.parametrize(
    ("method", "expected_status", "expected_tools"),
    [
        (
            "post",
            status.HTTP_201_CREATED,
            {("Saved lookup", "Saved description"), ("New lookup", "New description")},
        ),
        ("put", status.HTTP_200_OK, {("New lookup", "New description")}),
        ("patch", status.HTTP_200_OK, {("Saved lookup", "New description")}),
        ("delete", status.HTTP_204_NO_CONTENT, set()),
    ],
)
def test_signed_in_member_can_change_tools(
    member, workspace, tool, method, expected_status, expected_tools
):
    response = _write(sign_in(member, workspace=workspace), method, tool)

    assert response.status_code == expected_status, response.content
    assert _live_tools() == expected_tools


def test_viewer_can_read_tools(viewer, workspace, tool):
    _assert_can_read(sign_in(viewer, workspace=workspace), tool)


def test_support_session_can_read_tools(support_client, tool):
    _assert_can_read(support_client, tool)
