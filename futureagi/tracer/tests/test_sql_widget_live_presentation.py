"""Dashboard widgets built from a saved SQL query show its live name and chart."""

import json
import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.dashboard import Dashboard, DashboardWidget
from tracer.models.project import Project
from tracer.models.sql_query import SavedSQLQuery
from tracer.serializers.dashboard import DashboardDetailSerializer
from tracer.sql_workbench import service
from tracer.sql_workbench.access import Actor

pytestmark = pytest.mark.django_db

SQL = "SELECT count() FROM spans"
TABLE = {"type": "table"}
BAR = {"type": "bar", "x": "name", "y": "n"}


@pytest.fixture
def actor(user, workspace):
    return Actor(user.id, user.organization_id, workspace.id)


def _project(user, workspace) -> Project:
    return Project.no_workspace_objects.create(
        name=f"sql-widget-{uuid.uuid4().hex[:6]}",
        organization=user.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _sql_widget(dashboard, saved, project_id, name: str) -> DashboardWidget:
    return DashboardWidget.no_workspace_objects.create(
        dashboard=dashboard,
        name=name,
        query_config={
            "source": "sql",
            "saved_query_id": str(saved.id),
            "project_id": str(project_id),
        },
        chart_config={"type": "line"},
    )


@pytest.fixture
def project(user, workspace):
    return _project(user, workspace)


@pytest.fixture
def dashboard(user, workspace):
    return Dashboard.no_workspace_objects.create(
        workspace=workspace, name="team", created_by=user, updated_by=user
    )


def _save(actor, project, name="q", visibility="project"):
    return service.save_query(
        actor,
        project_id=project.id,
        name=name,
        sql=SQL,
        visibility=visibility,
        chart=TABLE,
        window_hours=24,
    )


def _rename(actor, project, saved, **changes):
    service.update_saved(
        actor,
        saved.id,
        project_id=project.id,
        name=changes.pop("name", saved.name),
        sql=SQL,
        **changes,
    )


def _detail_widgets(client, dashboard):
    response = client.get(f"/tracer/dashboard/{dashboard.id}/")
    assert response.status_code == 200, response.content
    return {w["id"]: w for w in response.json()["result"]["widgets"]}


def _list_rows(response):
    body = response.json()
    if isinstance(body, dict):
        body = body.get("result", body)
        if isinstance(body, dict):
            body = body.get("results", body)
    return {w["id"]: w for w in body}


def test_dashboard_shows_saved_query_name_and_chart_after_edit(
    auth_client, actor, project, dashboard
):
    saved = _save(actor, project)
    widget = service.add_widget(actor, project.id, saved.id, dashboard.id)

    _rename(actor, project, saved, name="q renamed", chart=BAR)

    shown = _detail_widgets(auth_client, dashboard)[str(widget.id)]
    assert shown["name"] == "q renamed"
    assert shown["chart_config"] == BAR


def test_dashboard_shows_live_values_for_already_drifted_widget(
    auth_client, actor, project, dashboard
):
    saved = _save(actor, project)
    widget = service.add_widget(actor, project.id, saved.id, dashboard.id)
    SavedSQLQuery.no_workspace_objects.filter(id=saved.id).update(
        name="live", chart={"type": "bar"}
    )
    DashboardWidget.no_workspace_objects.filter(id=widget.id).update(
        name="stale", chart_config={"type": "line"}
    )

    shown = _detail_widgets(auth_client, dashboard)[str(widget.id)]
    assert shown["name"] == "live"
    assert shown["chart_config"] == {"type": "bar"}
    widget.refresh_from_db()
    assert widget.name == "stale"


def test_dashboard_falls_back_to_widget_copy_for_deleted_or_private_query(
    auth_client, actor, project, dashboard
):
    deleted = _save(actor, project, name="gone")
    deleted_widget = service.add_widget(actor, project.id, deleted.id, dashboard.id)
    service.delete_saved(actor, project.id, deleted.id)

    private = _save(actor, project, name="shared once")
    private_widget = service.add_widget(actor, project.id, private.id, dashboard.id)
    _rename(actor, project, private, name="secret", chart=BAR, visibility="private")

    shown = _detail_widgets(auth_client, dashboard)
    assert shown[str(deleted_widget.id)]["name"] == "gone"
    assert shown[str(deleted_widget.id)]["chart_config"] == TABLE
    assert shown[str(private_widget.id)]["name"] == "shared once"
    assert shown[str(private_widget.id)]["chart_config"] == TABLE


def test_dashboard_never_shows_other_tenant_saved_query(user, actor, project):
    saved = _save(actor, project, name="tenant secret")
    _rename(actor, project, saved, chart=BAR)
    other_org = Organization.objects.create(name=f"other-{uuid.uuid4()}")
    other_workspace = Workspace.no_workspace_objects.create(
        name="other", organization=other_org, created_by=user
    )
    other_dashboard = Dashboard.no_workspace_objects.create(
        workspace=other_workspace, name="theirs"
    )
    foreign = _sql_widget(other_dashboard, saved, project.id, name="their copy")

    widgets = DashboardDetailSerializer(other_dashboard).data["widgets"]
    shown = {w["id"]: w for w in widgets}[str(foreign.id)]
    assert shown["name"] == "their copy"
    assert shown["chart_config"] == {"type": "line"}


@pytest.mark.parametrize(
    "case, shows_live",
    [
        ("in_scope", True),
        ("other_workspace_same_org", False),
        ("project_id_mismatch", False),
        ("non_observe_project", False),
    ],
)
def test_widget_outside_saved_query_scope_shows_stored_copy(
    user, workspace, actor, project, dashboard, case, shows_live
):
    saved = _save(actor, project)
    _rename(actor, project, saved, name="live", chart=BAR)
    target, project_id = dashboard, project.id
    if case == "other_workspace_same_org":
        other_workspace = Workspace.no_workspace_objects.create(
            name="sibling", organization=user.organization, created_by=user
        )
        target = Dashboard.no_workspace_objects.create(
            workspace=other_workspace, name="sibling"
        )
    elif case == "project_id_mismatch":
        project_id = _project(user, workspace).id
    elif case == "non_observe_project":
        Project.no_workspace_objects.filter(id=project.id).update(
            trace_type="experiment"
        )
    widget = _sql_widget(target, saved, project_id, name="stored copy")

    widgets = DashboardDetailSerializer(target).data["widgets"]
    shown = {w["id"]: w for w in widgets}[str(widget.id)]
    expected = ("live", BAR) if shows_live else ("stored copy", {"type": "line"})
    assert (shown["name"], shown["chart_config"]) == expected


def test_widget_patch_response_shows_saved_query_values(
    auth_client, actor, project, dashboard
):
    saved = _save(actor, project)
    widget = service.add_widget(actor, project.id, saved.id, dashboard.id)
    _rename(actor, project, saved, name="q renamed", chart=BAR)

    response = auth_client.patch(
        f"/tracer/dashboard/{dashboard.id}/widgets/{widget.id}/",
        {"width": 6},
        format="json",
    )

    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["name"] == "q renamed"
    assert result["chart_config"] == BAR
    widget.refresh_from_db()
    assert widget.name == "q"
    assert widget.chart_config == TABLE


def test_widget_list_shows_saved_query_values_in_constant_queries(
    auth_client, actor, project, dashboard
):
    saved = _save(actor, project)
    first = service.add_widget(actor, project.id, saved.id, dashboard.id)
    second = service.add_widget(actor, project.id, saved.id, dashboard.id)
    other = DashboardWidget.no_workspace_objects.create(
        dashboard=dashboard, name="metric", query_config={}, chart_config={}
    )
    _rename(actor, project, saved, name="q renamed", chart=BAR)
    path = f"/tracer/dashboard/{dashboard.id}/widgets/"

    with CaptureQueriesContext(connection) as two:
        response = auth_client.get(path)
    assert response.status_code == 200, response.content
    rows = _list_rows(response)
    for widget in (first, second):
        assert rows[str(widget.id)]["name"] == "q renamed"
        assert rows[str(widget.id)]["chart_config"] == BAR
    assert rows[str(other.id)]["name"] == "metric"

    service.add_widget(actor, project.id, saved.id, dashboard.id)
    with CaptureQueriesContext(connection) as three:
        assert auth_client.get(path).status_code == 200
    assert len(three) == len(two)


def test_shared_dashboard_shows_saved_query_name_after_edit(
    api_client, auth_client, actor, project, dashboard
):
    saved = _save(actor, project)
    widget = service.add_widget(actor, project.id, saved.id, dashboard.id)
    private = _save(actor, project, name="shared once")
    service.add_widget(actor, project.id, private.id, dashboard.id)
    _rename(actor, project, saved, name="q renamed", chart=BAR)
    _rename(actor, project, private, name="secret", visibility="private")
    link = auth_client.post(
        "/tracer/shared-links/",
        {
            "resource_type": "dashboard",
            "resource_id": str(dashboard.id),
            "access_type": "public",
        },
        format="json",
    )
    assert link.status_code == 201, link.content

    resolved = api_client.get(f"/tracer/shared/{link.json()['result']['token']}/")

    assert resolved.status_code == 200, resolved.content
    names = [w["name"] for w in resolved.json()["data"]["widgets"]]
    assert "q renamed" in names
    assert "shared once" in names
    assert "secret" not in names
    widget.refresh_from_db()
    assert widget.name == "q"


def test_every_read_path_shows_the_same_name_and_chart_after_edit(
    api_client, auth_client, actor, project, dashboard
):
    saved = _save(actor, project)
    widget = service.add_widget(actor, project.id, saved.id, dashboard.id)
    # A stale stored copy whose chart_type would leak if a path read it.
    DashboardWidget.no_workspace_objects.filter(id=widget.id).update(
        name="stale", chart_config={"type": "table", "chart_type": "line"}
    )
    _rename(actor, project, saved, name="q renamed", chart=BAR)
    key = str(widget.id)

    detail = _detail_widgets(auth_client, dashboard)[key]
    listed = _list_rows(auth_client.get(f"/tracer/dashboard/{dashboard.id}/widgets/"))
    export = auth_client.get(f"/tracer/dashboard/{dashboard.id}/export/")
    assert export.status_code == 200, export.content
    (exported,) = export.json()["result"]["dashboard"]["widgets"]
    link = auth_client.post(
        "/tracer/shared-links/",
        {
            "resource_type": "dashboard",
            "resource_id": str(dashboard.id),
            "access_type": "public",
        },
        format="json",
    )
    assert link.status_code == 201, link.content
    resolved = api_client.get(f"/tracer/shared/{link.json()['result']['token']}/")
    assert resolved.status_code == 200, resolved.content
    (shared,) = resolved.json()["data"]["widgets"]

    shown = {
        (w["name"], json.dumps(w["chart_config"], sort_keys=True))
        for w in (detail, listed[key], exported)
    }
    assert shown == {("q renamed", json.dumps(BAR, sort_keys=True))}
    assert shared["name"] == "q renamed"
    # The live chart has no chart_type, so the stale copy's "line" must not show.
    assert shared["chart_config"]["chart_type"] is None


def test_dashboard_export_carries_saved_query_name_and_chart(
    auth_client, actor, project, dashboard
):
    saved = _save(actor, project)
    service.add_widget(actor, project.id, saved.id, dashboard.id)
    _rename(actor, project, saved, name="q renamed", chart=BAR)

    response = auth_client.get(f"/tracer/dashboard/{dashboard.id}/export/")

    assert response.status_code == 200, response.content
    exported = response.json()["result"]["dashboard"]["widgets"]
    assert [(w["name"], w["chart_config"]) for w in exported] == [("q renamed", BAR)]
