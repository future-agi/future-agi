"""Support sessions can read and run saved SQL queries but not change them."""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.authentication import WORKSPACE_WRITE_DENIED, bearer_is_support_session
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in
from tracer.models.dashboard import Dashboard, DashboardWidget
from tracer.models.project import Project
from tracer.models.sql_query import SavedSQLQuery, SQLExecution
from tracer.sql_workbench import service
from tracer.sql_workbench.access import Actor

pytestmark = pytest.mark.django_db

SAVED_URL = "/tracer/saved-sql-query/"
RUN_SAVED_URL = "/tracer/sql-query/run-saved/"
MISSING_ID = "00000000-0000-4000-8000-000000000000"
SQL = "SELECT count() FROM spans"
WRITES = ["create", "update", "delete", "add-widget"]


def _support_client(user, workspace):
    access = start_sos_session(user, source="saved-sql-query-tests")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _write(client, operation, project, saved_id, dashboard):
    """Send one valid write. Each succeeds for a writer who manages the query."""
    detail_url = f"{SAVED_URL}{saved_id}/"
    project_id = str(project.id)
    if operation == "create":
        body = {
            "project_id": project_id,
            "name": "Created",
            "sql": SQL,
            "visibility": "project",
        }
        return client.post(SAVED_URL, body, format="json")
    if operation == "update":
        body = {"project_id": project_id, "name": "Renamed", "sql": SQL}
        return client.patch(detail_url, body, format="json")
    if operation == "delete":
        return client.delete(f"{detail_url}?project_id={project_id}")
    body = {"project_id": project_id, "dashboard_id": str(dashboard.id)}
    return client.post(f"{detail_url}add-widget/", body, format="json")


def _stored(project, dashboard):
    """Every saved query and widget row, soft-deleted ones included."""
    saved = SavedSQLQuery.all_objects.filter(project=project)
    widgets = DashboardWidget.all_objects.filter(dashboard=dashboard)
    return {
        "saved": list(saved.order_by("id").values()),
        "widgets": list(widgets.order_by("id").values()),
    }


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


@pytest.fixture
def member(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="saved-sql-member",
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
        prefix="saved-sql-viewer",
    )


@pytest.fixture
def project(organization, workspace):
    [project] = Project.no_workspace_objects.bulk_create(
        [
            Project(
                name="Saved SQL project",
                organization=organization,
                workspace=workspace,
                model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                trace_type="observe",
            )
        ]
    )
    return project


@pytest.fixture
def dashboard(user, workspace):
    return Dashboard.no_workspace_objects.create(
        workspace=workspace, name="Team dashboard", created_by=user
    )


@pytest.fixture
def saved(member, workspace, project, dashboard):
    """The member's shared query, already on the dashboard.

    The member owns it and the organization Owner manages every shared query, so
    only the kind of session can refuse either of them.
    """
    actor = Actor(member.id, workspace.organization_id, workspace.id)
    saved = service.save_query(
        actor,
        project_id=project.id,
        name="Span count",
        sql=SQL,
        visibility="project",
        chart={"type": "table"},
        window_hours=24,
    )
    service.add_widget(actor, project.id, saved.id, dashboard.id)
    return saved


@pytest.mark.parametrize("operation", WRITES)
@pytest.mark.parametrize("role", ["owner", "member"])
def test_support_session_cannot_change_saved_queries(
    role, operation, user, member, workspace, project, dashboard, saved
):
    before = _stored(project, dashboard)
    assert (len(before["saved"]), len(before["widgets"])) == (1, 1)
    client = _support_client(user if role == "owner" else member, workspace)

    response = _write(client, operation, project, saved.id, dashboard)

    _assert_support_refused(response)
    assert _stored(project, dashboard) == before


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", SAVED_URL),
        ("patch", f"{SAVED_URL}not-a-uuid/"),
        ("delete", f"{SAVED_URL}{MISSING_ID}/"),
        ("post", f"{SAVED_URL}{MISSING_ID}/add-widget/"),
    ],
    ids=WRITES,
)
def test_support_session_refusal_comes_before_validation_and_lookup(
    method, path, user, workspace
):
    client = _support_client(user, workspace)

    response = getattr(client, method)(path, {}, format="json")

    _assert_support_refused(response)


@pytest.mark.parametrize("role", ["owner", "member"])
def test_support_session_can_list_and_open_saved_queries(
    role, user, member, workspace, project, saved
):
    client = _support_client(user if role == "owner" else member, workspace)
    params = {"project_id": str(project.id)}

    listed = client.get(SAVED_URL, params)
    opened = client.get(f"{SAVED_URL}{saved.id}/", params)

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert [item["id"] for item in listed.json()["items"]] == [str(saved.id)]
    assert opened.status_code == status.HTTP_200_OK, opened.content
    assert opened.json()["name"] == "Span count"
    assert opened.json()["sql"] == SQL


def test_support_session_can_run_a_saved_query(user, workspace, project, saved):
    client = _support_client(user, workspace)
    body = {"project_id": str(project.id), "saved_query_id": str(saved.id)}

    # The test transaction never commits, so the run is queued but not dispatched.
    with patch("tracer.sql_workbench.service.connection_config"):
        response = client.post(RUN_SAVED_URL, body, format="json")

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    job = SQLExecution.objects.get(project=project)
    assert response.json()["id"] == str(job.id)
    assert job.created_by_id == user.id
    assert job.sql == SQL


@pytest.mark.parametrize("role", ["owner", "member"])
def test_writer_can_create_update_add_and_delete_a_saved_query(
    role, user, member, workspace, project, dashboard
):
    writer = user if role == "owner" else member
    client = sign_in(writer, workspace=workspace)

    created = _write(client, "create", project, None, dashboard)
    assert created.status_code == status.HTTP_201_CREATED, created.content
    row = SavedSQLQuery.no_workspace_objects.get(project=project)
    assert created.json()["id"] == str(row.id)
    assert row.created_by_id == writer.id

    updated = _write(client, "update", project, row.id, dashboard)
    assert updated.status_code == status.HTTP_200_OK, updated.content
    row.refresh_from_db()
    assert row.name == "Renamed"

    added = _write(client, "add-widget", project, row.id, dashboard)
    assert added.status_code == status.HTTP_201_CREATED, added.content
    widget = DashboardWidget.no_workspace_objects.get(dashboard=dashboard)
    assert added.json()["id"] == str(widget.id)
    assert widget.query_config["saved_query_id"] == str(row.id)

    deleted = _write(client, "delete", project, row.id, dashboard)
    assert deleted.status_code == status.HTTP_204_NO_CONTENT, deleted.content
    assert not SavedSQLQuery.no_workspace_objects.filter(project=project).exists()


@pytest.mark.parametrize("operation", WRITES)
@pytest.mark.parametrize("make_client", [sign_in, _support_client])
def test_viewer_keeps_the_workspace_write_refusal(
    make_client, operation, viewer, workspace, project, dashboard, saved
):
    before = _stored(project, dashboard)
    client = make_client(viewer, workspace=workspace)

    response = _write(client, operation, project, saved.id, dashboard)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] != "support_session"
    assert body["detail"] == WORKSPACE_WRITE_DENIED
    assert _stored(project, dashboard) == before


@pytest.mark.parametrize("operation", WRITES)
def test_unauthenticated_writes_are_unauthorized(operation, project, dashboard, saved):
    before = _stored(project, dashboard)

    response = _write(SignedInClient(), operation, project, saved.id, dashboard)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.content
    assert _stored(project, dashboard) == before
