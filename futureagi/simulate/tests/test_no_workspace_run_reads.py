import json
from unittest.mock import patch

import pytest

from model_hub.models.run_prompt import PromptTemplate
from simulate.models import CallExecution, Persona, RunTest, Scenarios, TestExecution
from simulate.views.persona import accessible_persona_queryset
from simulate.views.prompt_simulation import (
    PromptSimulationDetailView,
    PromptSimulationListCreateView,
    PromptSimulationScenariosView,
)
from simulate.views.run_test import (
    CSVExportView,
    RunTestAnalyticsView,
    RunTestAPIView,
    RunTestCallExecutionsView,
    RunTestDetailView,
    RunTestListView,
    RunTestScenariosView,
    TestExecutionStatusView,
)
from simulate.views.scenarios import (
    ScenarioDetailView,
    ScenarioMultiDatasetColumnsView,
    ScenariosListView,
)
from simulate.views.scoping import run_test_workspace_filter
from simulate.views.session_comparison_chat_sim import SessionComparisonChatSimView
from tfc.tests.no_workspace_layout import dispatch_get, request_for

pytest_plugins = ["tfc.tests.no_workspace_layout"]
pytestmark = pytest.mark.django_db


def _seed_simulation_rows(layout):
    run_w1 = RunTest.no_workspace_objects.create(
        name="Run W1", organization=layout.org_a, workspace=layout.w1
    )
    run_w2 = RunTest.no_workspace_objects.create(
        name="Run W2", organization=layout.org_a, workspace=layout.w2
    )
    run_b = RunTest.no_workspace_objects.create(
        name="Run Org B", organization=layout.org_b, workspace=layout.w3
    )

    scenario_w1 = Scenarios.no_workspace_objects.create(
        name="Scenario W1",
        source="synthetic",
        organization=layout.org_a,
        workspace=layout.w1,
    )
    scenario_w2 = Scenarios.no_workspace_objects.create(
        name="Scenario W2",
        source="synthetic",
        organization=layout.org_a,
        workspace=layout.w2,
    )
    scenario_b = Scenarios.no_workspace_objects.create(
        name="Scenario Org B",
        source="synthetic",
        organization=layout.org_b,
        workspace=layout.w3,
    )

    run_w1.scenarios.add(scenario_w1)
    run_w2.scenarios.add(scenario_w2)
    run_b.scenarios.add(scenario_b)

    exec_w1 = TestExecution.no_workspace_objects.create(
        run_test=run_w1, status="completed"
    )
    exec_w2 = TestExecution.no_workspace_objects.create(
        run_test=run_w2, status="completed"
    )
    call_w1 = CallExecution.no_workspace_objects.create(
        test_execution=exec_w1,
        scenario=scenario_w1,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )
    call_w2 = CallExecution.no_workspace_objects.create(
        test_execution=exec_w2,
        scenario=scenario_w2,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )

    return {
        "run_w1": run_w1,
        "run_w2": run_w2,
        "run_b": run_b,
        "scenario_w1": scenario_w1,
        "scenario_w2": scenario_w2,
        "scenario_b": scenario_b,
        "exec_w1": exec_w1,
        "exec_w2": exec_w2,
        "call_w1": call_w1,
        "call_w2": call_w2,
    }


def test_run_test_workspace_filter_enforces_explicit_org_and_role(no_workspace_layout):
    rows = _seed_simulation_rows(no_workspace_layout)

    member_req = request_for(
        no_workspace_layout.member_a, no_workspace_layout.org_a, None
    )
    assert (
        list(RunTest.no_workspace_objects.filter(run_test_workspace_filter(member_req)))
        == []
    )

    admin_b_req = request_for(
        no_workspace_layout.admin_b_member_a, no_workspace_layout.org_a, None
    )
    assert (
        list(
            RunTest.no_workspace_objects.filter(run_test_workspace_filter(admin_b_req))
        )
        == []
    )

    no_org_admin_req = request_for(no_workspace_layout.admin_a, None, None)
    assert (
        list(
            RunTest.no_workspace_objects.filter(
                run_test_workspace_filter(no_org_admin_req)
            )
        )
        == []
    )

    admin_req = request_for(
        no_workspace_layout.admin_a, no_workspace_layout.org_a, None
    )
    admin_ids = set(
        RunTest.no_workspace_objects.filter(
            run_test_workspace_filter(admin_req)
        ).values_list("id", flat=True)
    )
    assert admin_ids == {rows["run_w1"].id, rows["run_w2"].id}
    assert rows["run_b"].id not in admin_ids

    prefixed_ids = set(
        TestExecution.no_workspace_objects.filter(
            run_test_workspace_filter(admin_req, "run_test")
        ).values_list("id", flat=True)
    )
    assert prefixed_ids == {rows["exec_w1"].id, rows["exec_w2"].id}

    w2_req = request_for(
        no_workspace_layout.w2_member,
        no_workspace_layout.org_a,
        no_workspace_layout.w2,
    )
    w2_ids = set(
        RunTest.no_workspace_objects.filter(
            run_test_workspace_filter(w2_req)
        ).values_list("id", flat=True)
    )
    assert w2_ids == {rows["run_w2"].id}


def test_run_test_parent_reads_deny_member_without_workspace_and_allow_admin(
    no_workspace_layout,
):
    rows = _seed_simulation_rows(no_workspace_layout)

    for view_cls in (RunTestListView, RunTestAPIView):
        member_resp = dispatch_get(
            view_cls.as_view(),
            "/simulate/run-tests/",
            user=no_workspace_layout.member_a,
            organization=no_workspace_layout.org_a,
            workspace=None,
            query={"summary": "true"},
        )
        assert member_resp.status_code == 200
        assert member_resp.data["results"] == []

        admin_resp = dispatch_get(
            view_cls.as_view(),
            "/simulate/run-tests/",
            user=no_workspace_layout.admin_a,
            organization=no_workspace_layout.org_a,
            workspace=None,
            query={"summary": "true"},
        )
        assert admin_resp.status_code == 200
        returned_ids = {item["id"] for item in admin_resp.data["results"]}
        assert returned_ids == {str(rows["run_w1"].id), str(rows["run_w2"].id)}

    detail_views = [
        (RunTestDetailView, {"run_test_id": rows["run_w1"].id}, None),
        (TestExecutionStatusView, {"run_test_id": rows["run_w1"].id}, None),
        (RunTestCallExecutionsView, {"run_test_id": rows["run_w1"].id}, None),
        (RunTestAnalyticsView, {"run_test_id": rows["run_w1"].id}, None),
        (RunTestScenariosView, {"run_test_id": rows["run_w1"].id}, None),
        (
            CSVExportView,
            {"item_id": rows["run_w1"].id},
            {"type": "runtest"},
        ),
    ]
    for view_cls, view_kwargs, query in detail_views:
        member_resp = dispatch_get(
            view_cls.as_view(),
            "/simulate/run-tests/detail/",
            user=no_workspace_layout.member_a,
            organization=no_workspace_layout.org_a,
            workspace=None,
            query=query,
            **view_kwargs,
        )
        assert member_resp.status_code == 404, f"{view_cls.__name__} leaked to member"

        cross_org_resp = dispatch_get(
            view_cls.as_view(),
            "/simulate/run-tests/detail/",
            user=no_workspace_layout.admin_b_member_a,
            organization=no_workspace_layout.org_a,
            workspace=None,
            query=query,
            **view_kwargs,
        )
        assert cross_org_resp.status_code == 404

    w2_detail = dispatch_get(
        RunTestDetailView.as_view(),
        "/simulate/run-tests/detail/",
        user=no_workspace_layout.w2_member,
        organization=no_workspace_layout.org_a,
        workspace=no_workspace_layout.w2,
        run_test_id=rows["run_w2"].id,
    )
    assert w2_detail.status_code == 200


def test_session_comparison_denies_without_baseline_reads(no_workspace_layout):
    rows = _seed_simulation_rows(no_workspace_layout)

    with (
        patch(
            "simulate.views.session_comparison_chat_sim.fetch_voice_conversation_span"
        ) as mock_span,
        patch(
            "simulate.views.session_comparison_chat_sim.resolve_session_project_id"
        ) as mock_resolve,
    ):
        resp = dispatch_get(
            SessionComparisonChatSimView.as_view(),
            f"/simulate/session-comparison/{rows['call_w1'].id}/",
            user=no_workspace_layout.member_a,
            organization=no_workspace_layout.org_a,
            workspace=None,
            call_execution_id=rows["call_w1"].id,
        )
        assert resp.status_code == 404
        mock_span.assert_not_called()
        mock_resolve.assert_not_called()


def test_accessible_persona_queryset_preserves_system_and_scopes_workspace(
    no_workspace_layout,
):
    system_persona = Persona.no_workspace_objects.create(
        name="System Persona",
        persona_type=Persona.PersonaType.SYSTEM,
    )
    ws1_persona = Persona.no_workspace_objects.create(
        name="W1 Persona",
        persona_type=Persona.PersonaType.WORKSPACE,
        organization=no_workspace_layout.org_a,
        workspace=no_workspace_layout.w1,
    )
    ws2_persona = Persona.no_workspace_objects.create(
        name="W2 Persona",
        persona_type=Persona.PersonaType.WORKSPACE,
        organization=no_workspace_layout.org_a,
        workspace=no_workspace_layout.w2,
    )
    org_b_persona = Persona.no_workspace_objects.create(
        name="Org B Persona",
        persona_type=Persona.PersonaType.WORKSPACE,
        organization=no_workspace_layout.org_b,
        workspace=no_workspace_layout.w3,
    )

    member_req = request_for(
        no_workspace_layout.member_a, no_workspace_layout.org_a, None
    )
    member_ids = set(
        accessible_persona_queryset(member_req).values_list("id", flat=True)
    )
    assert system_persona.id in member_ids
    assert ws1_persona.id not in member_ids
    assert ws2_persona.id not in member_ids
    assert org_b_persona.id not in member_ids

    no_org_req = request_for(no_workspace_layout.admin_a, None, None)
    no_org_ids = set(
        accessible_persona_queryset(no_org_req).values_list("id", flat=True)
    )
    assert system_persona.id in no_org_ids
    assert ws1_persona.id not in no_org_ids

    admin_req = request_for(
        no_workspace_layout.admin_a, no_workspace_layout.org_a, None
    )
    admin_ids = set(accessible_persona_queryset(admin_req).values_list("id", flat=True))
    assert {system_persona.id, ws1_persona.id, ws2_persona.id}.issubset(admin_ids)
    assert org_b_persona.id not in admin_ids

    w2_req = request_for(
        no_workspace_layout.w2_member,
        no_workspace_layout.org_a,
        no_workspace_layout.w2,
    )
    w2_ids = set(accessible_persona_queryset(w2_req).values_list("id", flat=True))
    assert system_persona.id in w2_ids
    assert ws2_persona.id in w2_ids
    assert ws1_persona.id not in w2_ids


def test_scenario_reads_scoped_when_no_workspace(no_workspace_layout):
    rows = _seed_simulation_rows(no_workspace_layout)

    member_list = dispatch_get(
        ScenariosListView.as_view(),
        "/simulate/scenarios/",
        user=no_workspace_layout.member_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
    )
    assert member_list.status_code == 200
    assert member_list.data["results"] == []

    admin_list = dispatch_get(
        ScenariosListView.as_view(),
        "/simulate/scenarios/",
        user=no_workspace_layout.admin_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
    )
    assert admin_list.status_code == 200
    assert {item["id"] for item in admin_list.data["results"]} == {
        str(rows["scenario_w1"].id),
        str(rows["scenario_w2"].id),
    }

    member_multi = dispatch_get(
        ScenarioMultiDatasetColumnsView.as_view(),
        "/simulate/scenarios/get-columns/",
        user=no_workspace_layout.member_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
        query={"scenarios": json.dumps([str(rows["scenario_w1"].id)])},
    )
    assert member_multi.status_code == 200
    assert member_multi.data["column_configs"] == []

    member_detail = dispatch_get(
        ScenarioDetailView.as_view(),
        f"/simulate/scenarios/{rows['scenario_w1'].id}/",
        user=no_workspace_layout.member_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
        scenario_id=rows["scenario_w1"].id,
    )
    assert member_detail.status_code == 404

    admin_detail = dispatch_get(
        ScenarioDetailView.as_view(),
        f"/simulate/scenarios/{rows['scenario_w1'].id}/",
        user=no_workspace_layout.admin_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
        scenario_id=rows["scenario_w1"].id,
    )
    assert admin_detail.status_code == 200


def test_prompt_simulation_reads_scoped_when_no_workspace(no_workspace_layout):
    rows = _seed_simulation_rows(no_workspace_layout)
    template = PromptTemplate.no_workspace_objects.create(
        name="Prompt Template W1",
        organization=no_workspace_layout.org_a,
        workspace=no_workspace_layout.w1,
    )
    prompt_run = RunTest.no_workspace_objects.create(
        name="Prompt Sim W1",
        organization=no_workspace_layout.org_a,
        workspace=no_workspace_layout.w1,
        prompt_template=template,
        source_type="prompt",
    )

    member_list = dispatch_get(
        PromptSimulationListCreateView.as_view(),
        f"/simulate/prompts/{template.id}/simulations/",
        user=no_workspace_layout.member_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
        prompt_template_id=template.id,
    )
    assert member_list.status_code == 404

    admin_list = dispatch_get(
        PromptSimulationListCreateView.as_view(),
        f"/simulate/prompts/{template.id}/simulations/",
        user=no_workspace_layout.admin_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
        prompt_template_id=template.id,
    )
    assert admin_list.status_code == 200
    assert admin_list.data["result"]["count"] == 1

    member_detail = dispatch_get(
        PromptSimulationDetailView.as_view(),
        f"/simulate/prompts/{template.id}/simulations/{prompt_run.id}/",
        user=no_workspace_layout.member_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
        prompt_template_id=template.id,
        run_test_id=prompt_run.id,
    )
    assert member_detail.status_code == 404

    admin_detail = dispatch_get(
        PromptSimulationDetailView.as_view(),
        f"/simulate/prompts/{template.id}/simulations/{prompt_run.id}/",
        user=no_workspace_layout.admin_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
        prompt_template_id=template.id,
        run_test_id=prompt_run.id,
    )
    assert admin_detail.status_code == 200

    member_scenarios = dispatch_get(
        PromptSimulationScenariosView.as_view(),
        "/simulate/prompts/scenarios/",
        user=no_workspace_layout.member_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
    )
    assert member_scenarios.status_code == 200
    assert member_scenarios.data["result"]["results"] == []

    admin_scenarios = dispatch_get(
        PromptSimulationScenariosView.as_view(),
        "/simulate/prompts/scenarios/",
        user=no_workspace_layout.admin_a,
        organization=no_workspace_layout.org_a,
        workspace=None,
    )
    assert admin_scenarios.status_code == 200
    assert {item["id"] for item in admin_scenarios.data["result"]["results"]} == {
        str(rows["scenario_w1"].id),
        str(rows["scenario_w2"].id),
    }
