"""Voice call detail resolves simulation context within the request workspace."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.tests.legacy_org_helpers import PASSWORD, signed_in
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.ai_model import AIModel
from simulate.models import CallExecution, RunTest, ScenarioGraph, Scenarios
from simulate.models.test_execution import TestExecution
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.no_workspace_layout import dispatch_get
from tracer.models.project import Project
from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailRead
from tracer.views.trace import TraceView

VOICE_CALL_DETAIL_URL = "/tracer/trace/voice_call_detail/"

pytestmark = pytest.mark.django_db


def _observe_project(organization, workspace, name):
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
        config=[],
    )


def _voice_detail(project_id, trace_id, *, attrs_string=None):
    return TraceDetailRead(
        project_id=str(project_id),
        spans=(
            {
                "id": "root",
                "project_id": str(project_id),
                "trace_id": str(trace_id),
                "parent_span_id": "",
                "name": "conversation",
                "observation_type": "conversation",
                "start_time": datetime(2026, 7, 30, tzinfo=UTC),
                "end_time": datetime(2026, 7, 30, 0, 0, 1, tzinfo=UTC),
                "latency_ms": 1000,
                "status": "OK",
                "provider": "vapi",
                "span_attributes": "{}",
                "metadata_json": "{}",
                "attrs_string": attrs_string or {},
                "attrs_number": {},
                "attrs_bool": {},
            },
        ),
        eval_config_ids=(),
        evals=(),
        annotations=(),
        query_count=3,
        elapsed_ms=1.0,
    )


def _create_simulation_call(
    organization,
    workspace,
    *,
    scenario_name,
    graph_data,
    customer_call_id=None,
    deleted_run=False,
):
    run_test = RunTest.no_workspace_objects.create(
        name=f"Run {scenario_name}",
        organization=organization,
        workspace=workspace,
        deleted=deleted_run,
    )
    scenario = Scenarios.no_workspace_objects.create(
        name=scenario_name,
        source="synthetic",
        organization=organization,
        workspace=workspace,
    )
    graph = ScenarioGraph.objects.create(
        scenario=scenario,
        organization=organization,
        name=f"{scenario_name} graph",
        is_active=True,
        graph_config={"graph_data": graph_data},
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status="completed",
    )
    call = CallExecution.no_workspace_objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        customer_call_id=customer_call_id,
    )
    return run_test, scenario, graph, execution, call


@pytest.fixture
def workspace_layout(db):
    org = Organization.objects.create(name="Voice Context Org")
    owner = User.objects.create_user(
        email=f"owner-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name="Org Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    ws_a = Workspace.objects.create(
        name="Workspace A",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    ws_b = Workspace.objects.create(
        name="Workspace B",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    member_a = _make_workspace_user(
        org,
        ws_a,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="ws-a-member",
    )
    project_a = _observe_project(org, ws_a, "WS-A Observe Voice")
    run_b, scenario_b, graph_b, exec_b, call_b = _create_simulation_call(
        org,
        ws_b,
        scenario_name="Workspace B Scenario",
        graph_data={"nodes": [{"id": "ws-b-node"}]},
        customer_call_id="prov-1",
    )
    return {
        "org": org,
        "owner": owner,
        "ws_a": ws_a,
        "ws_b": ws_b,
        "member_a": member_a,
        "project_a": project_a,
        "run_b": run_b,
        "scenario_b": scenario_b,
        "graph_b": graph_b,
        "exec_b": exec_b,
        "call_b": call_b,
    }


def _patch_detail_reads(monkeypatch, detail, processed_log):
    monkeypatch.setattr(
        "tracer.views.trace.V2AnalyticsQueryService",
        lambda: object(),
    )
    monkeypatch.setattr(
        "tracer.views.trace.read_trace_detail",
        lambda **_kwargs: detail,
    )
    monkeypatch.setattr(
        "tracer.views.trace.ObservabilityService.process_raw_logs",
        lambda *_args, **_kwargs: dict(processed_log),
    )


def test_call_execution_id_from_other_workspace_returns_no_simulation_context(
    workspace_layout, monkeypatch
):
    trace_id = str(uuid.uuid4())
    project_a = workspace_layout["project_a"]
    call_b = workspace_layout["call_b"]
    _patch_detail_reads(
        monkeypatch,
        _voice_detail(
            project_a.id,
            trace_id,
            attrs_string={"fi.simulator.call_execution_id": str(call_b.id)},
        ),
        {"recording_url": "", "call_summary": ""},
    )

    response = signed_in(
        workspace_layout["member_a"],
        workspace_layout["org"],
        workspace_layout["ws_a"],
    ).get(
        VOICE_CALL_DETAIL_URL,
        {"trace_id": trace_id, "project_id": str(project_a.id)},
    )
    clear_workspace_context()

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result.get("call_execution_id") is None
    assert result.get("test_execution_id") is None
    assert result.get("scenario_name") is None
    assert not result.get("scenario_graph")


def test_provider_call_id_from_other_workspace_returns_no_simulation_context(
    workspace_layout, monkeypatch
):
    trace_id = str(uuid.uuid4())
    project_a = workspace_layout["project_a"]
    _patch_detail_reads(
        monkeypatch,
        _voice_detail(project_a.id, trace_id),
        {"call_id": "prov-1", "recording_url": "", "call_summary": ""},
    )

    response = signed_in(
        workspace_layout["member_a"],
        workspace_layout["org"],
        workspace_layout["ws_a"],
    ).get(
        VOICE_CALL_DETAIL_URL,
        {"trace_id": trace_id, "project_id": str(project_a.id)},
    )
    clear_workspace_context()

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result.get("call_execution_id") is None
    assert result.get("test_execution_id") is None
    assert result.get("scenario_name") is None
    assert not result.get("scenario_graph")


def test_provider_call_id_resolves_older_in_workspace_call_over_newer_other_workspace(
    workspace_layout, monkeypatch
):
    trace_id = str(uuid.uuid4())
    project_a = workspace_layout["project_a"]
    call_b = workspace_layout["call_b"]
    _, scenario_a, _, exec_a, call_a = _create_simulation_call(
        workspace_layout["org"],
        workspace_layout["ws_a"],
        scenario_name="Workspace A Scenario",
        graph_data={"nodes": [{"id": "ws-a-node"}]},
        customer_call_id="prov-1",
    )
    CallExecution.no_workspace_objects.filter(id=call_a.id).update(
        created_at=call_b.created_at - timedelta(hours=1)
    )
    _patch_detail_reads(
        monkeypatch,
        _voice_detail(project_a.id, trace_id),
        {"call_id": "prov-1", "recording_url": "", "call_summary": ""},
    )

    response = signed_in(
        workspace_layout["member_a"],
        workspace_layout["org"],
        workspace_layout["ws_a"],
    ).get(
        VOICE_CALL_DETAIL_URL,
        {"trace_id": trace_id, "project_id": str(project_a.id)},
    )
    clear_workspace_context()

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["call_execution_id"] == str(call_a.id)
    assert result["test_execution_id"] == str(exec_a.id)
    assert result["scenario_name"] == scenario_a.name
    assert result["scenario_graph"] == {"nodes": [{"id": "ws-a-node"}]}


def test_owner_without_bound_workspace_resolves_organization_simulation_context(
    workspace_layout, monkeypatch
):
    trace_id = str(uuid.uuid4())
    project_a = workspace_layout["project_a"]
    call_b = workspace_layout["call_b"]
    exec_b = workspace_layout["exec_b"]
    scenario_b = workspace_layout["scenario_b"]
    _patch_detail_reads(
        monkeypatch,
        _voice_detail(
            project_a.id,
            trace_id,
            attrs_string={"fi.simulator.call_execution_id": str(call_b.id)},
        ),
        {"recording_url": "", "call_summary": ""},
    )

    response = dispatch_get(
        TraceView.as_view({"get": "voice_call_detail"}),
        VOICE_CALL_DETAIL_URL,
        user=workspace_layout["owner"],
        organization=workspace_layout["org"],
        workspace=None,
        query={"trace_id": trace_id, "project_id": str(project_a.id)},
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.data["result"]
    assert result["call_execution_id"] == str(call_b.id)
    assert result["test_execution_id"] == str(exec_b.id)
    assert result["scenario_name"] == scenario_b.name
    assert result["scenario_graph"] == {"nodes": [{"id": "ws-b-node"}]}


def test_deleted_run_in_same_workspace_returns_no_simulation_context(
    workspace_layout, monkeypatch
):
    trace_id = str(uuid.uuid4())
    project_a = workspace_layout["project_a"]
    _, _, _, _, deleted_call = _create_simulation_call(
        workspace_layout["org"],
        workspace_layout["ws_a"],
        scenario_name="Deleted WS-A Scenario",
        graph_data={"nodes": [{"id": "deleted-node"}]},
        customer_call_id="prov-deleted",
        deleted_run=True,
    )
    _patch_detail_reads(
        monkeypatch,
        _voice_detail(
            project_a.id,
            trace_id,
            attrs_string={"fi.simulator.call_execution_id": str(deleted_call.id)},
        ),
        {"call_id": "prov-deleted", "recording_url": "", "call_summary": ""},
    )

    response = signed_in(
        workspace_layout["member_a"],
        workspace_layout["org"],
        workspace_layout["ws_a"],
    ).get(
        VOICE_CALL_DETAIL_URL,
        {"trace_id": trace_id, "project_id": str(project_a.id)},
    )
    clear_workspace_context()

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result.get("call_execution_id") is None
    assert result.get("test_execution_id") is None
    assert result.get("scenario_name") is None
    assert not result.get("scenario_graph")
