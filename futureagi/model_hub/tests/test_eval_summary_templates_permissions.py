"""Eval summary templates: who may change them, and who may only read them."""

import pytest
from rest_framework import status

from accounts.authentication import bearer_is_support_session
from accounts.models.organization import Organization
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from conftest import WorkspaceAwareAPIClient
from model_hub.models.eval_summary_template import EvalSummaryTemplate
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.permissions.utils import VIEWER_READ_ONLY_CODE
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

LIST_URL = "/model-hub/eval-summary-templates/"
NEW_VALUES = {
    "name": "New summary",
    "description": "New description",
    "criteria": "New criteria",
}

every_write = pytest.mark.parametrize("write", ["create", "update", "delete"])


@pytest.fixture
def member(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="summary-template-member",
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
        prefix="summary-template-viewer",
    )


@pytest.fixture
def template(organization):
    return _template(organization)


@pytest.fixture
def support_client(member, workspace):
    """A session support started for a member who can write."""
    access = start_sos_session(member, source="summary-template-tests")["access"]
    assert bearer_is_support_session(member, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _template(organization):
    return EvalSummaryTemplate.objects.create(
        name="Saved summary",
        description="Saved description",
        criteria="Saved criteria",
        organization=organization,
    )


def _write(client, write, template):
    if write == "create":
        return client.post(LIST_URL, NEW_VALUES, format="json")
    detail_url = f"{LIST_URL}{template.pk}/"
    if write == "update":
        return client.put(detail_url, NEW_VALUES, format="json")
    return client.delete(detail_url)


def _saved_templates():
    return list(EvalSummaryTemplate.objects.order_by("pk").values())


def _saved_names():
    return set(EvalSummaryTemplate.objects.values_list("name", flat=True))


def _assert_can_list(client, template):
    response = client.get(LIST_URL)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["templates"] == [
        {
            "id": str(template.pk),
            "name": template.name,
            "description": template.description,
            "criteria": template.criteria,
        }
    ]


@every_write
def test_signed_in_viewer_cannot_change_templates(viewer, workspace, template, write):
    saved = _saved_templates()

    response = _write(sign_in(viewer, workspace=workspace), write, template)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert _saved_templates() == saved


@every_write
def test_views_refuse_a_viewer_themselves(viewer, workspace, template, write):
    # A forced sign-in skips the role check made during authentication, so the
    # refusal here comes from the view's own permissions.
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=viewer)
    client.set_workspace(workspace)
    saved = _saved_templates()

    response = _write(client, write, template)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == VIEWER_READ_ONLY_CODE
    assert _saved_templates() == saved


@every_write
def test_support_session_cannot_change_templates(support_client, template, write):
    saved = _saved_templates()

    response = _write(support_client, write, template)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message
    assert _saved_templates() == saved


@every_write
def test_signed_in_member_can_change_templates(member, workspace, template, write):
    response = _write(sign_in(member, workspace=workspace), write, template)

    assert response.status_code == status.HTTP_200_OK, response.content
    expected_names = {
        "create": {"Saved summary", "New summary"},
        "update": {"New summary"},
        "delete": set(),
    }
    assert _saved_names() == expected_names[write]


@pytest.mark.parametrize("write", ["update", "delete"])
def test_member_cannot_change_another_organizations_template(member, workspace, write):
    foreign = _template(Organization.objects.create(name="Another Organization"))
    saved = _saved_templates()

    response = _write(sign_in(member, workspace=workspace), write, foreign)

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert _saved_templates() == saved


def test_viewer_can_list_templates(viewer, workspace, template):
    _assert_can_list(sign_in(viewer, workspace=workspace), template)


def test_support_session_can_list_templates(support_client, template):
    _assert_can_list(support_client, template)
