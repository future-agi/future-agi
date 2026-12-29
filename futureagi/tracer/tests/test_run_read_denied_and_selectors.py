"""Regression tests for run_read_denied and workspace-withheld selector guards."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db.models import Q
from rest_framework import status

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.ai_model import AIModel
from model_hub.models.error_localizer_model import ErrorLocalizerTask
from model_hub.selectors.error_localizer import (
    list_error_localizer_tasks_for_call_execution,
)
from model_hub.selectors.eval_list_charts import read_eval_list_charts
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.selectors.agent_environments import in_scope
from simulate.views.run_policy import _resolve_org_and_workspace
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS, no_rows_q
from tracer.models.project import Project
from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    retrieve_trace_detail_ch,
)
from tracer.services.simulation_project import run_read_denied

pytestmark = pytest.mark.django_db

VOICE_CALL_DETAIL_URL = "/tracer/trace/voice_call_detail/"


def _member_in_workspace(organization, workspace, email):
    member = User.objects.create_user(
        email=email,
        password="testpassword123",
        name="run-scope-member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_mem = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.create(
            workspace=workspace,
            user=member,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
            organization_membership=org_mem,
        )
    return member


def _two_workspace_world(organization, user):
    """Members of workspaces A and B, a project in A, and a run and call in B."""
    clear_workspace_context()
    ws_a = Workspace.no_workspace_objects.create(
        name="Run Scope A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws_b = Workspace.no_workspace_objects.create(
        name="Run Scope B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    member_a = _member_in_workspace(organization, ws_a, "run-scope-a@example.com")
    member_b = _member_in_workspace(organization, ws_b, "run-scope-b@example.com")
    # A project member A can read: the old fallback to the caller's own
    # projects would hand it to a read of B's run.
    project_a = Project.no_workspace_objects.create(
        name="Workspace A Project",
        organization=organization,
        workspace=ws_a,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
        config=[],
    )

    agent_b = AgentDefinition.no_workspace_objects.create(
        agent_name="Workspace B Agent",
        agent_type="voice",
        inbound=True,
        organization=organization,
        workspace=ws_b,
    )
    run_b = RunTest.no_workspace_objects.create(
        name="Workspace B Run",
        organization=organization,
        workspace=ws_b,
        agent_definition=agent_b,
    )
    exec_b = TestExecution.no_workspace_objects.create(
        run_test=run_b,
        agent_definition=agent_b,
        total_scenarios=1,
        total_calls=1,
        completed_calls=0,
    )
    scenario_b = Scenarios.no_workspace_objects.create(
        name="Workspace B Scenario",
        source="synthetic",
        organization=organization,
        workspace=ws_b,
    )
    call_b = CallExecution.no_workspace_objects.create(
        test_execution=exec_b,
        scenario=scenario_b,
        status=CallExecution.CallStatus.COMPLETED,
    )
    clear_workspace_context()
    return SimpleNamespace(
        ws_a=ws_a,
        ws_b=ws_b,
        member_a=member_a,
        member_b=member_b,
        project_a=project_a,
        exec_b=exec_b,
        call_b=call_b,
        run_ids={"test_execution_id": exec_b.id, "call_execution_id": call_b.id},
    )


def _client_for(member, workspace):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    client.set_workspace(workspace)
    return client


def test_run_read_denied_distinguishes_denied_from_readable_run(organization, user):
    world = _two_workspace_world(organization, user)
    req_a = SimpleNamespace(
        user=world.member_a, organization=organization, workspace=world.ws_a
    )
    req_b = SimpleNamespace(
        user=world.member_b, organization=organization, workspace=world.ws_b
    )

    for key, run_id in world.run_ids.items():
        assert run_read_denied(req_a, **{key: run_id}) is True, key
        assert run_read_denied(req_b, **{key: run_id}) is False, key
    assert run_read_denied(req_a) is False
    assert (
        run_read_denied(
            req_a, test_execution_id=world.exec_b.id, call_execution_id=world.call_b.id
        )
        is False
    )


def test_trace_detail_of_a_denied_run_reads_no_project(organization, user):
    world = _two_workspace_world(organization, user)
    req_a = SimpleNamespace(
        user=world.member_a, organization=organization, workspace=world.ws_a
    )
    calls = []

    def fake_read_trace_detail(**kwargs):
        from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailNotFound

        calls.append(list(kwargs["project_ids"]))
        raise TraceDetailNotFound("trace not found")

    from tracer.models.trace import Trace

    def read(**run):
        with (
            patch(
                "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
                side_effect=fake_read_trace_detail,
            ),
            pytest.raises(Trace.DoesNotExist),
        ):
            retrieve_trace_detail_ch(
                SimpleNamespace(), req_a, "trace-denied-run", SimpleNamespace(), **run
            )
        return calls.pop()

    # Without a run, member A reads its own project.
    assert str(world.project_a.id) in read()
    # With a run of workspace B, member A reads no project at all.
    for key, run_id in world.run_ids.items():
        project_ids = read(**{key: run_id})
        assert project_ids == [], key
        assert str(world.project_a.id) not in project_ids
    assert calls == []


@pytest.mark.parametrize("run_key", ["test_execution_id", "call_execution_id"])
def test_voice_call_detail_of_a_denied_run_is_not_found_without_a_read(
    organization, user, monkeypatch, run_key
):
    world = _two_workspace_world(organization, user)
    calls = []

    def fake_read_trace_detail(**kwargs):
        from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailNotFound

        calls.append(list(kwargs["project_ids"]))
        raise TraceDetailNotFound("trace not found")

    monkeypatch.setattr("tracer.views.trace.read_trace_detail", fake_read_trace_detail)
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", object)
    trace_id = str(uuid.uuid4())
    run = {run_key: str(world.run_ids[run_key])}

    client_a = _client_for(world.member_a, world.ws_a)
    client_b = _client_for(world.member_b, world.ws_b)
    try:
        # Member A without a run reads its own project.
        response = client_a.get(VOICE_CALL_DETAIL_URL, {"trace_id": trace_id})
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert calls.pop() == [str(world.project_a.id)]

        # Member B may read the run: the read is reached.
        response = client_b.get(VOICE_CALL_DETAIL_URL, {"trace_id": trace_id, **run})
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert len(calls) == 1
        assert str(world.project_a.id) not in calls.pop()

        # Member A handed B's run: not found, and nothing is read.
        response = client_a.get(VOICE_CALL_DETAIL_URL, {"trace_id": trace_id, **run})
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "trace_id not found" in json.dumps(response.data)
        assert calls == []
    finally:
        client_a.stop_workspace_injection()
        client_b.stop_workspace_injection()


def _physical_selector(project_id):
    return {
        "project_id": str(project_id),
        "trace_id": "trace",
        "start_hour": "2026-08-08T12:00:00Z",
        "observation_type": "span",
        "service_name": "service-a",
        "expected_start_time": "2026-08-08T12:20:00.123456Z",
        "expected_version": "2",
    }


@pytest.mark.parametrize("run_key", ["test_execution_id", "call_execution_id"])
def test_span_detail_of_a_denied_run_opens_no_project(
    organization, user, monkeypatch, run_key
):
    from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailNotFound
    from tracer.views.observation_span import ObservationSpanView

    world = _two_workspace_world(organization, user)
    calls = []

    def fake_retrieve_clickhouse(
        self, request, span_id, analytics, *, authorized_project_ids, **kwargs
    ):
        calls.append(
            (list(authorized_project_ids), kwargs.get("physical_reference") is not None)
        )
        raise TraceDetailNotFound("span not found")

    monkeypatch.setattr(
        ObservationSpanView, "_retrieve_clickhouse", fake_retrieve_clickhouse
    )
    monkeypatch.setattr("tracer.views.observation_span.V2AnalyticsQueryService", object)
    url = f"/tracer/observation-span/{uuid.uuid4().hex[:16]}/"
    run = {run_key: str(world.run_ids[run_key])}
    own = str(world.project_a.id)

    client_a = _client_for(world.member_a, world.ws_a)
    try:
        # Bare span id, no run: member A's own project is searched.
        client_a.get(url)
        assert calls.pop() == ([own], False)
        # Bare span id with B's run: no project is searched.
        client_a.get(url, run)
        assert calls.pop() == ([], False)

        # A physical reference to member A's own project opens without a run.
        client_a.get(url, _physical_selector(own))
        assert calls.pop() == ([own], True)
        # With B's run, the same reference is refused before any read.
        response = client_a.get(url, {**_physical_selector(own), **run})
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "span_reference_not_found" in json.dumps(response.data)
        assert calls == []
    finally:
        client_a.stop_workspace_injection()


def test_selectors_and_run_policy_withhold_rows_without_workspace(
    organization, user, workspace
):
    clear_workspace_context()
    try:
        assert in_scope(None) == Q(workspace__isnull=True)
        set_workspace_context(
            organization=organization,
            workspace=None,
            user=user,
            no_workspace_access=True,
        )
        assert in_scope(None) == no_rows_q()
        assert in_scope(workspace) == Q(workspace=workspace)

        task = ErrorLocalizerTask.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source="simulate",
            metadata={"call_execution_id": "call-123"},
        )
        assert task.pk is not None
        assert (
            list_error_localizer_tasks_for_call_execution(
                "call-123", source="simulate", workspace=None
            ).count()
            == 0
        )

        with patch("model_hub.selectors.eval_list_charts.cache.get") as cache_get:
            chart_result = read_eval_list_charts(
                organization=organization,
                workspace=None,
                template_ids=["tpl-1"],
            )
        cache_get.assert_not_called()
        assert chart_result["query_complete"] is True
        assert "tpl-1" in chart_result["charts"]

        req = SimpleNamespace(user=user, organization=organization, workspace=None)
        setattr(req, NO_WORKSPACE_ACCESS, True)
        resolved_org, resolved_ws = _resolve_org_and_workspace(req)
        assert resolved_org == organization
        assert resolved_ws is None
    finally:
        clear_workspace_context()
