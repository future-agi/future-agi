import hashlib
import json
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc.constants.roles import OrganizationRoles
from tracer.models.dashboard import Dashboard, DashboardWidget
from tracer.models.project import Project
from tracer.models.shared_link import (
    SharedLink,
    SharedLinkAccess,
    generate_share_token,
)


@pytest.mark.django_db
def test_trace_shared_link_lifecycle_resolves_valid_token(
    api_client,
    auth_client,
    organization,
    trace,
    observation_span,
    user,
):
    response = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "trace",
            "resource_id": str(trace.id),
            "access_type": "public",
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED
    public_link = response.json()["result"]
    assert public_link["resource_type"] == "trace"
    assert public_link["access_type"] == "public"
    assert public_link["access_list"] == []
    assert public_link["share_url"].endswith(f"/shared/{public_link['token']}")

    detail_response = auth_client.get(f"/tracer/shared-links/{public_link['id']}/")
    assert detail_response.status_code == status.HTTP_200_OK
    assert detail_response.json()["result"]["id"] == public_link["id"]

    list_response = auth_client.get(
        "/tracer/shared-links/",
        data={"resource_type": "trace", "resource_id": str(trace.id)},
    )
    assert list_response.status_code == status.HTTP_200_OK
    listed_ids = {row["id"] for row in list_response.json()["result"]}
    assert public_link["id"] in listed_ids

    resolved = api_client.get(f"/tracer/shared/{public_link['token']}/")
    assert resolved.status_code == status.HTTP_200_OK
    payload = resolved.json()
    assert payload["resource_type"] == "trace"
    assert payload["resource_id"] == str(trace.id)
    assert payload["access_type"] == "public"
    assert payload["data"]["trace"]["id"] == str(trace.id)
    assert payload["data"]["trace"]["project_id"] == str(trace.project_id)
    assert payload["data"]["summary"]["total_spans"] == 1
    assert (
        payload["data"]["observation_spans"][0]["observation_span"]["id"]
        == observation_span.id
    )

    restricted_response = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "trace",
            "resource_id": str(trace.id),
            "access_type": "restricted",
            "emails": ["viewer@example.com"],
        },
        format="json",
    )
    assert restricted_response.status_code == status.HTTP_201_CREATED
    restricted_link = restricted_response.json()["result"]
    assert [entry["email"] for entry in restricted_link["access_list"]] == [
        "viewer@example.com"
    ]

    updated_expiry = timezone.now() + timedelta(days=1)
    patch_response = auth_client.patch(
        f"/tracer/shared-links/{restricted_link['id']}/",
        data={"expires_at": updated_expiry.isoformat()},
        format="json",
    )
    assert patch_response.status_code == status.HTTP_200_OK
    assert patch_response.json()["result"]["expires_at"] is not None

    put_response = auth_client.put(
        f"/tracer/shared-links/{restricted_link['id']}/",
        data={
            "access_type": "restricted",
            "expires_at": updated_expiry.isoformat(),
        },
        format="json",
    )
    assert put_response.status_code == status.HTTP_200_OK
    assert put_response.json()["result"]["access_type"] == "restricted"

    add_access = auth_client.post(
        f"/tracer/shared-links/{restricted_link['id']}/access/",
        data={"emails": ["second-viewer@example.com"]},
        format="json",
    )
    assert add_access.status_code == status.HTTP_201_CREATED
    added_access = add_access.json()["result"][0]
    assert added_access["email"] == "second-viewer@example.com"

    remove_access = auth_client.delete(
        f"/tracer/shared-links/{restricted_link['id']}/access/{added_access['id']}/"
    )
    assert remove_access.status_code == status.HTTP_200_OK

    unauthenticated = api_client.get(f"/tracer/shared/{restricted_link['token']}/")
    assert unauthenticated.status_code == status.HTTP_401_UNAUTHORIZED
    assert unauthenticated.data["code"] == "not_authenticated"

    creator_resolved = auth_client.get(f"/tracer/shared/{restricted_link['token']}/")
    assert creator_resolved.status_code == status.HTTP_200_OK
    assert creator_resolved.json()["data"]["trace"]["id"] == str(trace.id)

    viewer = User.objects.create_user(
        email="viewer@example.com",
        password="testpassword123",
        name="Shared Link Viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    api_client.force_authenticate(user=viewer)
    viewer_resolved = api_client.get(f"/tracer/shared/{restricted_link['token']}/")
    assert viewer_resolved.status_code == status.HTTP_200_OK
    assert viewer_resolved.json()["data"]["trace"]["id"] == str(trace.id)

    revoke_response = auth_client.delete(f"/tracer/shared-links/{public_link['id']}/")
    assert revoke_response.status_code == status.HTTP_200_OK

    revoked = api_client.get(f"/tracer/shared/{public_link['token']}/")
    assert revoked.status_code == status.HTTP_410_GONE
    assert revoked.data["code"] == "gone"

    expired_link = SharedLink.objects.create(
        resource_type="trace",
        resource_id=str(trace.id),
        access_type="public",
        created_by=user,
        organization=trace.project.organization,
        workspace=trace.project.workspace,
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    expired = api_client.get(f"/tracer/shared/{expired_link.token}/")
    assert expired.status_code == status.HTTP_410_GONE
    assert "expired" in expired.data["detail"]


SHARED_DASHBOARD_KEYS = {"name", "description", "widget_count", "widgets"}
SHARED_WIDGET_KEYS = {
    "name",
    "description",
    "width",
    "height",
    "chart_config",
    "query_config",
}
SHARED_METRIC_KEYS = {"display_name", "aggregation"}


def _share_dashboard(client, dashboard, access_type="public", emails=None):
    data = {
        "resource_type": "dashboard",
        "resource_id": str(dashboard.id),
        "access_type": access_type,
    }
    if emails is not None:
        data["emails"] = emails
    return client.post("/tracer/shared-links/", data=data, format="json")


def _assert_shared_dashboard_keys(data):
    assert set(data) == SHARED_DASHBOARD_KEYS
    for widget in data["widgets"]:
        assert set(widget) == SHARED_WIDGET_KEYS
        assert set(widget["chart_config"]) == {"chart_type"}
        assert set(widget["query_config"]) == {"metrics", "time_range"}
        assert set(widget["query_config"]["time_range"]) == {"preset"}
        for metric in widget["query_config"]["metrics"]:
            assert set(metric) == SHARED_METRIC_KEYS


@pytest.fixture
def rich_dashboard(workspace, user):
    dashboard = Dashboard.objects.create(
        workspace=workspace,
        name="Shared dashboard",
        description="Dashboard resolved through a share token",
        created_by=user,
        updated_by=user,
    )
    latency = DashboardWidget.objects.create(
        dashboard=dashboard,
        name="Latency widget",
        description="p95 latency",
        position=0,
        width=6,
        height=4,
        query_config={
            "workflow": "observe",
            "project_ids": [str(uuid.uuid4())],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [
                {
                    "id": "m0",
                    "name": "latency",
                    "display_name": "Latency",
                    "type": "system_metric",
                    "aggregation": "p95",
                    "filters": [{"column_id": "user_id"}],
                },
                {
                    "id": str(uuid.uuid4()),
                    "name": "Reviewer verdict",
                    "type": "annotation_metric",
                    "label_id": str(uuid.uuid4()),
                    "aggregation": "count",
                },
            ],
            "filters": [{"column_id": "customer_email"}],
            "breakdowns": [{"name": "customer.attr", "type": "custom_attribute"}],
        },
        chart_config={"chart_type": "line", "visible_series": ["a"]},
        created_by=user,
    )
    cost = DashboardWidget.objects.create(
        dashboard=dashboard,
        name="Cost widget",
        position=1,
        width=12,
        height=3,
        query_config={
            "timeRange": {"preset": "30D"},
            "metrics": [{"displayName": "Cost", "aggregation": "sum"}],
        },
        chart_config={"chart_type": "metric"},
        created_by=user,
    )
    DashboardWidget.objects.create(
        dashboard=dashboard,
        name="Deleted widget",
        position=2,
        deleted=True,
        created_by=user,
    )
    return dashboard, latency, cost


def _expected_rich_dashboard():
    return {
        "name": "Shared dashboard",
        "description": "Dashboard resolved through a share token",
        "widget_count": 2,
        "widgets": [
            {
                "name": "Latency widget",
                "description": "p95 latency",
                "width": 6,
                "height": 4,
                "chart_config": {"chart_type": "line"},
                "query_config": {
                    "metrics": [
                        {"display_name": "Latency", "aggregation": "p95"},
                        {"display_name": "Metric", "aggregation": "count"},
                    ],
                    "time_range": {"preset": "7D"},
                },
            },
            {
                "name": "Cost widget",
                "description": "",
                "width": 12,
                "height": 3,
                "chart_config": {"chart_type": "metric"},
                "query_config": {
                    "metrics": [{"display_name": "Cost", "aggregation": "sum"}],
                    "time_range": {"preset": "30D"},
                },
            },
        ],
    }


@pytest.mark.django_db
def test_public_dashboard_link_returns_only_the_fields_the_shared_page_renders(
    api_client,
    auth_client,
    rich_dashboard,
):
    dashboard, latency, cost = rich_dashboard
    response = _share_dashboard(auth_client, dashboard)
    assert response.status_code == status.HTTP_201_CREATED
    token = response.json()["result"]["token"]

    resolved = api_client.get(f"/tracer/shared/{token}/")
    assert resolved.status_code == status.HTTP_200_OK
    payload = resolved.json()
    assert payload["resource_type"] == "dashboard"
    assert "resource_id" not in payload
    _assert_shared_dashboard_keys(payload["data"])
    assert payload["data"] == _expected_rich_dashboard()
    body_text = resolved.content.decode()
    assert str(dashboard.id) not in body_text
    assert str(latency.id) not in body_text
    assert str(cost.id) not in body_text

    # The in-app API keeps its full contract; only the share link is trimmed.
    in_app = auth_client.get(f"/tracer/dashboard/{dashboard.id}/")
    assert in_app.status_code == status.HTTP_200_OK
    in_app_widget = in_app.json()["result"]["widgets"][0]
    assert "project_ids" in in_app_widget["query_config"]


@pytest.mark.django_db
def test_restricted_dashboard_link_enforces_acl_and_returns_the_same_fields(
    api_client,
    auth_client,
    organization,
    rich_dashboard,
):
    dashboard, _latency, _cost = rich_dashboard
    response = _share_dashboard(
        auth_client,
        dashboard,
        access_type="restricted",
        emails=["dashboard-viewer@example.com"],
    )
    assert response.status_code == status.HTTP_201_CREATED
    token = response.json()["result"]["token"]

    anonymous = api_client.get(f"/tracer/shared/{token}/")
    assert anonymous.status_code == status.HTTP_401_UNAUTHORIZED
    assert "data" not in anonymous.json()

    outsider = User.objects.create_user(
        email="dashboard-outsider@example.com",
        password="testpassword123",
        name="Not On The List",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    api_client.force_authenticate(user=outsider)
    forbidden = api_client.get(f"/tracer/shared/{token}/")
    assert forbidden.status_code == status.HTTP_403_FORBIDDEN
    assert "data" not in forbidden.json()

    viewer = User.objects.create_user(
        email="dashboard-viewer@example.com",
        password="testpassword123",
        name="On The List",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    api_client.force_authenticate(user=viewer)
    allowed = api_client.get(f"/tracer/shared/{token}/")
    creator = auth_client.get(f"/tracer/shared/{token}/")

    assert allowed.status_code == status.HTTP_200_OK
    assert creator.status_code == status.HTTP_200_OK
    for resolved in (allowed, creator):
        payload = resolved.json()
        assert "resource_id" not in payload
        data = payload["data"]
        _assert_shared_dashboard_keys(data)
        assert data == _expected_rich_dashboard()


@pytest.mark.django_db
def test_shared_dashboard_resolves_widgets_with_unexpected_config_types(
    api_client,
    auth_client,
    workspace,
    user,
):
    dashboard = Dashboard.objects.create(
        workspace=workspace, name="Legacy dashboard", created_by=user
    )
    DashboardWidget.objects.create(
        dashboard=dashboard,
        name="Scalar configs",
        position=0,
        query_config="not-an-object",
        chart_config=["line"],
    )
    DashboardWidget.objects.create(
        dashboard=dashboard,
        name="Bad values",
        position=1,
        query_config={
            "time_range": {"preset": {"nested": "value"}},
            "metrics": [
                "latency",
                None,
                42,
                ["nested"],
                {"aggregation": "avg"},
                {"display_name": {"nested": "value"}, "name": "tokens"},
                {"name": "errors", "aggregation": "not_an_aggregation"},
            ],
        },
        chart_config={"chart_type": "not_a_chart"},
    )
    DashboardWidget.objects.create(
        dashboard=dashboard,
        name="Metrics not a list",
        position=2,
        query_config={"metrics": {"name": "x"}, "time_range": "7D"},
        chart_config={},
    )

    response = _share_dashboard(auth_client, dashboard)
    assert response.status_code == status.HTTP_201_CREATED
    resolved = api_client.get(f"/tracer/shared/{response.json()['result']['token']}/")

    assert resolved.status_code == status.HTTP_200_OK
    payload = resolved.json()
    assert "resource_id" not in payload
    data = payload["data"]
    _assert_shared_dashboard_keys(data)
    assert data["widget_count"] == 3
    empty_query = {"metrics": [], "time_range": {"preset": None}}
    assert [
        (w["name"], w["chart_config"], w["query_config"]) for w in data["widgets"]
    ] == [
        ("Scalar configs", {"chart_type": None}, empty_query),
        (
            "Bad values",
            {"chart_type": None},
            {
                "metrics": [
                    {"display_name": "Metric", "aggregation": "avg"},
                    {"display_name": "tokens", "aggregation": None},
                    {"display_name": "errors", "aggregation": None},
                ],
                "time_range": {"preset": None},
            },
        ),
        ("Metrics not a list", {"chart_type": None}, empty_query),
    ]


@pytest.mark.django_db
def test_shared_dashboard_resolves_topics_widget_chart_type(
    api_client,
    auth_client,
    workspace,
    user,
):
    from tracer.services.topics.dashboard_widget import add_view

    added = add_view(workspace=workspace, user=user, view="moved")
    dashboard = Dashboard.objects.get(id=added["dashboard_id"])

    response = _share_dashboard(auth_client, dashboard)
    assert response.status_code == status.HTTP_201_CREATED
    resolved = api_client.get(f"/tracer/shared/{response.json()['result']['token']}/")

    assert resolved.status_code == status.HTTP_200_OK
    data = resolved.json()["data"]
    _assert_shared_dashboard_keys(data)
    assert [(w["name"], w["chart_config"]) for w in data["widgets"]] == [
        ("What moved this week", {"chart_type": "topics"})
    ]


def _shared_metric(metric):
    from tracer.views.shared_link import _serialize_shared_dashboard_metric

    return _serialize_shared_dashboard_metric(metric)


def test_shared_metric_system_metric_falls_back_to_its_name():
    shared = _shared_metric(
        {"type": "system_metric", "name": "latency", "aggregation": "avg"}
    )
    assert shared == {"display_name": "latency", "aggregation": "avg"}


def test_shared_metric_eval_metric_keeps_its_display_name():
    shared = _shared_metric(
        {
            "type": "eval_metric",
            "name": str(uuid.uuid4()),
            "display_name": "Toxicity",
            "aggregation": "avg",
        }
    )
    assert shared["display_name"] == "Toxicity"


@pytest.mark.parametrize("display_name", [None, "", "   "])
def test_shared_metric_eval_metric_without_usable_name_is_labelled_metric(
    display_name,
):
    metric = {"type": "eval_metric", "name": str(uuid.uuid4()), "aggregation": "avg"}
    if display_name is not None:
        metric["display_name"] = display_name
    assert _shared_metric(metric) == {"display_name": "Metric", "aggregation": "avg"}


def test_shared_metric_custom_column_with_uuid_name_is_labelled_metric():
    shared = _shared_metric(
        {"type": "custom_column", "name": str(uuid.uuid4()), "aggregation": "sum"}
    )
    assert shared == {"display_name": "Metric", "aggregation": "sum"}


def test_shared_metric_non_system_name_is_never_used_as_the_label():
    shared = _shared_metric({"type": "custom_column", "name": "revenue"})
    assert shared["display_name"] == "Metric"


@pytest.mark.parametrize("key", ["display_name", "displayName"])
def test_shared_metric_uuid_shaped_display_name_is_labelled_metric(key):
    shared = _shared_metric({"type": "eval_metric", key: str(uuid.uuid4())})
    assert shared["display_name"] == "Metric"


def test_shared_metric_system_metric_with_uuid_name_is_labelled_metric():
    shared = _shared_metric({"type": "system_metric", "name": str(uuid.uuid4())})
    assert shared["display_name"] == "Metric"


@pytest.mark.django_db
def test_project_shared_link_resolves_observe_project_payload(
    api_client,
    auth_client,
    observe_project,
):
    eval_config_id = str(uuid.uuid4())
    observe_project.config = [
        {
            "id": eval_config_id,
            "name": "Avg. x",
            "eval_template_id": str(uuid.uuid4()),
        }
    ]
    observe_project.metadata = {"internal": "secret-metadata"}
    observe_project.session_config = [
        {"id": "session_input", "name": "Session Input", "is_visible": True},
    ]
    observe_project.tags = ["internal-tag"]
    observe_project.save()

    response = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "project",
            "resource_id": str(observe_project.id),
            "access_type": "public",
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED
    link = response.json()["result"]

    resolved = api_client.get(f"/tracer/shared/{link['token']}/")
    assert resolved.status_code == status.HTTP_200_OK
    payload = resolved.json()
    assert payload["resource_type"] == "project"
    assert payload["resource_id"] == str(observe_project.id)
    assert payload["data"]["id"] == str(observe_project.id)
    assert payload["data"]["name"] == observe_project.name
    assert payload["data"]["trace_type"] == "observe"
    assert payload["data"]["model_type"] == observe_project.model_type
    assert (
        payload["data"]["url_path"]
        == f"/dashboard/observe/{observe_project.id}/llm-tracing"
    )
    assert set(payload["data"]) == {
        "id",
        "name",
        "trace_type",
        "model_type",
        "workspace",
        "created_at",
        "updated_at",
        "url_path",
    }
    serialized = json.dumps(payload["data"])
    assert eval_config_id not in serialized
    assert str(observe_project.organization_id) not in serialized


@pytest.mark.django_db
def test_shared_link_create_rejects_unsupported_and_cross_workspace_resources(
    auth_client,
    organization,
    user,
):
    unsupported_id = str(uuid.uuid4())
    unsupported = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "eval_run",
            "resource_id": unsupported_id,
            "access_type": "public",
        },
        format="json",
    )
    assert unsupported.status_code == status.HTTP_400_BAD_REQUEST
    assert not SharedLink.no_workspace_objects.filter(
        resource_type="eval_run",
        resource_id=unsupported_id,
    ).exists()

    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Other Shared Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        created_by=user,
    )
    other_project = Project.no_workspace_objects.create(
        name=f"Other Workspace Project {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )

    cross_workspace = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "project",
            "resource_id": str(other_project.id),
            "access_type": "public",
        },
        format="json",
    )
    assert cross_workspace.status_code == status.HTTP_404_NOT_FOUND
    assert not SharedLink.no_workspace_objects.filter(
        resource_type="project",
        resource_id=str(other_project.id),
    ).exists()


@pytest.mark.django_db
def test_project_share_falls_back_to_user_org_when_request_org_unresolved(
    observe_project,
    user,
):
    """Sharing must resolve the org the same way the read paths do.

    Authentication sets ``request.organization`` to None whenever it cannot
    resolve one from the X-Organization-Id header, and every view that shows
    these resources falls back to the user's active membership
    (``ProjectView._request_organization``). When the share endpoint read the
    attribute bare instead, its existence check ran with ``organization=None``,
    matched nothing, and answered "Shared resource not found" for the very
    project the user had open.
    """
    from rest_framework.test import APIClient

    client = APIClient()
    client.force_authenticate(user=user)

    response = client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "project",
            "resource_id": str(observe_project.id),
            "access_type": "public",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED
    link = SharedLink.no_workspace_objects.get(id=response.json()["result"]["id"])
    assert link.organization_id == observe_project.organization_id


@pytest.fixture
def shared_run_test(db, organization, workspace):
    from simulate.models import AgentDefinition
    from simulate.models.run_test import RunTest
    from simulate.models.simulator_agent import SimulatorAgent

    agent = AgentDefinition.objects.create(
        agent_name="Shared Call Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1230001111",
        inbound=True,
        description="Agent for shared call tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator = SimulatorAgent.objects.create(
        name="Shared Call Simulator",
        prompt="You are a test simulator.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )
    return RunTest.objects.create(
        name="Shared Call Run",
        agent_definition=agent,
        simulator_agent=simulator,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def shared_test_execution(db, shared_run_test):
    from simulate.models.test_execution import TestExecution

    return TestExecution.objects.create(
        run_test=shared_run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=2,
        completed_calls=2,
        simulator_agent=shared_run_test.simulator_agent,
        agent_definition=shared_run_test.agent_definition,
    )


@pytest.fixture
def shared_scenario(db, organization, workspace, shared_run_test):
    from model_hub.models.choices import StatusType
    from simulate.models import Scenarios

    scenario = Scenarios.objects.create(
        name="Shared Call Scenario",
        description="Scenario for shared call tests",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=shared_run_test.agent_definition,
        status=StatusType.COMPLETED.value,
    )
    shared_run_test.scenarios.add(scenario)
    return scenario


@pytest.fixture
def voice_call(db, shared_test_execution, shared_scenario):
    from simulate.models.test_execution import CallExecution, CallTranscript

    call = CallExecution.objects.create(
        test_execution=shared_test_execution,
        scenario=shared_scenario,
        phone_number="+9100000001",
        status="completed",
        overall_score=0.9,
        duration_seconds=60,
        recording_url="https://example.com/recording.wav",
        call_metadata={"harness_outcome_status": "passed"},
    )
    CallTranscript.objects.create(
        call_execution=call,
        speaker_role=CallTranscript.SpeakerRole.USER,
        content="I need to return my order",
        start_time_ms=0,
        end_time_ms=1500,
    )
    return call


@pytest.fixture
def chat_call(db, organization, workspace, shared_test_execution, shared_scenario):
    from simulate.models.chat_message import ChatMessageModel
    from simulate.models.test_execution import CallExecution

    call = CallExecution.objects.create(
        test_execution=shared_test_execution,
        scenario=shared_scenario,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        status="completed",
        call_metadata={"harness_outcome_status": "failed"},
    )
    ChatMessageModel.objects.create(
        call_execution=call,
        role=ChatMessageModel.RoleChoices.USER,
        messages=["Where is my refund?"],
        content=[{"role": "user", "content": "Where is my refund?"}],
        session_id="chat-session-1",
        organization=organization,
        workspace=workspace,
    )
    return call


def _share_call(client, call, access_type="public", emails=None):
    data = {
        "resource_type": "call_execution",
        "resource_id": str(call.id),
        "access_type": access_type,
    }
    if emails is not None:
        data["emails"] = emails
    return client.post("/tracer/shared-links/", data=data, format="json")


@pytest.mark.django_db
def test_voice_call_shared_link_resolves_v3_call_detail_payload(
    api_client,
    auth_client,
    voice_call,
):
    response = _share_call(auth_client, voice_call)
    assert response.status_code == status.HTTP_201_CREATED
    link = response.json()["result"]
    assert link["resource_type"] == "call_execution"
    assert link["resource_id"] == str(voice_call.id)

    resolved = api_client.get(f"/tracer/shared/{link['token']}/")
    assert resolved.status_code == status.HTTP_200_OK
    payload = resolved.json()
    assert payload["resource_type"] == "call_execution"
    assert payload["resource_id"] == str(voice_call.id)
    data = payload["data"]
    assert data["id"] == str(voice_call.id)
    assert data["simulation_call_type"] == "voice"
    assert data["outcome"] == "passed"
    assert data["recordings"]["combined"] == "https://example.com/recording.wav"
    assert [row["content"] for row in data["transcript"]] == [
        "I need to return my order"
    ]

    in_app = auth_client.get(f"/simulate/v3/call-executions/{voice_call.id}/")
    assert in_app.status_code == status.HTTP_200_OK
    assert data == in_app.json()


@pytest.mark.django_db
def test_chat_call_shared_link_resolves_chat_transcript(
    api_client,
    auth_client,
    chat_call,
):
    response = _share_call(auth_client, chat_call)
    assert response.status_code == status.HTTP_201_CREATED
    token = response.json()["result"]["token"]

    resolved = api_client.get(f"/tracer/shared/{token}/")
    assert resolved.status_code == status.HTTP_200_OK
    data = resolved.json()["data"]
    assert data["id"] == str(chat_call.id)
    assert data["simulation_call_type"] == "text"
    assert data["outcome"] == "failed"
    assert data["recordings"] == {}
    assert len(data["transcript"]) == 1
    assert data["transcript"][0]["messages"] == ["Where is my refund?"]

    in_app = auth_client.get(f"/simulate/v3/call-executions/{chat_call.id}/")
    assert data == in_app.json()


@pytest.mark.django_db
def test_restricted_call_shared_link_enforces_acl(
    api_client,
    auth_client,
    organization,
    voice_call,
):
    response = _share_call(
        auth_client,
        voice_call,
        access_type="restricted",
        emails=["call-viewer@example.com"],
    )
    assert response.status_code == status.HTTP_201_CREATED
    token = response.json()["result"]["token"]

    anonymous = api_client.get(f"/tracer/shared/{token}/")
    assert anonymous.status_code == status.HTTP_401_UNAUTHORIZED

    outsider = User.objects.create_user(
        email="call-outsider@example.com",
        password="testpassword123",
        name="Not On The List",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    api_client.force_authenticate(user=outsider)
    forbidden = api_client.get(f"/tracer/shared/{token}/")
    assert forbidden.status_code == status.HTTP_403_FORBIDDEN

    creator = auth_client.get(f"/tracer/shared/{token}/")
    assert creator.status_code == status.HTTP_200_OK
    assert creator.json()["data"]["id"] == str(voice_call.id)

    viewer = User.objects.create_user(
        email="call-viewer@example.com",
        password="testpassword123",
        name="On The List",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    api_client.force_authenticate(user=viewer)
    allowed = api_client.get(f"/tracer/shared/{token}/")
    assert allowed.status_code == status.HTTP_200_OK
    assert allowed.json()["data"]["id"] == str(voice_call.id)


def _other_org_owner(email):
    """An owner of another organization with active memberships, so their own
    keys authenticate there."""
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    organization = Organization.objects.create(
        name=f"Key Owner Org {uuid.uuid4().hex[:8]}"
    )
    owner = User.objects.create_user(
        email=email,
        password="testpassword123",
        name="Other Org Owner",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=owner,
        organization=organization,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    owner_workspace = Workspace.no_workspace_objects.create(
        name=f"Key Owner Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=owner,
        workspace=owner_workspace,
        defaults={
            "role": "Workspace Owner",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    return owner, owner_workspace


def _org_key(user, workspace, kind):
    from accounts.models import OrgApiKey

    return OrgApiKey.no_workspace_objects.create(
        name=kind,
        organization=workspace.organization,
        workspace=workspace,
        type=kind,
        user=user,
    )


def _resolve_with_key(client, key, path):
    return client.get(
        path, HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key
    )


@pytest.mark.django_db
@pytest.mark.parametrize("access_type", ["public", "restricted"])
def test_mcp_key_of_another_organization_cannot_resolve_a_shared_call(
    api_client, auth_client, chat_call, access_type
):
    from conftest import WorkspaceAwareAPIClient

    email = f"key-owner-{uuid.uuid4().hex[:8]}@example.com"
    response = _share_call(
        auth_client,
        chat_call,
        access_type=access_type,
        emails=[email] if access_type == "restricted" else None,
    )
    assert response.status_code == status.HTTP_201_CREATED
    path = f"/tracer/shared/{response.json()['result']['token']}/"
    owner, owner_workspace = _other_org_owner(email)

    # The same person's ordinary key still resolves it: the refusal is the MCP key's own.
    ordinary = _resolve_with_key(
        api_client, _org_key(owner, owner_workspace, "user"), path
    )
    assert ordinary.status_code == status.HTTP_200_OK, ordinary.content
    assert len(ordinary.json()["data"]["transcript"]) == 1

    refused = _resolve_with_key(
        api_client, _org_key(owner, owner_workspace, "mcp"), path
    )
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert "this shared resource" in refused.content.decode()
    assert "Where is my refund?" not in refused.content.decode()

    # A browser session of the other organization is unchanged.
    session = WorkspaceAwareAPIClient()
    session.force_authenticate(user=owner)
    session.set_workspace(owner_workspace)
    try:
        viewed = session.get(path)
    finally:
        session.stop_workspace_injection()
    assert viewed.status_code == status.HTTP_200_OK, viewed.content
    assert len(viewed.json()["data"]["transcript"]) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("access_type", ["public", "restricted"])
def test_mcp_key_of_the_link_organization_still_resolves_it(
    api_client, auth_client, user, workspace, chat_call, access_type
):
    # A restricted link admits its creator, whose key this is.
    response = _share_call(auth_client, chat_call, access_type=access_type)
    assert response.status_code == status.HTTP_201_CREATED
    resolved = _resolve_with_key(
        api_client,
        _org_key(user, workspace, "mcp"),
        f"/tracer/shared/{response.json()['result']['token']}/",
    )
    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    assert resolved.json()["data"]["id"] == str(chat_call.id)


@pytest.mark.django_db
def test_call_shared_link_create_rejects_out_of_scope_calls(
    auth_client,
    organization,
    user,
    voice_call,
):
    from accounts.models.organization import Organization
    from simulate.models.run_test import RunTest
    from simulate.models.test_execution import CallExecution, TestExecution

    def _call_in(run_org, run_workspace):
        run = RunTest.no_workspace_objects.create(
            name=f"Out of scope run {uuid.uuid4().hex[:8]}",
            agent_definition=voice_call.test_execution.agent_definition,
            organization=run_org,
            workspace=run_workspace,
        )
        execution = TestExecution.no_workspace_objects.create(
            run_test=run,
            status=TestExecution.ExecutionStatus.COMPLETED,
        )
        return CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=voice_call.scenario,
            status="completed",
        )

    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Other Call Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        created_by=user,
    )
    other_org = Organization.objects.create(name="Other Call Org")
    other_org_workspace = Workspace.no_workspace_objects.create(
        name=f"Other Org Workspace {uuid.uuid4().hex[:8]}",
        organization=other_org,
        is_default=True,
        created_by=user,
    )

    cross_workspace_call = _call_in(organization, other_workspace)
    cross_org_call = _call_in(other_org, other_org_workspace)
    for call in (cross_workspace_call, cross_org_call):
        response = _share_call(auth_client, call)
        assert response.status_code == status.HTTP_404_NOT_FOUND

    bad_id = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "call_execution",
            "resource_id": "not-a-uuid",
            "access_type": "public",
        },
        format="json",
    )
    assert bad_id.status_code == status.HTTP_404_NOT_FOUND

    run_test = voice_call.test_execution.run_test
    run_test.deleted = True
    run_test.save(update_fields=["deleted"])
    deleted_run = _share_call(auth_client, voice_call)
    assert deleted_run.status_code == status.HTTP_404_NOT_FOUND

    assert not SharedLink.no_workspace_objects.filter(
        resource_type="call_execution"
    ).exists()


@pytest.mark.django_db
def test_call_shared_link_resolves_404_after_call_is_deleted(
    api_client,
    auth_client,
    voice_call,
):
    response = _share_call(auth_client, voice_call)
    assert response.status_code == status.HTTP_201_CREATED
    token = response.json()["result"]["token"]

    voice_call.delete()

    resolved = api_client.get(f"/tracer/shared/{token}/")
    assert resolved.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_call_shared_link_resolves_full_payload_for_viewer_in_other_workspace(
    auth_client,
    user,
    chat_call,
):
    from accounts.models.organization import Organization
    from conftest import WorkspaceAwareAPIClient

    response = _share_call(
        auth_client,
        chat_call,
        access_type="restricted",
        emails=["other-org-viewer@example.com"],
    )
    assert response.status_code == status.HTTP_201_CREATED
    token = response.json()["result"]["token"]
    expected = auth_client.get(f"/simulate/v3/call-executions/{chat_call.id}/")
    assert len(expected.json()["transcript"]) == 1

    other_org = Organization.objects.create(name="Viewer Org")
    viewer = User.objects.create_user(
        email="other-org-viewer@example.com",
        password="testpassword123",
        name="Other Org Viewer",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    viewer_workspace = Workspace.no_workspace_objects.create(
        name=f"Viewer Workspace {uuid.uuid4().hex[:8]}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=viewer,
    )
    viewer_client = WorkspaceAwareAPIClient()
    viewer_client.force_authenticate(user=viewer)
    viewer_client.set_workspace(viewer_workspace)
    try:
        resolved = viewer_client.get(f"/tracer/shared/{token}/")
    finally:
        viewer_client.stop_workspace_injection()

    assert resolved.status_code == status.HTTP_200_OK, resolved.json()
    assert resolved.json()["data"] == expected.json()


@pytest.mark.django_db
def test_call_shared_link_builds_the_payload_in_the_link_workspace(
    api_client,
    auth_client,
    workspace,
    voice_call,
):
    from unittest.mock import patch

    response = _share_call(auth_client, voice_call)
    assert response.status_code == status.HTTP_201_CREATED
    token = response.json()["result"]["token"]

    with patch(
        "simulate.views.run_results_v3.build_call_execution_detail",
        return_value={"id": str(voice_call.id)},
    ) as build:
        resolved = api_client.get(f"/tracer/shared/{token}/")

    assert resolved.status_code == status.HTTP_200_OK
    assert build.call_args.kwargs["workspace"] == workspace


@pytest.mark.django_db
def test_call_detail_error_localizer_state_uses_the_given_workspace(
    workspace,
    voice_call,
):
    from unittest.mock import patch

    from simulate.serializers.test_execution import CallExecutionDetailSerializer

    voice_call.eval_outputs = {"cfg-1": {"status": "completed", "output": True}}
    serializer = CallExecutionDetailSerializer(
        voice_call, context={"workspace": workspace, "detail_mode": True}
    )
    with (
        patch(
            "simulate.serializers.test_execution.error_localizer_enabled",
            return_value=True,
        ),
        patch(
            "model_hub.selectors.error_localizer."
            "get_error_localizer_state_by_eval_config",
            return_value={},
        ) as get_state,
    ):
        serializer.get_eval_metrics(voice_call)

    get_state.assert_called_once_with(voice_call.id, ["cfg-1"], workspace)


@pytest.mark.django_db
def test_call_shared_link_without_a_workspace_still_resolves(
    api_client,
    auth_client,
    chat_call,
):
    response = _share_call(auth_client, chat_call)
    assert response.status_code == status.HTTP_201_CREATED
    link = response.json()["result"]
    SharedLink.no_workspace_objects.filter(id=link["id"]).update(workspace=None)

    resolved = api_client.get(f"/tracer/shared/{link['token']}/")

    assert resolved.status_code == status.HTTP_200_OK
    assert resolved.json()["data"]["id"] == str(chat_call.id)
    assert len(resolved.json()["data"]["transcript"]) == 1


# A run that ended as a whole keeps its sentence on the calls it cut off, with no
# source: the call's end reason and its outcome both say it, signed in.
@pytest.mark.django_db
@pytest.mark.parametrize("recordings_kept", [True, False])
@pytest.mark.parametrize(
    ("reason", "shown"),
    [
        (
            "The environment blocked the request to crm.acme.example. "
            "Only approved websites are allowed.",
            "The call ended.",
        ),
        (
            "Your agent's repository https://git.acme.example/bot at crm.acme.example "
            "could not be read.",
            "The call ended.",
        ),
        (
            "The call stopped because of an error. Re-run it.",
            "The call stopped because of an error. Re-run it.",
        ),
    ],
)
def test_call_shared_link_hides_the_reason_of_the_run_that_cut_the_call_off(
    api_client,
    auth_client,
    shared_test_execution,
    shared_scenario,
    monkeypatch,
    recordings_kept,
    reason,
    shown,
):
    from simulate.models.test_execution import CallExecution, TestExecution

    monkeypatch.setattr(
        "simulate.views.run_results_v3.call_recordings_kept",
        lambda *_args: recordings_kept,
    )
    shared_test_execution.status = TestExecution.ExecutionStatus.FAILED
    shared_test_execution.error_reason = reason
    shared_test_execution.save()
    call = CallExecution.objects.create(
        test_execution=shared_test_execution,
        scenario=shared_scenario,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        status=CallExecution.CallStatus.FAILED,
        ended_reason=reason,
    )
    in_app = auth_client.get(f"/simulate/v3/call-executions/{call.id}/").json()
    assert ("acme.example" in in_app["outcome_reason"]) == ("acme.example" in reason)

    token = _share_call(auth_client, call).json()["result"]["token"]
    data = api_client.get(f"/tracer/shared/{token}/").json()["data"]

    assert data["ended_reason"] == shown
    assert data["outcome_reason"] == shown
    assert "acme.example" not in json.dumps(data)


@pytest.mark.django_db
def test_removed_invite_can_be_invited_again(
    api_client,
    auth_client,
    organization,
    voice_call,
):
    email = "re-invited@example.com"
    viewer = User.objects.create_user(
        email=email,
        password="testpassword123",
        name="Invited Twice",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    link = _share_call(auth_client, voice_call, access_type="restricted").json()[
        "result"
    ]
    api_client.force_authenticate(user=viewer)

    added = auth_client.post(
        f"/tracer/shared-links/{link['id']}/access/", {"emails": [email]}, format="json"
    )
    assert added.status_code == status.HTTP_201_CREATED
    access_id = added.json()["result"][0]["id"]
    removed = auth_client.delete(
        f"/tracer/shared-links/{link['id']}/access/{access_id}/"
    )
    assert removed.status_code == status.HTTP_200_OK
    blocked = api_client.get(f"/tracer/shared/{link['token']}/")
    assert blocked.status_code == status.HTTP_403_FORBIDDEN

    again = auth_client.post(
        f"/tracer/shared-links/{link['id']}/access/", {"emails": [email]}, format="json"
    )

    assert again.status_code == status.HTTP_201_CREATED
    assert [row["email"] for row in again.json()["result"]] == [email]
    allowed = api_client.get(f"/tracer/shared/{link['token']}/")
    assert allowed.status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_restricted_trace_link_matches_the_viewer_email_case_insensitively(
    api_client,
    auth_client,
    organization,
    trace,
    observation_span,
):
    response = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "trace",
            "resource_id": str(trace.id),
            "access_type": "restricted",
            "emails": ["viewer@example.com"],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED
    link = response.json()["result"]

    viewer = User.objects.create_user(
        email="Viewer@example.com",
        password="testpassword123",
        name="Mixed Case Viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    api_client.force_authenticate(user=viewer)
    resolved = api_client.get(f"/tracer/shared/{link['token']}/")

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    assert resolved.json()["data"]["trace"]["id"] == str(trace.id)

    # Inviting the same address in another case keeps the one row.
    again = auth_client.post(
        f"/tracer/shared-links/{link['id']}/access/",
        {"emails": ["VIEWER@example.com"]},
        format="json",
    )
    assert again.status_code == status.HTTP_201_CREATED
    detail = auth_client.get(f"/tracer/shared-links/{link['id']}/")
    assert [row["email"] for row in detail.json()["result"]["access_list"]] == [
        "viewer@example.com"
    ]


def _seed_collector_span(project, trace_id, *, root_id=None, observation_type="agent"):
    """A root span that only ClickHouse holds, as the collector writes it."""
    from types import SimpleNamespace

    from tracer.tests._ch_seed import seed_ch_span

    root_id = root_id or f"span_{uuid.uuid4().hex[:16]}"
    started = timezone.now() - timedelta(seconds=5)
    seed_ch_span(
        SimpleNamespace(
            id=root_id,
            trace_id=trace_id,
            project_id=project.id,
            project=project,
            parent_span_id=None,
            name="collector root",
            observation_type=observation_type,
            status="OK",
            start_time=started,
            end_time=timezone.now(),
            latency_ms=5000,
            input={"prompt": "Hello"},
            output={"response": "World"},
            metadata={"source": "collector"},
            tags=["collector"],
            created_at=started,
            updated_at=started,
        )
    )
    return root_id


def _share_trace(client, trace_id):
    return client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "trace",
            "resource_id": trace_id,
            "access_type": "public",
        },
        format="json",
    )


@pytest.mark.django_db
def test_historical_span_events_in_trace_detail_and_shared_link(
    api_client, auth_client, project, trace
):
    from tracer.tests._ch_seed import _get_ch_client

    event = {
        "name": "read",
        "attributes": {"fi.skill.files_read.path": "private.md", "cached": False},
    }
    # Insert the historical event as stored, without the current write sanitizer.
    row = {
        "project_id": str(project.id),
        "trace_id": str(trace.id),
        "id": f"span_{uuid.uuid4().hex[:16]}",
        "observation_type": "tool",
        "name": "skill.load",
        "start_time": timezone.now(),
        "span_events": json.dumps([event]),
    }
    client = _get_ch_client()
    try:
        client.insert("spans", [list(row.values())], column_names=list(row))
    finally:
        client.close()

    detail = auth_client.get(f"/tracer/trace/{trace.id}/")
    assert detail.status_code == status.HTTP_200_OK, detail.content
    link = _share_trace(auth_client, str(trace.id))
    assert link.status_code == status.HTTP_201_CREATED, link.content
    shared = api_client.get(f"/tracer/shared/{link.json()['result']['token']}/")
    assert shared.status_code == status.HTTP_200_OK, shared.content
    expected = [{"name": "read", "attributes": {"cached": False}}]
    for payload in (detail.json()["result"], shared.json()["data"]):
        span = payload["observation_spans"][0]["observation_span"]
        assert span["id"] == row["id"]
        assert span["span_events"] == expected


@pytest.mark.django_db
def test_collector_trace_shares_from_clickhouse_without_a_postgres_row(
    api_client,
    auth_client,
    project,
):
    from tracer.models.trace import Trace

    trace_id = str(uuid.uuid4())
    root_id = _seed_collector_span(project, trace_id)
    assert not Trace.no_workspace_objects.filter(id=trace_id).exists()

    response = _share_trace(auth_client, trace_id)
    assert response.status_code == status.HTTP_201_CREATED, response.content

    resolved = api_client.get(f"/tracer/shared/{response.json()['result']['token']}/")

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    data = resolved.json()["data"]
    assert data["trace"]["id"] == trace_id
    assert data["trace"]["project_id"] == str(project.id)
    assert data["trace"]["name"] == "collector root"
    assert data["summary"]["total_spans"] == 1
    assert data["summary"]["total_duration_ms"] == 5000
    assert "total_tokens" in data["summary"]
    assert "total_cost" in data["summary"]
    assert data["observation_spans"][0]["observation_span"]["id"] == root_id


def _seed_trace_with_llm_child(
    project: Project,
    trace_id: str,
    span_attributes: dict | None = None,
    self_parent: bool = False,
) -> None:
    """A root span and an LLM child carrying latency, tokens and cost.

    With ``self_parent`` the LLM span is its own parent (a parent-link loop).
    """
    from types import SimpleNamespace

    from tracer.tests._ch_seed import seed_ch_spans

    root_id = f"span_{uuid.uuid4().hex[:16]}"
    llm_id = f"span_{uuid.uuid4().hex[:16]}"
    started = timezone.now() - timedelta(seconds=5)
    common = {
        "trace_id": trace_id,
        "project_id": project.id,
        "project": project,
        "status": "OK",
        "start_time": started,
        "end_time": started + timedelta(seconds=2),
        "created_at": started,
        "updated_at": started,
    }
    seed_ch_spans(
        [
            SimpleNamespace(
                id=root_id,
                parent_span_id=None,
                name="agent root",
                observation_type="agent",
                latency_ms=2000,
                **common,
            ),
            SimpleNamespace(
                id=llm_id,
                parent_span_id=llm_id if self_parent else root_id,
                name="llm call",
                observation_type="llm",
                latency_ms=1500,
                prompt_tokens=100,
                completion_tokens=50,
                total_tokens=150,
                cost=0.0025,
                span_attributes=span_attributes or {},
                **common,
            ),
        ]
    )


def _detail_and_shared_summaries(
    api_client, auth_client, trace_id: str
) -> tuple[dict, dict]:
    detail = auth_client.get(f"/tracer/trace/{trace_id}/")
    assert detail.status_code == status.HTTP_200_OK, detail.content
    link = _share_trace(auth_client, trace_id)
    assert link.status_code == status.HTTP_201_CREATED, link.content
    shared = api_client.get(f"/tracer/shared/{link.json()['result']['token']}/")
    assert shared.status_code == status.HTTP_200_OK, shared.content
    return detail.json()["result"]["summary"], shared.json()["data"]["summary"]


@pytest.mark.django_db
def test_shared_trace_summary_totals_match_trace_detail(
    api_client, auth_client, project, trace
):
    _seed_trace_with_llm_child(project, str(trace.id))

    in_app, shared = _detail_and_shared_summaries(
        api_client, auth_client, str(trace.id)
    )

    assert shared["total_spans"] == 2
    assert shared["total_duration_ms"] == 2000
    assert shared["total_tokens"] == 150
    assert shared["total_cost"] == pytest.approx(0.0025)
    for key in ("total_duration_ms", "total_tokens", "total_cost"):
        assert shared[key] == in_app[key], key


@pytest.mark.django_db
def test_shared_trace_summary_unknown_cost_is_null_as_in_trace_detail(
    api_client, auth_client, project, trace
):
    _seed_trace_with_llm_child(
        project, str(trace.id), span_attributes={"fi.cost.kind": "unknown"}
    )

    in_app, shared = _detail_and_shared_summaries(
        api_client, auth_client, str(trace.id)
    )

    assert shared["total_cost"] is None
    assert in_app["total_cost"] is None
    assert shared["total_tokens"] == in_app["total_tokens"] == 150


@pytest.mark.django_db
def test_shared_trace_summary_counts_a_parent_link_loop_as_trace_detail_does(
    api_client, auth_client, project, trace
):
    _seed_trace_with_llm_child(project, str(trace.id), self_parent=True)

    in_app, shared = _detail_and_shared_summaries(
        api_client, auth_client, str(trace.id)
    )

    assert shared["total_spans"] == 2
    assert shared["total_tokens"] == 150
    assert shared["total_cost"] == pytest.approx(0.0025)
    for key in ("total_duration_ms", "total_tokens", "total_cost"):
        assert shared[key] == in_app[key], key


@pytest.mark.django_db
def test_collector_trace_in_another_workspace_cannot_be_shared(
    auth_client,
    organization,
    user,
):
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Other Collector Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        created_by=user,
    )
    other_project = Project.no_workspace_objects.create(
        name=f"Other Collector Project {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    trace_id = str(uuid.uuid4())
    _seed_collector_span(other_project, trace_id)

    response = _share_trace(auth_client, trace_id)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert not SharedLink.no_workspace_objects.filter(
        resource_type="trace", resource_id=trace_id
    ).exists()

    unknown = _share_trace(auth_client, str(uuid.uuid4()))
    assert unknown.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_shared_collector_trace_is_gone_not_broken_while_clickhouse_is_down(
    api_client,
    auth_client,
    project,
):
    from unittest.mock import patch

    trace_id = str(uuid.uuid4())
    _seed_collector_span(project, trace_id)
    link = _share_trace(auth_client, trace_id).json()["result"]

    with patch(
        "tracer.services.clickhouse.v2.query_service."
        "V2AnalyticsQueryService.execute_ch_query",
        side_effect=ConnectionError("clickhouse unavailable"),
    ):
        resolved = api_client.get(f"/tracer/shared/{link['token']}/")

    assert resolved.status_code == status.HTTP_404_NOT_FOUND
    assert "no longer exists" in resolved.json()["detail"]
    assert SharedLink.objects.filter(id=link["id"]).exists()
    recovered = api_client.get(f"/tracer/shared/{link['token']}/")
    assert recovered.status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_shared_trace_read_is_bounded_and_says_what_it_leaves_out(
    api_client, auth_client, project, monkeypatch
):
    """An anonymous open is one statement with a server time limit and a row
    limit. A trace past the row limit opens with its first spans and says so;
    one past the time limit is refused with its own status, never as a trace
    that no longer exists."""
    from clickhouse_driver.errors import ErrorCodes, ServerException

    from tracer.services.clickhouse import application_read_policy
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        TRACE_DETAIL_DEADLINE_MS,
    )
    from tracer.views import shared_link

    trace_id = str(uuid.uuid4())
    for _ in range(3):
        _seed_collector_span(project, trace_id)
    link = _share_trace(auth_client, trace_id).json()["result"]
    path = f"/tracer/shared/{link['token']}/"
    read = CHSpanReader.list_by_trace
    sent = []

    def recorded(self, *args, **kwargs):
        settings = application_read_policy.application_read_settings()
        sent.append((kwargs["limit"], settings["max_execution_time"]))
        return read(self, *args, **kwargs)

    monkeypatch.setattr(CHSpanReader, "list_by_trace", recorded)
    monkeypatch.setattr(shared_link, "SHARED_TRACE_MAX_SPANS", 3)
    resolved = api_client.get(path)
    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    whole = resolved.json()["data"]
    assert whole["summary"]["total_spans"] == 3
    assert "spans_truncated" not in whole
    ((limit, max_execution_time),) = sent
    assert limit == 4
    assert 0 < max_execution_time <= TRACE_DETAIL_DEADLINE_MS / 1000

    monkeypatch.setattr(shared_link, "SHARED_TRACE_MAX_SPANS", 2)
    resolved = api_client.get(path)
    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    first = resolved.json()["data"]
    assert first["spans_truncated"] is True
    assert first["summary"]["total_spans"] == 2

    def ids(data):
        return [entry["observation_span"]["id"] for entry in data["observation_spans"]]

    assert ids(first) == ids(whole)[:2]

    def stopped(self, *args, **kwargs):
        raise ServerException("too slow", ErrorCodes.TIMEOUT_EXCEEDED)

    monkeypatch.setattr(CHSpanReader, "list_by_trace", stopped)
    resolved = api_client.get(path)
    assert resolved.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert resolved.json()["code"] == "service_unavailable"


@pytest.mark.django_db
def test_shared_trace_bound_counts_spans_and_not_their_stored_copies(
    api_client, auth_client, project, monkeypatch
):
    """A span stored under two sort keys is two rows of its trace. The second
    row neither counts toward the bound nor hides that the trace is over it."""
    from tracer.views import shared_link

    trace_id = str(uuid.uuid4())
    twice = _seed_collector_span(project, trace_id)
    _seed_collector_span(project, trace_id, root_id=twice, observation_type="llm")
    for _ in range(2):
        _seed_collector_span(project, trace_id)
    link = _share_trace(auth_client, trace_id).json()["result"]
    path = f"/tracer/shared/{link['token']}/"

    monkeypatch.setattr(shared_link, "SHARED_TRACE_MAX_SPANS", 3)
    resolved = api_client.get(path)
    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    assert resolved.json()["data"]["summary"]["total_spans"] == 3
    assert "spans_truncated" not in resolved.json()["data"]

    monkeypatch.setattr(shared_link, "SHARED_TRACE_MAX_SPANS", 2)
    resolved = api_client.get(path)
    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    assert resolved.json()["data"]["summary"]["total_spans"] == 2
    assert resolved.json()["data"]["spans_truncated"] is True


@pytest.mark.django_db
def test_trace_link_shared_before_its_token_was_hashed_still_resolves(
    api_client,
    auth_client,
    user,
    trace,
    observation_span,
):
    """A trace link shared before this release kept its token as issued; the
    0155 migration replaced it with its SHA-256 digest. The token the link was
    shared with still opens it."""
    raw = generate_share_token()
    # The row the backfill leaves: the digest it writes, and no token.
    link = SharedLink.no_workspace_objects.create(
        resource_type="trace",
        resource_id=str(trace.id),
        access_type="public",
        created_by=user,
        organization=trace.project.organization,
        workspace=trace.project.workspace,
        token=None,
        token_hash=hashlib.sha256(raw.encode()).hexdigest(),
    )
    stored = SharedLink.no_workspace_objects.get(pk=link.pk)
    assert stored.token is None
    assert stored.token_hash == hashlib.sha256(raw.encode()).hexdigest()

    resolved = api_client.get(f"/tracer/shared/{raw}/")

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    payload = resolved.json()
    assert payload["resource_type"] == "trace"
    assert payload["resource_id"] == str(trace.id)
    assert payload["data"]["trace"]["id"] == str(trace.id)
    assert payload["data"]["summary"]["total_spans"] == 1

    # The stored digest is not itself a token for the link.
    by_digest = api_client.get(f"/tracer/shared/{stored.token_hash}/")
    assert by_digest.status_code == status.HTTP_404_NOT_FOUND

    # Listed, the link shows no token and no URL.
    listed = auth_client.get(
        "/tracer/shared-links/",
        data={"resource_type": "trace", "resource_id": str(trace.id)},
    )
    assert listed.status_code == status.HTTP_200_OK
    rows = {row["id"]: row for row in listed.json()["result"]}
    assert rows[str(link.id)]["token"] is None
    assert rows[str(link.id)]["share_url"] is None


@pytest.fixture
def error_feed_licensed():
    from unittest.mock import patch

    with patch("tfc.ee_gating.check_ee_feature", return_value=None) as gate:
        yield gate


@pytest.fixture
def error_issue_project(db, organization, workspace):
    return Project.objects.create(
        name=f"Error Feed Share Project {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _make_error_issue(project, cluster_id="E-SHARE01", **extra):
    from tracer.models.trace_error_analysis import (
        ErrorClusterTraces,
        TraceErrorGroup,
    )

    now = timezone.now()
    group = TraceErrorGroup.objects.create(
        project=project,
        cluster_id=cluster_id,
        target_type="error_feed",
        source="eval",
        error_type="Refund Policy Check",
        issue_group="Refund Policy Check",
        title="Agent promises refunds outside the policy window",
        first_seen=now - timedelta(days=2),
        last_seen=now,
        total_events=2,
        unique_traces=2,
        **extra,
    )
    for _ in range(2):
        ErrorClusterTraces.objects.create(cluster=group, trace_id=str(uuid.uuid4()))
    return group


def _seed_member_roots(group):
    """A ClickHouse root span per member trace, so each gets a Traces tab row."""
    from tracer.models.trace_error_analysis import ErrorClusterTraces

    for trace_id in ErrorClusterTraces.objects.filter(cluster=group).values_list(
        "trace_id", flat=True
    ):
        _seed_collector_span(group.project, str(trace_id))


@pytest.fixture
def error_issue(error_issue_project):
    return _make_error_issue(error_issue_project)


def _share_error_issue(client, cluster_id, access_type="public", emails=None):
    data = {
        "resource_type": "error_feed_issue",
        "resource_id": cluster_id,
        "access_type": access_type,
    }
    if emails is not None:
        data["emails"] = emails
    return client.post("/tracer/shared-links/", data=data, format="json")


@pytest.mark.django_db
def test_error_issue_shared_link_resolves_issue_payload(
    api_client, auth_client, error_issue, error_feed_licensed
):
    _seed_member_roots(error_issue)
    response = _share_error_issue(auth_client, error_issue.cluster_id)
    assert response.status_code == status.HTTP_201_CREATED, response.json()
    link = response.json()["result"]
    assert link["resource_type"] == "error_feed_issue"
    assert link["resource_id"] == "E-SHARE01"

    resolved = api_client.get(f"/tracer/shared/{link['token']}/")
    assert resolved.status_code == status.HTTP_200_OK, resolved.json()
    payload = resolved.json()
    assert payload["resource_type"] == "error_feed_issue"
    data = payload["data"]
    assert data["issue"]["row"]["cluster_id"] == "E-SHARE01"
    assert (
        data["issue"]["row"]["error"]["name"]
        == "Agent promises refunds outside the policy window"
    )
    for key in ("overview", "traces", "trends", "sidebar"):
        assert key in data, key
    assert data["traces"]["total"] == 2


@pytest.mark.django_db
def test_error_issue_shared_payload_keeps_assignees_and_linear(
    api_client, auth_client, user, error_issue_project, error_feed_licensed
):
    _make_error_issue(
        error_issue_project,
        assignee=user,
        external_issue_url="https://linear.app/acme/issue/TH-1",
        external_issue_id="TH-1",
    )
    token = _share_error_issue(auth_client, "E-SHARE01").json()["result"]["token"]

    row = api_client.get(f"/tracer/shared/{token}/").json()["data"]["issue"]["row"]
    assert row["assignees"] == [user.email]
    assert row["external_issue_url"] == "https://linear.app/acme/issue/TH-1"


@pytest.mark.django_db
def test_restricted_error_issue_link_enforces_acl(
    api_client, auth_client, organization, error_issue, error_feed_licensed
):
    response = _share_error_issue(
        auth_client,
        error_issue.cluster_id,
        access_type="restricted",
        emails=["issue-viewer@example.com"],
    )
    token = response.json()["result"]["token"]

    assert api_client.get(f"/tracer/shared/{token}/").status_code == 401

    outsider = User.objects.create_user(
        email="issue-outsider@example.com",
        password="testpassword123",
        name="Not On The List",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    api_client.force_authenticate(user=outsider)
    assert api_client.get(f"/tracer/shared/{token}/").status_code == 403

    viewer = User.objects.create_user(
        email="issue-viewer@example.com",
        password="testpassword123",
        name="On The List",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    api_client.force_authenticate(user=viewer)
    allowed = api_client.get(f"/tracer/shared/{token}/")
    assert allowed.status_code == status.HTTP_200_OK
    assert allowed.json()["data"]["issue"]["row"]["cluster_id"] == "E-SHARE01"


@pytest.mark.django_db
def test_error_issue_share_rejects_out_of_scope_cluster(
    auth_client, user, organization, error_feed_licensed
):
    from accounts.models.organization import Organization

    other_org = Organization.objects.create(name="Other Feed Org")
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Other Feed Workspace {uuid.uuid4().hex[:8]}",
        organization=other_org,
        is_default=True,
        created_by=user,
    )
    other_project = Project.no_workspace_objects.create(
        name="Other Feed Project",
        organization=other_org,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    _make_error_issue(other_project, cluster_id="E-FOREIGN")

    response = _share_error_issue(auth_client, "E-FOREIGN")
    assert response.status_code == status.HTTP_404_NOT_FOUND
    missing = _share_error_issue(auth_client, "E-NOPE")
    assert missing.status_code == status.HTTP_404_NOT_FOUND
    assert not SharedLink.no_workspace_objects.filter(
        resource_type="error_feed_issue"
    ).exists()


@pytest.mark.django_db
def test_error_issue_link_follows_merge_redirect(
    api_client, auth_client, error_issue_project, error_issue, error_feed_licensed
):
    token = _share_error_issue(auth_client, "E-SHARE01").json()["result"]["token"]
    survivor = _make_error_issue(error_issue_project, cluster_id="E-SHARE02")
    error_issue.deleted = True
    error_issue.redirect_to = survivor
    error_issue.save(update_fields=["deleted", "redirect_to"])

    resolved = api_client.get(f"/tracer/shared/{token}/")
    assert resolved.status_code == status.HTTP_200_OK, resolved.json()
    assert resolved.json()["data"]["issue"]["row"]["cluster_id"] == "E-SHARE02"


@pytest.mark.django_db
def test_error_issue_link_resolves_for_viewer_in_other_workspace(
    auth_client, user, error_issue, error_feed_licensed
):
    from accounts.models.organization import Organization
    from conftest import WorkspaceAwareAPIClient

    token = _share_error_issue(
        auth_client,
        error_issue.cluster_id,
        access_type="restricted",
        emails=["feed-other-org@example.com"],
    ).json()["result"]["token"]

    other_org = Organization.objects.create(name="Feed Viewer Org")
    viewer = User.objects.create_user(
        email="feed-other-org@example.com",
        password="testpassword123",
        name="Other Org Viewer",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    viewer_workspace = Workspace.no_workspace_objects.create(
        name=f"Feed Viewer Workspace {uuid.uuid4().hex[:8]}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=viewer,
    )
    viewer_client = WorkspaceAwareAPIClient()
    viewer_client.force_authenticate(user=viewer)
    viewer_client.set_workspace(viewer_workspace)
    try:
        resolved = viewer_client.get(f"/tracer/shared/{token}/")
    finally:
        viewer_client.stop_workspace_injection()

    assert resolved.status_code == status.HTTP_200_OK, resolved.json()
    assert resolved.json()["data"]["issue"]["row"]["cluster_id"] == "E-SHARE01"


@pytest.mark.django_db
def test_error_issue_link_404_when_sharer_unlicensed(
    api_client, auth_client, error_issue, error_feed_licensed
):
    from tfc.ee_gating import FeatureUnavailable

    token = _share_error_issue(auth_client, "E-SHARE01").json()["result"]["token"]
    error_feed_licensed.side_effect = FeatureUnavailable("error_feed")

    resolved = api_client.get(f"/tracer/shared/{token}/")
    assert resolved.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_error_issue_link_404_after_cluster_deleted(
    api_client, auth_client, error_issue, error_feed_licensed
):
    token = _share_error_issue(auth_client, "E-SHARE01").json()["result"]["token"]
    error_issue.deleted = True
    error_issue.save(update_fields=["deleted"])

    resolved = api_client.get(f"/tracer/shared/{token}/")
    assert resolved.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_error_issue_link_still_resolves_when_a_tab_fails(
    api_client, auth_client, error_issue, error_feed_licensed
):
    from unittest.mock import patch

    _seed_member_roots(error_issue)
    token = _share_error_issue(auth_client, "E-SHARE01").json()["result"]["token"]
    with patch(
        "tracer.utils.feed.get_overview_tab", side_effect=RuntimeError("ch down")
    ):
        resolved = api_client.get(f"/tracer/shared/{token}/")

    assert resolved.status_code == status.HTTP_200_OK, resolved.json()
    data = resolved.json()["data"]
    assert data["issue"]["row"]["cluster_id"] == "E-SHARE01"
    assert data["overview"] is None
    assert data["traces"]["total"] == 2


def _member_trace_id(group):
    from tracer.models.trace_error_analysis import ErrorClusterTraces

    return str(
        ErrorClusterTraces.objects.filter(cluster=group)
        .order_by("created_at")
        .first()
        .trace_id
    )


@pytest.fixture
def fake_trace_detail():
    from unittest.mock import patch

    def _detail(view, request, trace_id, analytics, *, project_id=None, **_):
        return {"trace": {"id": str(trace_id), "project_id": project_id}}

    with patch(
        "tracer.services.clickhouse.v2.query_builders.trace_detail."
        "retrieve_trace_detail_ch",
        side_effect=_detail,
    ) as fake:
        yield fake


@pytest.mark.django_db
def test_shared_issue_trace_returns_trace_detail_for_member_trace(
    api_client, auth_client, error_issue, error_feed_licensed, fake_trace_detail
):
    token = _share_error_issue(auth_client, "E-SHARE01").json()["result"]["token"]
    trace_id = _member_trace_id(error_issue)

    response = api_client.get(f"/tracer/shared/{token}/traces/{trace_id}/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    result = response.json()["result"]
    assert result["trace"]["id"] == trace_id
    assert result["trace"]["project_id"] == str(error_issue.project_id)
    scoped_request = fake_trace_detail.call_args.args[1]
    assert scoped_request.organization == error_issue.project.organization
    assert fake_trace_detail.call_args.kwargs["cluster_id"] == "E-SHARE01"
    assert fake_trace_detail.call_args.kwargs["restrict_to_cluster"] is True


@pytest.mark.django_db
def test_shared_issue_trace_filters_unrelated_issues_from_response(
    api_client, auth_client, error_issue, error_feed_licensed
):
    from unittest.mock import patch

    token = _share_error_issue(auth_client, "E-SHARE01").json()["result"]["token"]
    trace_id = _member_trace_id(error_issue)

    def _detail_with_multiple_issues(
        view, request, tid, analytics, *, project_id=None, **_
    ):
        return {
            "trace": {"id": str(tid), "project_id": project_id},
            "issues": [
                {"cluster_id": "E-OTHER", "title": "Private issue"},
                {"cluster_id": "E-SHARE01", "title": "Shared issue"},
            ],
            "active_cluster_id": "E-OTHER",
        }

    with patch(
        "tracer.services.clickhouse.v2.query_builders.trace_detail."
        "retrieve_trace_detail_ch",
        side_effect=_detail_with_multiple_issues,
    ):
        response = api_client.get(
            f"/tracer/shared/{token}/traces/{trace_id}/",
            {"cluster_id": "E-OTHER"},
        )

    assert response.status_code == status.HTTP_200_OK, response.json()
    result = response.json()["result"]
    assert [item["cluster_id"] for item in result["issues"]] == ["E-SHARE01"]
    assert result["active_cluster_id"] == "E-SHARE01"


@pytest.mark.django_db
def test_shared_issue_trace_404_for_trace_outside_cluster(
    api_client, auth_client, error_issue, error_feed_licensed, fake_trace_detail
):
    token = _share_error_issue(auth_client, "E-SHARE01").json()["result"]["token"]

    response = api_client.get(f"/tracer/shared/{token}/traces/{uuid.uuid4()}/")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    fake_trace_detail.assert_not_called()


@pytest.mark.django_db
def test_shared_issue_trace_enforces_restricted_acl(
    api_client,
    auth_client,
    organization,
    error_issue,
    error_feed_licensed,
    fake_trace_detail,
):
    token = _share_error_issue(
        auth_client,
        "E-SHARE01",
        access_type="restricted",
        emails=["trace-viewer@example.com"],
    ).json()["result"]["token"]
    url = f"/tracer/shared/{token}/traces/{_member_trace_id(error_issue)}/"

    assert api_client.get(url).status_code == status.HTTP_401_UNAUTHORIZED
    outsider = User.objects.create_user(
        email="trace-outsider@example.com",
        password="testpassword123",
        name="Not On The List",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    api_client.force_authenticate(user=outsider)
    assert api_client.get(url).status_code == status.HTTP_403_FORBIDDEN
    fake_trace_detail.assert_not_called()


@pytest.mark.django_db
def test_shared_issue_trace_404_on_trace_link_token(
    api_client, auth_client, trace, observation_span, fake_trace_detail
):
    token = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "trace",
            "resource_id": str(trace.id),
            "access_type": "public",
        },
        format="json",
    ).json()["result"]["token"]

    response = api_client.get(f"/tracer/shared/{token}/traces/{trace.id}/")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    fake_trace_detail.assert_not_called()


@pytest.mark.django_db
def test_shared_issue_trace_410_after_revoke(
    api_client, auth_client, error_issue, error_feed_licensed, fake_trace_detail
):
    link = _share_error_issue(auth_client, "E-SHARE01").json()["result"]
    auth_client.delete(f"/tracer/shared-links/{link['id']}/")

    response = api_client.get(
        f"/tracer/shared/{link['token']}/traces/{_member_trace_id(error_issue)}/"
    )

    assert response.status_code == status.HTTP_410_GONE


@pytest.mark.django_db
def test_error_issue_shared_traces_match_the_issue_page_page_size(
    api_client, auth_client, error_issue, error_feed_licensed
):
    from unittest.mock import patch

    from tracer.utils import feed as feed_service

    token = _share_error_issue(auth_client, "E-SHARE01").json()["result"]["token"]
    with patch(
        "tracer.utils.feed.get_traces_tab", wraps=feed_service.get_traces_tab
    ) as traces_tab:
        api_client.get(f"/tracer/shared/{token}/")

    assert traces_tab.call_args.kwargs["limit"] == 200


@pytest.mark.django_db
def test_shared_issue_sidebar_follows_the_picked_trace(
    api_client, auth_client, error_issue, error_feed_licensed
):
    from unittest.mock import patch

    from tracer.utils import feed as feed_service

    token = _share_error_issue(auth_client, "E-SHARE01").json()["result"]["token"]
    trace_id = _member_trace_id(error_issue)
    with patch(
        "tracer.utils.feed.get_sidebar", wraps=feed_service.get_sidebar
    ) as sidebar:
        response = api_client.get(
            f"/tracer/shared/{token}/sidebar/", {"trace_id": trace_id}
        )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert "timeline" in response.json()["result"]
    assert sidebar.call_args.kwargs["trace_id"] == trace_id
    assert sidebar.call_args.args[0] == "E-SHARE01"


@pytest.mark.django_db
def test_shared_issue_sidebar_404_for_trace_outside_cluster(
    api_client, auth_client, error_issue, error_feed_licensed
):
    token = _share_error_issue(auth_client, "E-SHARE01").json()["result"]["token"]

    response = api_client.get(
        f"/tracer/shared/{token}/sidebar/", {"trace_id": str(uuid.uuid4())}
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_shared_issue_sidebar_enforces_restricted_acl(
    api_client, auth_client, error_issue, error_feed_licensed
):
    token = _share_error_issue(
        auth_client,
        "E-SHARE01",
        access_type="restricted",
        emails=["sidebar-viewer@example.com"],
    ).json()["result"]["token"]

    response = api_client.get(
        f"/tracer/shared/{token}/sidebar/",
        {"trace_id": _member_trace_id(error_issue)},
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
def test_shared_issue_trace_serves_the_issues_working_trace(
    api_client, auth_client, error_issue_project, error_feed_licensed, fake_trace_detail
):
    working = str(uuid.uuid4())
    _make_error_issue(error_issue_project, success_trace_id=working)
    token = _share_error_issue(auth_client, "E-SHARE01").json()["result"]["token"]

    response = api_client.get(f"/tracer/shared/{token}/traces/{working}/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["result"]["trace"]["id"] == working
    other = api_client.get(f"/tracer/shared/{token}/traces/{uuid.uuid4()}/")
    assert other.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_shared_issue_trace_reads_the_real_trace_for_signed_out_and_other_org_viewers(
    api_client, auth_client, project, trace, observation_span, error_feed_licensed
):
    from accounts.models.organization import Organization
    from conftest import WorkspaceAwareAPIClient
    from tracer.models.trace_error_analysis import ErrorClusterTraces

    group = _make_error_issue(project, cluster_id="E-REALTRACE")
    ErrorClusterTraces.objects.create(cluster=group, trace_id=str(trace.id))
    token = _share_error_issue(auth_client, "E-REALTRACE").json()["result"]["token"]
    url = f"/tracer/shared/{token}/traces/{trace.id}/"

    signed_out = api_client.get(url)
    assert signed_out.status_code == status.HTTP_200_OK, signed_out.json()
    result = signed_out.json()["result"]
    assert result["trace"]["id"] == str(trace.id)
    span_ids = [node["observation_span"]["id"] for node in result["observation_spans"]]
    assert span_ids == [observation_span.id]

    other_org = Organization.objects.create(name="Shared Trace Viewer Org")
    viewer = User.objects.create_user(
        email="shared-trace-viewer@example.com",
        password="testpassword123",
        name="Other Org Viewer",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    viewer_workspace = Workspace.no_workspace_objects.create(
        name=f"Shared Trace Viewer Workspace {uuid.uuid4().hex[:8]}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=viewer,
    )
    viewer_client = WorkspaceAwareAPIClient()
    viewer_client.force_authenticate(user=viewer)
    viewer_client.set_workspace(viewer_workspace)
    try:
        other = viewer_client.get(url)
    finally:
        viewer_client.stop_workspace_injection()
    assert other.status_code == status.HTTP_200_OK, other.json()
    assert other.json()["result"]["trace"]["id"] == str(trace.id)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change", ["as_shared", "link_without_workspace", "sharer_left_org"]
)
def test_shared_issue_trace_reads_the_issue_project_among_the_link_projects(
    api_client,
    auth_client,
    user,
    organization,
    workspace,
    project,
    trace,
    observation_span,
    error_feed_licensed,
    change,
):
    """The shared trace comes from the issue's project, searched among the
    projects the issue page resolves for the link. A newer copy of the same
    trace id in another project of the link is not served, whatever the
    link's workspace or its sharer's current membership."""
    from accounts.models.organization_membership import OrganizationMembership
    from tracer.models.trace_error_analysis import ErrorClusterTraces

    group = _make_error_issue(project, cluster_id="E-LINKSCOPE")
    ErrorClusterTraces.objects.create(cluster=group, trace_id=str(trace.id))
    replay = Project.objects.create(
        name=f"Replay Project {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    replay_span = _seed_collector_span(replay, str(trace.id))
    token = _share_error_issue(auth_client, "E-LINKSCOPE").json()["result"]["token"]
    if change == "link_without_workspace":
        SharedLink.no_workspace_objects.filter(token=token).update(workspace=None)
    elif change == "sharer_left_org":
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(is_active=False)

    issue = api_client.get(f"/tracer/shared/{token}/")
    assert issue.status_code == status.HTTP_200_OK, issue.json()
    response = api_client.get(f"/tracer/shared/{token}/traces/{trace.id}/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    result = response.json()["result"]
    assert result["trace"]["id"] == str(trace.id)
    span_ids = [node["observation_span"]["id"] for node in result["observation_spans"]]
    assert span_ids == [observation_span.id]
    assert replay_span not in span_ids


def _client_for(workspace, member):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    client.set_workspace(workspace)
    return client


def _add_member(
    organization,
    workspace,
    email,
    org_role,
    org_level,
    ws_role=None,
    ws_level=None,
):
    """A user with real organization and workspace memberships."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    member = User.objects.create_user(
        email=email,
        password="testpassword123",
        name="Link Member",
        organization=organization,
        organization_role=org_role,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    if ws_role is not None:
        WorkspaceMembership.no_workspace_objects.create(
            user=member,
            workspace=workspace,
            role=ws_role,
            level=ws_level,
            is_active=True,
            organization_membership=org_membership,
        )
    return member


def _create_restricted_link(auth_client, trace):
    created = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "trace",
            "resource_id": str(trace.id),
            "access_type": "restricted",
            "emails": ["x@example.com"],
        },
        format="json",
    )
    assert created.status_code == status.HTTP_201_CREATED
    return created.json()["result"]


@pytest.mark.django_db
def test_only_creator_or_admin_can_change_or_revoke_a_shared_link(
    auth_client,
    organization,
    workspace,
    trace,
    observation_span,
):
    from tfc.constants.levels import Level

    result = _create_restricted_link(auth_client, trace)
    link_id = result["id"]
    access_id = result["access_list"][0]["id"]
    url = f"/tracer/shared-links/{link_id}/"

    # A real workspace Member who can write, so each 403 is the creator rule.
    colleague = _add_member(
        organization,
        workspace,
        "link-colleague@example.com",
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    )
    assert colleague.can_write_to_workspace(workspace)
    colleague_client = _client_for(workspace, colleague)
    try:
        patched = colleague_client.patch(
            url, data={"access_type": "public"}, format="json"
        )
        put = colleague_client.put(url, data={"access_type": "public"}, format="json")
        added = colleague_client.post(
            f"{url}access/", data={"emails": ["y@example.com"]}, format="json"
        )
        removed = colleague_client.delete(f"{url}access/{access_id}/")
        revoked = colleague_client.delete(url)
    finally:
        colleague_client.stop_workspace_injection()
    assert patched.status_code == status.HTTP_403_FORBIDDEN
    assert put.status_code == status.HTTP_403_FORBIDDEN
    assert added.status_code == status.HTTP_403_FORBIDDEN
    assert removed.status_code == status.HTTP_403_FORBIDDEN
    assert revoked.status_code == status.HTTP_403_FORBIDDEN
    link = SharedLink.objects.get(id=link_id)
    assert link.access_type == "restricted"
    assert link.is_active
    assert link.access_list.filter(deleted=False).count() == 1

    org_admin = _add_member(
        organization,
        workspace,
        "link-admin@example.com",
        OrganizationRoles.ADMIN,
        Level.ADMIN,
        OrganizationRoles.WORKSPACE_ADMIN,
        Level.WORKSPACE_ADMIN,
    )
    admin_client = _client_for(workspace, org_admin)
    try:
        by_admin = admin_client.patch(
            url, data={"access_type": "public"}, format="json"
        )
    finally:
        admin_client.stop_workspace_injection()
    assert by_admin.status_code == status.HTTP_200_OK, by_admin.json()

    ws_admin = _add_member(
        organization,
        workspace,
        "link-ws-admin@example.com",
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        OrganizationRoles.WORKSPACE_ADMIN,
        Level.WORKSPACE_ADMIN,
    )
    ws_admin_client = _client_for(workspace, ws_admin)
    try:
        by_ws_admin = ws_admin_client.patch(
            url, data={"access_type": "restricted"}, format="json"
        )
    finally:
        ws_admin_client.stop_workspace_injection()
    assert by_ws_admin.status_code == status.HTTP_200_OK, by_ws_admin.json()

    by_creator = auth_client.delete(url)
    assert by_creator.status_code == status.HTTP_200_OK
    assert not SharedLink.objects.get(id=link_id).is_active


@pytest.mark.django_db
def test_viewer_cannot_create_a_public_shared_link(
    organization,
    workspace,
    trace,
    observation_span,
):
    from tfc.constants.levels import Level

    viewer = _add_member(
        organization,
        workspace,
        "link-viewer@example.com",
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.VIEWER,
        OrganizationRoles.WORKSPACE_VIEWER,
        Level.WORKSPACE_VIEWER,
    )
    viewer_client = _client_for(workspace, viewer)
    try:
        response = viewer_client.post(
            "/tracer/shared-links/",
            data={
                "resource_type": "trace",
                "resource_id": str(trace.id),
                "access_type": "public",
            },
            format="json",
        )
        public_links = SharedLink.objects.filter(
            created_by=viewer, access_type="public"
        ).count()
        # Positive control: the span exists, so a restricted create by the
        # same viewer works and the 403 above comes from the public rule.
        control = viewer_client.post(
            "/tracer/shared-links/",
            data={
                "resource_type": "trace",
                "resource_id": str(trace.id),
                "access_type": "restricted",
            },
            format="json",
        )
    finally:
        viewer_client.stop_workspace_injection()
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert public_links == 0
    assert control.status_code == status.HTTP_201_CREATED, control.json()


@pytest.mark.django_db
def test_viewer_can_manage_the_acl_of_their_own_restricted_link(
    organization,
    workspace,
    trace,
    observation_span,
):
    from tfc.constants.levels import Level

    viewer = _add_member(
        organization,
        workspace,
        "link-acl-viewer@example.com",
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.VIEWER,
        OrganizationRoles.WORKSPACE_VIEWER,
        Level.WORKSPACE_VIEWER,
    )
    assert not viewer.can_write_to_workspace(workspace)
    viewer_client = _client_for(workspace, viewer)
    try:
        result = _create_restricted_link(viewer_client, trace)
        url = f"/tracer/shared-links/{result['id']}/"
        added = viewer_client.post(
            f"{url}access/", data={"emails": ["y@example.com"]}, format="json"
        )
        added_id = added.json()["result"][0]["id"]
        removed = viewer_client.delete(f"{url}access/{added_id}/")
        # Turning the link public still needs write access.
        patched = viewer_client.patch(
            url, data={"access_type": "public"}, format="json"
        )
    finally:
        viewer_client.stop_workspace_injection()
    assert added.status_code == status.HTTP_201_CREATED, added.json()
    assert removed.status_code == status.HTTP_200_OK, removed.json()
    assert patched.status_code == status.HTTP_403_FORBIDDEN
    link = SharedLink.objects.get(id=result["id"])
    assert link.access_type == "restricted"
    assert list(
        link.access_list.filter(deleted=False).values_list("email", flat=True)
    ) == ["x@example.com"]


@pytest.mark.django_db
def test_mine_filter_lists_only_the_callers_own_links(
    auth_client,
    organization,
    workspace,
    trace,
    observation_span,
):
    from tfc.constants.levels import Level

    own = _create_restricted_link(auth_client, trace)
    colleague = _add_member(
        organization,
        workspace,
        "link-lister@example.com",
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    )
    colleague_client = _client_for(workspace, colleague)
    try:
        everything = colleague_client.get(
            "/tracer/shared-links/",
            {"resource_type": "trace", "resource_id": str(trace.id)},
        )
        mine_before = colleague_client.get(
            "/tracer/shared-links/",
            {
                "resource_type": "trace",
                "resource_id": str(trace.id),
                "mine": "true",
            },
        )
        created = colleague_client.post(
            "/tracer/shared-links/",
            data={
                "resource_type": "trace",
                "resource_id": str(trace.id),
                "access_type": "restricted",
            },
            format="json",
        )
        mine_after = colleague_client.get(
            "/tracer/shared-links/",
            {
                "resource_type": "trace",
                "resource_id": str(trace.id),
                "mine": "true",
            },
        )
    finally:
        colleague_client.stop_workspace_injection()
    assert created.status_code == status.HTTP_201_CREATED
    assert own["id"] in [row["id"] for row in everything.json()["result"]]
    assert mine_before.json()["result"] == []
    mine_ids = [row["id"] for row in mine_after.json()["result"]]
    assert mine_ids == [created.json()["result"]["id"]]


@pytest.mark.django_db
def test_legacy_workspace_admin_role_is_not_a_link_admin_without_workspace(
    organization,
    workspace,
    user,
):
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level
    from tracer.views.shared_link import _can_manage_link

    link = SharedLink.objects.create(
        resource_type="trace",
        resource_id=str(uuid.uuid4()),
        created_by=user,
        organization=organization,
        workspace=None,
    )
    # post_save assigns a workspace, so clear it to model a legacy link.
    SharedLink.no_workspace_objects.filter(id=link.id).update(workspace=None)
    link.refresh_from_db()
    assert link.workspace_id is None
    legacy = User.objects.create_user(
        email="link-legacy@example.com",
        password="testpassword123",
        name="Link Legacy",
        organization=organization,
        organization_role=OrganizationRoles.WORKSPACE_ADMIN,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=legacy,
        organization=organization,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=None,
        is_active=True,
    )
    assert not _can_manage_link(legacy, link)

    org_admin = _add_member(
        organization,
        workspace,
        "link-org-admin@example.com",
        OrganizationRoles.ADMIN,
        Level.ADMIN,
    )
    assert _can_manage_link(org_admin, link)
    assert _can_manage_link(user, link)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "acl_email,viewer_email,expected_status",
    [
        ("Viewer@Example.COM", "viewer@example.com", status.HTTP_200_OK),
        ("viewer@example.com", "VIEWER@EXAMPLE.COM", status.HTTP_200_OK),
        ("kelvin@example.com", "\u212aelvin@example.com", status.HTTP_403_FORBIDDEN),
        ("admin@example.com", "adm\u0130n@example.com", status.HTTP_403_FORBIDDEN),
        # U+0131 (dotless i) and U+017F (long s) fold onto ASCII under
        # Postgres UPPER(), so these two catch an email__iexact regression.
        ("admin@example.com", "adm\u0131n@example.com", status.HTTP_403_FORBIDDEN),
        ("sam@example.com", "\u017fam@example.com", status.HTTP_403_FORBIDDEN),
    ],
)
def test_restricted_shared_link_uses_ascii_only_case_folding(
    api_client,
    auth_client,
    organization,
    workspace,
    user,
    acl_email,
    viewer_email,
    expected_status,
):
    dashboard = Dashboard.objects.create(
        workspace=workspace,
        name="ASCII case fold test dashboard",
        created_by=user,
        updated_by=user,
    )
    create_resp = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "dashboard",
            "resource_id": str(dashboard.id),
            "access_type": "restricted",
            "emails": [acl_email],
        },
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    token = create_resp.json()["result"]["token"]

    viewer = User.objects.create_user(
        email=viewer_email,
        password="testpassword123",
        name="Shared Link Case Test Viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    api_client.force_authenticate(user=viewer)
    resp = api_client.get(f"/tracer/shared/{token}/")
    assert resp.status_code == expected_status


def _normalized_access_entry(entry):
    return {
        key: value
        for key, value in entry.items()
        if key not in {"id", "email", "created_at"}
    }


@pytest.mark.django_db
def test_shared_link_access_grants_give_same_reply_outside_organization(
    api_client,
    auth_client,
    organization,
    observe_project,
):
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level

    other_org = Organization.objects.create(name="External Share Org")
    outsider = User.objects.create_user(
        email="outsider@external-org.example",
        password="testpassword123",
        name="External User",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=outsider,
        organization=other_org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    colleague = User.objects.create_user(
        email="colleague@same-org.example",
        password="testpassword123",
        name="Same Org Colleague",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=colleague,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    multi_org_colleague = User.objects.create_user(
        email="multi-org@external-org.example",
        password="testpassword123",
        name="Multi Org Colleague",
        organization=other_org,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=multi_org_colleague,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    former_member = User.objects.create_user(
        email="former@same-org.example",
        password="testpassword123",
        name="Former Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=former_member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    unregistered_email = "unregistered@external.example"

    created = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "project",
            "resource_id": str(observe_project.id),
            "access_type": "restricted",
            "emails": [
                unregistered_email,
                outsider.email,
                former_member.email,
                colleague.email,
                multi_org_colleague.email,
            ],
        },
        format="json",
    )
    assert created.status_code == status.HTTP_201_CREATED
    link = created.json()["result"]
    by_email = {row["email"]: row for row in link["access_list"]}

    expected_shape = _normalized_access_entry(by_email[unregistered_email])
    assert _normalized_access_entry(by_email[outsider.email]) == expected_shape
    assert _normalized_access_entry(by_email[former_member.email]) == expected_shape
    assert by_email[unregistered_email]["user"] is None
    assert by_email[outsider.email]["user"] is None
    assert by_email[former_member.email]["user"] is None
    assert by_email[colleague.email]["user"] == str(colleague.id)
    assert by_email[multi_org_colleague.email]["user"] == str(multi_org_colleague.id)
    assert str(outsider.id) not in str(created.json())
    assert str(former_member.id) not in str(created.json())
    outsider_access = SharedLinkAccess.objects.get(
        shared_link_id=link["id"],
        email=outsider.email,
    )
    assert outsider_access.user_id is None

    second_link = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "project",
            "resource_id": str(observe_project.id),
            "access_type": "restricted",
        },
        format="json",
    )
    assert second_link.status_code == status.HTTP_201_CREATED
    link_id = second_link.json()["result"]["id"]
    token = second_link.json()["result"]["token"]

    unregistered_add = auth_client.post(
        f"/tracer/shared-links/{link_id}/access/",
        data={"emails": ["fresh-unregistered@external.example"]},
        format="json",
    )
    outsider_add = auth_client.post(
        f"/tracer/shared-links/{link_id}/access/",
        data={"emails": [outsider.email]},
        format="json",
    )
    assert unregistered_add.status_code == status.HTTP_201_CREATED
    assert outsider_add.status_code == status.HTTP_201_CREATED
    assert unregistered_add.json()["status"] == outsider_add.json()["status"]
    unregistered_row = unregistered_add.json()["result"][0]
    outsider_row = outsider_add.json()["result"][0]
    expected_add = _normalized_access_entry(unregistered_row)
    assert _normalized_access_entry(outsider_row) == expected_add
    assert outsider_row["user"] is None
    assert str(outsider.id) not in str(outsider_add.json())

    # Removing and re-inviting an external email still keeps user as None,
    # and the invited user can still open the restricted link by email.
    removed = auth_client.delete(
        f"/tracer/shared-links/{link_id}/access/{outsider_row['id']}/"
    )
    assert removed.status_code == status.HTTP_200_OK
    readded = auth_client.post(
        f"/tracer/shared-links/{link_id}/access/",
        data={"emails": [outsider.email]},
        format="json",
    )
    assert readded.status_code == status.HTTP_201_CREATED
    assert readded.json()["result"][0]["user"] is None
    assert str(outsider.id) not in str(readded.json())

    colleague_add = auth_client.post(
        f"/tracer/shared-links/{link_id}/access/",
        data={"emails": [colleague.email.upper()]},
        format="json",
    )
    assert colleague_add.status_code == status.HTTP_201_CREATED
    assert colleague_add.json()["result"][0]["user"] == str(colleague.id)

    api_client.force_authenticate(user=outsider)
    resolved = api_client.get(f"/tracer/shared/{token}/")
    assert resolved.status_code == status.HTTP_200_OK
    assert resolved.json()["data"]["id"] == str(observe_project.id)


@pytest.mark.django_db
def test_shared_link_detail_omits_user_id_outside_the_organization(
    auth_client,
    organization,
    observe_project,
    user,
):
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level

    other_org = Organization.objects.create(name="Stored Row External Org")
    outsider = User.objects.create_user(
        email="stored-outsider@external-org.example",
        password="testpassword123",
        name="Stored Outsider",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    colleague = User.objects.create_user(
        email="departing-member@same-org.example",
        password="testpassword123",
        name="Departing Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=colleague,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )

    created = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "project",
            "resource_id": str(observe_project.id),
            "access_type": "restricted",
            "emails": [colleague.email],
        },
        format="json",
    )
    assert created.status_code == status.HTTP_201_CREATED
    link_id = created.json()["result"]["id"]
    link = SharedLink.no_workspace_objects.get(id=link_id)

    # Simulate a pre-existing row storing a user from another organization.
    SharedLinkAccess.objects.create(
        shared_link=link,
        email=outsider.email,
        user=outsider,
        granted_by=user,
    )
    # Deactivate the same-organization member's membership after the grant.
    membership.is_active = False
    membership.save(update_fields=["is_active"])

    detail = auth_client.get(f"/tracer/shared-links/{link_id}/")
    assert detail.status_code == status.HTTP_200_OK
    by_email = {row["email"]: row for row in detail.json()["result"]["access_list"]}
    assert by_email[outsider.email]["user"] is None
    assert by_email[colleague.email]["user"] is None
    assert str(outsider.id) not in str(detail.json())
    assert str(colleague.id) not in str(detail.json())


@pytest.mark.django_db
def test_shared_link_access_and_create_require_matching_workspace(
    auth_client,
    organization,
    observe_project,
    user,
):
    from rest_framework.test import APIClient

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from conftest import WorkspaceAwareAPIClient
    from tfc.constants.levels import Level

    created = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "project",
            "resource_id": str(observe_project.id),
            "access_type": "restricted",
        },
        format="json",
    )
    assert created.status_code == status.HTTP_201_CREATED
    link_id = created.json()["result"]["id"]

    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Other Share Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_ws_member = User.objects.create_user(
        email="other-ws-member@same-org.example",
        password="testpassword123",
        name="Other Workspace Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    other_org_membership = OrganizationMembership.no_workspace_objects.create(
        user=other_ws_member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=other_workspace,
        user=other_ws_member,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=other_org_membership,
        is_active=True,
    )

    other_ws_client = WorkspaceAwareAPIClient()
    other_ws_client.force_authenticate(user=other_ws_member)
    other_ws_client.set_workspace(other_workspace)
    try:
        other_ws_add = other_ws_client.post(
            f"/tracer/shared-links/{link_id}/access/",
            data={"emails": ["other-ws-invite@external.example"]},
            format="json",
        )
        other_ws_detail = other_ws_client.get(f"/tracer/shared-links/{link_id}/")
        other_ws_create = other_ws_client.post(
            "/tracer/shared-links/",
            data={
                "resource_type": "project",
                "resource_id": str(observe_project.id),
                "access_type": "restricted",
                "emails": ["other-ws-create@external.example"],
            },
            format="json",
        )
    finally:
        other_ws_client.stop_workspace_injection()

    assert other_ws_add.status_code == status.HTTP_404_NOT_FOUND
    assert other_ws_detail.status_code == status.HTTP_404_NOT_FOUND
    assert other_ws_create.status_code == status.HTTP_404_NOT_FOUND

    seatless_member = User.objects.create_user(
        email="seatless-member@same-org.example",
        password="testpassword123",
        name="Seatless Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=seatless_member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    no_ws_client = APIClient()
    no_ws_client.force_authenticate(user=seatless_member)
    no_ws_add = no_ws_client.post(
        f"/tracer/shared-links/{link_id}/access/",
        data={"emails": ["no-ws-invite@external.example"]},
        format="json",
    )
    no_ws_detail = no_ws_client.get(f"/tracer/shared-links/{link_id}/")
    no_ws_create = no_ws_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "project",
            "resource_id": str(observe_project.id),
            "access_type": "restricted",
            "emails": ["no-ws-create@external.example"],
        },
        format="json",
    )

    assert no_ws_add.status_code == status.HTTP_404_NOT_FOUND
    assert no_ws_detail.status_code == status.HTTP_404_NOT_FOUND
    assert no_ws_create.status_code == status.HTTP_404_NOT_FOUND
    assert SharedLinkAccess.objects.filter(shared_link_id=link_id).count() == 0
    project_links = SharedLink.no_workspace_objects.filter(
        resource_type="project",
        resource_id=str(observe_project.id),
    )
    assert project_links.count() == 1
