"""Who may create, delete and read a model's performance reports."""

from uuid import uuid4

import pytest
from rest_framework import status

from accounts.authentication import bearer_is_support_session
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from model_hub.models.ai_model import AIModel
from model_hub.models.performance_report import PerformanceReport
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.permissions.utils import VIEWER_READ_ONLY_CODE
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

REPORT_FIELDS = {
    "datasets": [],
    "filters": [],
    "breakdown": [],
    "aggregation": "daily",
    "start_date": "2026-01-01T00:00:00Z",
    "end_date": "2026-01-02T00:00:00Z",
}

every_write = pytest.mark.parametrize("method", ["post", "delete"])


def _workspace_user(organization, workspace, *, role, level, ws_role, ws_level):
    person = User.objects.create_user(
        email=f"performance-report-{uuid4().hex}@futureagi.com",
        password="testpassword123",
        name=f"Performance report {role}",
        organization=organization,
        organization_role=role,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=organization,
        role=role,
        level=level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=person,
        workspace=workspace,
        role=ws_role,
        level=ws_level,
        organization_membership=membership,
        is_active=True,
    )
    return person


@pytest.fixture
def member(organization, workspace):
    return _workspace_user(
        organization,
        workspace,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )


@pytest.fixture
def viewer(organization, workspace):
    return _workspace_user(
        organization,
        workspace,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
    )


@pytest.fixture
def report(organization, workspace):
    model = AIModel.objects.create(
        user_model_id="performance-report-model",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        organization=organization,
        workspace=workspace,
    )
    return PerformanceReport.no_workspace_objects.create(
        name="Daily quality",
        model=model,
        organization=organization,
        workspace=workspace,
        **REPORT_FIELDS,
    )


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _reports_url(report):
    return f"/model-hub/performance/report/{report.model_id}/"


def _write(client, method, report):
    if method == "post":
        body = {"name": "Weekly quality", **REPORT_FIELDS}
        return client.post(_reports_url(report), body, format="json")
    return client.delete(f"{_reports_url(report)}{report.pk}/")


def _stored_reports(report):
    """Every stored report of the model, deleted ones included."""
    rows = PerformanceReport.all_objects.filter(model_id=report.model_id)
    return list(rows.order_by("pk").values())


def _live_names(report):
    return {row["name"] for row in _stored_reports(report) if not row["deleted"]}


@every_write
def test_viewer_cannot_change_reports(viewer, workspace, report, method):
    rows = _stored_reports(report)
    assert [row["id"] for row in rows] == [report.pk]

    response = _write(sign_in(viewer, workspace=workspace), method, report)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert _stored_reports(report) == rows


@every_write
def test_view_refuses_a_viewer_without_the_sign_in_check(
    auth_client, viewer, report, method
):
    # A forced sign-in skips the write check made during authentication, so
    # this refusal comes from the view's own permissions.
    rows = _stored_reports(report)
    auth_client.force_authenticate(user=viewer)

    response = _write(auth_client, method, report)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == VIEWER_READ_ONLY_CODE
    assert _stored_reports(report) == rows


@every_write
@pytest.mark.parametrize("role", ["owner", "member"])
def test_support_session_cannot_change_reports(
    user, member, workspace, report, role, method
):
    rows = _stored_reports(report)
    assert [row["id"] for row in rows] == [report.pk]
    client = _support_client(user if role == "owner" else member, workspace)

    response = _write(client, method, report)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message
    assert _stored_reports(report) == rows


@pytest.mark.parametrize("role", ["owner", "member"])
def test_signed_in_writer_can_create_and_delete_reports(
    user, member, workspace, report, role
):
    client = sign_in(user if role == "owner" else member, workspace=workspace)

    created = _write(client, "post", report)

    assert created.status_code == status.HTTP_201_CREATED, created.content
    assert _live_names(report) == {"Daily quality", "Weekly quality"}

    deleted = _write(client, "delete", report)

    assert deleted.status_code == status.HTTP_200_OK, deleted.content
    assert _live_names(report) == {"Weekly quality"}


@pytest.mark.parametrize("reader", ["viewer", "support"])
def test_readers_can_list_reports(user, viewer, workspace, report, reader):
    if reader == "viewer":
        client = sign_in(viewer, workspace=workspace)
    else:
        client = _support_client(user, workspace)

    response = client.get(_reports_url(report))

    assert response.status_code == status.HTTP_200_OK, response.content
    assert [row["id"] for row in response.json()["results"]] == [str(report.pk)]
