"""Dashboard endpoints only return rows from the caller's organization."""

import uuid

import pytest
from rest_framework.views import APIView

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import (
    AnnotationTypeChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Column, Dataset
from simulate.models.agent_definition import AgentDefinition
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.dashboard import Dashboard, DashboardWidget

DASHBOARD_URL = "/tracer/dashboard/"
AGENTS_URL = "/tracer/dashboard/simulation-agents/"
DATASET_METRICS_URL = "/tracer/dashboard/metrics/?workflow=dataset"


@pytest.fixture
def other_workspace(db):
    clear_workspace_context()
    other_org = Organization.objects.create(name="Other Organization")
    other_user = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    return Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )


@pytest.fixture
def other_dashboard(other_workspace):
    clear_workspace_context()
    dashboard = Dashboard.no_workspace_objects.create(
        workspace=other_workspace,
        name="Other Dashboard",
        description="Belongs to another organization",
    )
    DashboardWidget.no_workspace_objects.create(
        dashboard=dashboard,
        name="Other Widget",
        position=0,
        width=6,
        height=4,
        query_config={"project_ids": [str(uuid.uuid4())]},
        chart_config={"chart_type": "line"},
    )
    return dashboard


@pytest.fixture
def own_dashboard(user, workspace):
    return Dashboard.no_workspace_objects.create(
        workspace=workspace,
        name="Own Dashboard",
        description="Belongs to the caller",
        created_by=user,
        updated_by=user,
    )


@pytest.fixture
def client_without_workspace(user, organization, monkeypatch):
    """Client whose requests resolve an organization but no workspace."""
    initial = APIView.initial

    def initial_without_workspace(view, request, *args, **kwargs):
        request.organization = organization
        request.workspace = None
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", initial_without_workspace)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    return client


def _ids(response):
    return {row["id"] for row in response.json()["result"]}


@pytest.mark.django_db
def test_list_with_workspace_returns_only_own_organization_dashboards(
    auth_client, own_dashboard, other_dashboard
):
    response = auth_client.get(DASHBOARD_URL)

    assert response.status_code == 200
    ids = _ids(response)
    assert str(own_dashboard.id) in ids
    assert str(other_dashboard.id) not in ids


@pytest.mark.django_db
def test_list_without_workspace_returns_no_other_organization_dashboards(
    client_without_workspace, other_dashboard
):
    response = client_without_workspace.get(DASHBOARD_URL)

    assert response.status_code == 200
    assert str(other_dashboard.id) not in _ids(response)


@pytest.mark.django_db
def test_retrieve_other_organization_dashboard_without_workspace_is_a_miss(
    client_without_workspace, other_dashboard
):
    response = client_without_workspace.get(f"{DASHBOARD_URL}{other_dashboard.id}/")

    assert response.status_code in (400, 404)
    assert "Other Dashboard" not in response.content.decode()


@pytest.mark.django_db
def test_retrieve_other_organization_dashboard_with_workspace_is_a_miss(
    auth_client, other_dashboard
):
    response = auth_client.get(f"{DASHBOARD_URL}{other_dashboard.id}/")

    assert response.status_code in (400, 404)
    assert "Other Dashboard" not in response.content.decode()


@pytest.mark.django_db
def test_update_other_organization_dashboard_without_workspace_changes_nothing(
    client_without_workspace, other_dashboard
):
    response = client_without_workspace.patch(
        f"{DASHBOARD_URL}{other_dashboard.id}/",
        {"name": "Renamed"},
        format="json",
    )

    assert response.status_code in (400, 404)
    other_dashboard.refresh_from_db()
    assert other_dashboard.name == "Other Dashboard"


@pytest.mark.django_db
def test_delete_other_organization_dashboard_without_workspace_changes_nothing(
    client_without_workspace, other_dashboard
):
    response = client_without_workspace.delete(f"{DASHBOARD_URL}{other_dashboard.id}/")

    assert response.status_code in (400, 404)
    other_dashboard.refresh_from_db()
    assert other_dashboard.deleted is False
    live_widgets = DashboardWidget.no_workspace_objects.filter(
        dashboard=other_dashboard, deleted=False
    )
    assert live_widgets.count() == 1


@pytest.mark.django_db
def test_own_dashboard_update_and_delete_still_work(auth_client, own_dashboard):
    response = auth_client.patch(
        f"{DASHBOARD_URL}{own_dashboard.id}/",
        {"name": "Renamed Own"},
        format="json",
    )
    assert response.status_code == 200
    assert response.json()["result"]["name"] == "Renamed Own"

    response = auth_client.delete(f"{DASHBOARD_URL}{own_dashboard.id}/")
    assert response.status_code == 200
    own_dashboard.refresh_from_db()
    assert own_dashboard.deleted is True


def _agent(organization, workspace, name):
    clear_workspace_context()
    return AgentDefinition.no_workspace_objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="test agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.mark.django_db
def test_simulation_agents_without_workspace_skip_other_organization_rows(
    client_without_workspace, other_workspace
):
    other_agent = _agent(other_workspace.organization, None, "Other Agent")
    assert other_agent.workspace_id is None

    response = client_without_workspace.get(AGENTS_URL)

    assert response.status_code == 200
    ids = {a["id"] for a in response.json()["result"]["agents"]}
    assert str(other_agent.id) not in ids


@pytest.mark.django_db
def test_simulation_agents_with_workspace_still_return_own_agents(
    auth_client, organization, workspace, other_workspace
):
    own_agent = _agent(organization, workspace, "Own Agent")
    other_agent = _agent(other_workspace.organization, other_workspace, "Other")

    response = auth_client.get(AGENTS_URL)

    assert response.status_code == 200
    ids = {a["id"] for a in response.json()["result"]["agents"]}
    assert str(own_agent.id) in ids
    assert str(other_agent.id) not in ids


def _label_without_workspace(organization, name):
    clear_workspace_context()
    label = AnnotationsLabels.no_workspace_objects.create(
        name=name,
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=None,
    )
    label.refresh_from_db()
    assert label.workspace_id is None
    return label


def _column_without_workspace(organization, workspace, name):
    clear_workspace_context()
    dataset = Dataset.no_workspace_objects.create(
        name=f"{name} Dataset",
        organization=organization,
        workspace=workspace,
    )
    Dataset.no_workspace_objects.filter(id=dataset.id).update(workspace=None)
    dataset.refresh_from_db()
    assert dataset.workspace_id is None
    return Column.no_workspace_objects.create(
        name=name,
        data_type=DataTypeChoices.FLOAT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )


@pytest.mark.django_db
def test_dataset_metrics_without_workspace_skip_other_organization_rows(
    client_without_workspace, organization, workspace, other_workspace
):
    other_organization = other_workspace.organization
    own_label = _label_without_workspace(organization, "Own Label")
    other_label = _label_without_workspace(other_organization, "Other Label")
    own_column = _column_without_workspace(organization, workspace, "Own Score")
    other_column = _column_without_workspace(
        other_organization, other_workspace, "Other Score"
    )

    response = client_without_workspace.get(DATASET_METRICS_URL)

    assert response.status_code == 200
    result = response.json()["result"]
    label_ids = {m["name"] for m in result["annotation_metrics"]}
    column_ids = {c["name"] for c in result["custom_columns"]}
    assert str(own_label.id) in label_ids
    assert str(other_label.id) not in label_ids
    assert str(own_column.id) in column_ids
    assert str(other_column.id) not in column_ids


@pytest.mark.django_db
def test_dataset_metrics_with_workspace_still_return_own_labels(
    auth_client, organization, workspace, other_workspace
):
    clear_workspace_context()
    own_label = AnnotationsLabels.no_workspace_objects.create(
        name="Own Workspace Label",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
    )
    other_label = AnnotationsLabels.no_workspace_objects.create(
        name="Other Workspace Label",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=other_workspace.organization,
        workspace=other_workspace,
    )

    response = auth_client.get(DATASET_METRICS_URL)

    assert response.status_code == 200
    result = response.json()["result"]
    label_ids = {m["name"] for m in result["annotation_metrics"]}
    assert str(own_label.id) in label_ids
    assert str(other_label.id) not in label_ids


def _member_of(workspace, user, org_role, workspace_role):
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=workspace.organization,
        role=org_role,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=workspace_role,
        is_active=True,
        organization_membership=org_membership,
    )
    return user


@pytest.fixture
def home_organization(db):
    return Organization.objects.create(name="Creator Home Organization")


@pytest.fixture
def multi_org_creator(workspace, home_organization):
    """Owns another organization (its primary) and is a Member of the caller's."""
    clear_workspace_context()
    creator = User.objects.create_user(
        email=f"creator-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Multi Org Creator",
        organization=home_organization,
        organization_role=OrganizationRoles.OWNER,
    )
    return _member_of(
        workspace,
        creator,
        OrganizationRoles.MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
    )


@pytest.fixture
def viewer(workspace):
    clear_workspace_context()
    user = User.objects.create_user(
        email=f"viewer-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Viewer",
        organization=workspace.organization,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
    )
    return _member_of(
        workspace,
        user,
        OrganizationRoles.MEMBER_VIEW_ONLY,
        OrganizationRoles.WORKSPACE_VIEWER,
    )


@pytest.fixture
def client_as(workspace):
    clients = []

    def make(user):
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(workspace)
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.stop_workspace_injection()


def _assert_creator_is_slim(row, creator, home_organization, response):
    for field in ("created_by", "updated_by"):
        assert row[field] == {
            "id": str(creator.id),
            "name": creator.name,
            "email": creator.email,
        }
    body = response.content.decode()
    assert str(home_organization.id) not in body
    assert home_organization.name not in body


@pytest.mark.django_db
def test_dashboard_creator_does_not_expose_other_organization(
    client_as, workspace, viewer, multi_org_creator, home_organization
):
    dashboard = Dashboard.no_workspace_objects.create(
        workspace=workspace,
        name="Shared Dashboard",
        created_by=multi_org_creator,
        updated_by=multi_org_creator,
    )
    viewer_client = client_as(viewer)

    listed = viewer_client.get(DASHBOARD_URL)
    assert listed.status_code == 200
    rows = [r for r in listed.json()["result"] if r["id"] == str(dashboard.id)]
    assert len(rows) == 1
    _assert_creator_is_slim(rows[0], multi_org_creator, home_organization, listed)

    detail = viewer_client.get(f"{DASHBOARD_URL}{dashboard.id}/")
    assert detail.status_code == 200
    _assert_creator_is_slim(
        detail.json()["result"], multi_org_creator, home_organization, detail
    )


@pytest.mark.django_db
def test_dashboard_create_response_does_not_expose_creator_other_organization(
    client_as, multi_org_creator, home_organization
):
    response = client_as(multi_org_creator).post(
        DASHBOARD_URL, {"name": "Created By Multi Org"}, format="json"
    )

    assert response.status_code in (200, 201)
    _assert_creator_is_slim(
        response.json()["result"], multi_org_creator, home_organization, response
    )


@pytest.mark.django_db
def test_dashboard_creator_null_is_returned_as_null(auth_client, workspace):
    dashboard = Dashboard.no_workspace_objects.create(
        workspace=workspace, name="No Creator"
    )

    response = auth_client.get(f"{DASHBOARD_URL}{dashboard.id}/")

    assert response.status_code == 200
    assert response.json()["result"]["created_by"] is None
    assert response.json()["result"]["updated_by"] is None
