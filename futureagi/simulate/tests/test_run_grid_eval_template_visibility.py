"""Run-grid read-back visibility checks for evaluation template configs.

The run detail grid emits an evaluation column and its ``eval_config`` only for
templates that have no organization (built-in templates) or belong to the same
organization as the run, whether the binding is active or soft-deleted. A
template that is soft-deleted, or a legacy organization-level template read by
an Admin/Owner from a non-default workspace, keeps its config.
"""

import json
import uuid
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.eval_template_visibility import visible_eval_template_ids
from simulate.models import AgentDefinition, Scenarios
from simulate.models.eval_config import SimulateEvalConfig
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as SimulationTestExecution
from simulate.utils.test_execution_utils import (
    build_eval_column,
    eval_template_visible_to_organization,
    reconcile_eval_column_order,
)

pytestmark = pytest.mark.django_db


def _make_eval_template(
    name_prefix, *, organization, workspace, owner, config, template_type="single"
):
    return EvalTemplate.no_workspace_objects.create(
        name=f"{name_prefix}-{uuid.uuid4().hex[:8]}",
        description="Run grid template visibility fixture",
        organization=organization,
        workspace=workspace,
        owner=owner,
        eval_type="llm",
        template_type=template_type,
        config=config,
    )


def _verdict(name, *, source=None):
    payload = {
        "name": name,
        "output": "Passed",
        "output_type": "Pass/Fail",
        "status": "completed",
    }
    if source is not None:
        payload["source"] = source
    return payload


def _eval_columns_by_id(column_order):
    return {
        str(col["id"]): col
        for col in column_order
        if isinstance(col, dict) and col.get("type") == "evaluation"
    }


@pytest.fixture
def grid_run(db, organization, workspace):
    agent_definition = AgentDefinition.objects.create(
        agent_name="Grid Visibility Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Agent for run-grid template visibility tests.",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator_agent = SimulatorAgent.objects.create(
        name="Grid Visibility Simulator",
        prompt="Simulate a customer.",
        organization=organization,
        workspace=workspace,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4o-mini",
    )
    scenario = Scenarios.objects.create(
        name="Grid Visibility Scenario",
        description="Scenario for run-grid template visibility tests.",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
    )
    run_test = RunTest.objects.create(
        name="Grid Visibility Run",
        description="Run for grid template visibility tests.",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    test_execution = SimulationTestExecution.objects.create(
        run_test=run_test,
        status=SimulationTestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        completed_calls=1,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
    )
    call_execution = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+15551234567",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_type="chat",
        overall_score=4,
        response_time_ms=200,
        conversation_metrics_data={"avg_latency_ms": 100, "csat_score": 4},
        call_metadata={},
    )
    return {
        "run_test": run_test,
        "test_execution": test_execution,
        "call_execution": call_execution,
    }


@pytest.fixture
def other_org_workspace(db, user):
    other_org = Organization.objects.create(name="Other Grid Organization")
    return Workspace.no_workspace_objects.create(
        name="Other Grid Workspace",
        organization=other_org,
        created_by=user,
        is_default=False,
        is_active=True,
    )


def test_run_grid_fresh_column_order_omits_other_org_template_config(
    auth_client, organization, workspace, grid_run, other_org_workspace
):
    """Building default columns on first grid read includes same-org and built-in
    templates and excludes any binding to another organization's template."""
    run_test = grid_run["run_test"]
    test_execution = grid_run["test_execution"]
    call_execution = grid_run["call_execution"]

    own_config = {"output": "Pass/Fail", "rule_prompt": "own-org-prompt"}
    system_config = {"output": "score", "rule_prompt": "builtin-system-prompt"}
    other_config = {"output": "Pass/Fail", "rule_prompt": "other-org-private-prompt"}

    own_template = _make_eval_template(
        "own-live",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=own_config,
    )
    system_template = _make_eval_template(
        "system-live",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        config=system_config,
    )
    other_template = _make_eval_template(
        "other-live",
        organization=other_org_workspace.organization,
        workspace=other_org_workspace,
        owner=OwnerChoices.USER.value,
        config=other_config,
    )

    own_eval = SimulateEvalConfig.objects.create(
        name="Own Eval", eval_template=own_template, run_test=run_test
    )
    system_eval = SimulateEvalConfig.objects.create(
        name="System Eval", eval_template=system_template, run_test=run_test
    )
    other_eval = SimulateEvalConfig.objects.create(
        name="Other Org Eval", eval_template=other_template, run_test=run_test
    )
    call_execution.eval_outputs = {
        str(own_eval.id): _verdict("Own Eval"),
        str(system_eval.id): _verdict("System Eval"),
        str(other_eval.id): _verdict("Other Org Eval"),
    }
    call_execution.save(update_fields=["eval_outputs"])

    response = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")

    assert response.status_code == status.HTTP_200_OK
    eval_cols = _eval_columns_by_id(response.data["column_order"])
    assert set(eval_cols) == {str(own_eval.id), str(system_eval.id)}
    assert eval_cols[str(own_eval.id)]["eval_config"] == own_config
    assert eval_cols[str(system_eval.id)]["eval_config"] == system_config
    assert "other-org-private-prompt" not in response.content.decode("utf-8")

    row = next(
        r for r in response.data["results"] if str(r["id"]) == str(call_execution.id)
    )
    assert set(row["eval_outputs"]) == {str(own_eval.id), str(system_eval.id)}
    assert set(row["eval_metrics"]) == {str(own_eval.id), str(system_eval.id)}

    test_execution.refresh_from_db()
    assert "column_order" not in (test_execution.execution_metadata or {})
    assert "other-org-private-prompt" not in json.dumps(
        test_execution.execution_metadata, default=str
    )


def test_run_grid_readback_strips_persisted_and_soft_deleted_other_org_configs(
    auth_client, organization, workspace, grid_run, other_org_workspace
):
    """Reading back a run with pre-persisted columns drops live and soft-deleted
    other-organization bindings without refreshing their live template config,
    while preserving same-organization (active and removed) and built-in columns."""
    run_test = grid_run["run_test"]
    test_execution = grid_run["test_execution"]
    call_execution = grid_run["call_execution"]

    own_live_config = {"output": "Pass/Fail", "rule_prompt": "own-live-prompt"}
    own_removed_config = {"output": "Pass/Fail", "rule_prompt": "own-removed-prompt"}
    system_config = {"output": "score", "rule_prompt": "system-live-prompt"}
    other_live_v1 = {"output": "Pass/Fail", "rule_prompt": "other-live-v1"}
    other_live_v2 = {"output": "Pass/Fail", "rule_prompt": "other-live-v2-updated"}
    other_removed_config = {
        "output": "Pass/Fail",
        "rule_prompt": "other-removed-live-config",
    }

    own_live_template = _make_eval_template(
        "own-live-rb",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=own_live_config,
    )
    own_removed_template = _make_eval_template(
        "own-removed-rb",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=own_removed_config,
    )
    system_template = _make_eval_template(
        "system-rb",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        config=system_config,
    )
    other_live_template = _make_eval_template(
        "other-live-rb",
        organization=other_org_workspace.organization,
        workspace=other_org_workspace,
        owner=OwnerChoices.USER.value,
        config=other_live_v1,
    )
    other_removed_template = _make_eval_template(
        "other-removed-rb",
        organization=other_org_workspace.organization,
        workspace=other_org_workspace,
        owner=OwnerChoices.USER.value,
        config=other_removed_config,
    )

    own_live = SimulateEvalConfig.objects.create(
        name="Own Live", eval_template=own_live_template, run_test=run_test
    )
    own_removed = SimulateEvalConfig.objects.create(
        name="Own Removed", eval_template=own_removed_template, run_test=run_test
    )
    own_removed.delete()
    system_live = SimulateEvalConfig.objects.create(
        name="System Live", eval_template=system_template, run_test=run_test
    )
    other_live = SimulateEvalConfig.objects.create(
        name="Other Live", eval_template=other_live_template, run_test=run_test
    )
    other_removed = SimulateEvalConfig.objects.create(
        name="Other Removed", eval_template=other_removed_template, run_test=run_test
    )
    other_removed.delete()

    test_execution.execution_metadata = {
        "Provider": True,
        "result_sink": "platform",
        "column_order": [
            {
                "type": "evaluation",
                "id": str(own_live.id),
                "column_name": "Own Live",
                "eval_config": {},
                "visible": True,
            },
            {
                "type": "evaluation",
                "id": str(own_removed.id),
                "column_name": "Own Removed",
                "eval_config": {},
                "visible": True,
            },
            {
                "type": "evaluation",
                "id": str(system_live.id),
                "column_name": "System Live",
                "eval_config": {},
                "visible": True,
            },
            {
                "type": "evaluation",
                "id": str(other_live.id),
                "column_name": "Other Live",
                "eval_config": {"rule_prompt": "other-persisted-live-secret"},
                "visible": True,
            },
            {
                "type": "evaluation",
                "id": str(other_removed.id),
                "column_name": "Other Removed",
                "eval_config": {"rule_prompt": "other-persisted-removed-secret"},
                "visible": True,
            },
        ],
    }
    test_execution.save(update_fields=["execution_metadata"])

    call_execution.eval_outputs = {
        str(own_live.id): _verdict("Own Live"),
        str(own_removed.id): _verdict("Own Removed"),
        str(system_live.id): _verdict("System Live"),
        str(other_live.id): _verdict("Other Live"),
        str(other_removed.id): _verdict("Other Removed"),
    }
    call_execution.save(update_fields=["eval_outputs"])

    EvalTemplate.no_workspace_objects.filter(pk=other_live_template.pk).update(
        config=other_live_v2
    )

    response = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")

    assert response.status_code == status.HTTP_200_OK
    eval_cols = _eval_columns_by_id(response.data["column_order"])
    assert set(eval_cols) == {
        str(own_live.id),
        str(own_removed.id),
        str(system_live.id),
    }
    assert eval_cols[str(own_live.id)]["eval_config"] == own_live_config
    assert eval_cols[str(own_removed.id)]["eval_config"] == own_removed_config
    assert eval_cols[str(system_live.id)]["eval_config"] == system_config

    serialized_response = response.content.decode("utf-8")
    for forbidden in (
        "other-persisted-live-secret",
        "other-live-v2-updated",
        "other-persisted-removed-secret",
        "other-removed-live-config",
    ):
        assert forbidden not in serialized_response

    row = next(
        r for r in response.data["results"] if str(r["id"]) == str(call_execution.id)
    )
    assert row["eval_outputs"][str(own_removed.id)]["removed"] is True
    assert row["eval_metrics"][str(own_removed.id)]["removed"] is True
    assert str(other_live.id) not in row["eval_outputs"]
    assert str(other_live.id) not in row["eval_metrics"]
    assert str(other_removed.id) not in row["eval_outputs"]
    assert str(other_removed.id) not in row["eval_metrics"]

    # Read-back is strictly read-only on GET (never writes execution_metadata back)
    # and leaves the underlying binding rows untouched (no bulk unbind).
    test_execution.refresh_from_db()
    assert test_execution.execution_metadata["result_sink"] == "platform"
    assert SimulateEvalConfig.all_objects.filter(pk=other_live.pk).exists()
    assert SimulateEvalConfig.all_objects.filter(pk=other_removed.pk).exists()


def test_run_grid_grouped_and_invalid_page_responses_omit_other_org_config(
    auth_client, organization, workspace, grid_run, other_org_workspace
):
    """Grouped and out-of-range page grid responses strip other-organization
    eval columns before returning ``column_order``."""
    run_test = grid_run["run_test"]
    test_execution = grid_run["test_execution"]

    own_config = {"output": "Pass/Fail", "rule_prompt": "own-grouped-prompt"}
    other_config = {"output": "Pass/Fail", "rule_prompt": "other-grouped-secret"}

    own_template = _make_eval_template(
        "own-grouped",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=own_config,
    )
    other_template = _make_eval_template(
        "other-grouped",
        organization=other_org_workspace.organization,
        workspace=other_org_workspace,
        owner=OwnerChoices.USER.value,
        config=other_config,
    )

    own_eval = SimulateEvalConfig.objects.create(
        name="Own Grouped", eval_template=own_template, run_test=run_test
    )
    other_eval = SimulateEvalConfig.objects.create(
        name="Other Grouped", eval_template=other_template, run_test=run_test
    )

    stale_metadata = {
        "Provider": True,
        "column_order": [
            {
                "type": "evaluation",
                "id": str(own_eval.id),
                "column_name": "Own Grouped",
                "eval_config": own_config,
                "visible": True,
            },
            {
                "type": "evaluation",
                "id": str(other_eval.id),
                "column_name": "Other Grouped",
                "eval_config": other_config,
                "visible": True,
            },
        ],
    }

    test_execution.execution_metadata = json.loads(json.dumps(stale_metadata))
    test_execution.save(update_fields=["execution_metadata"])
    grouped_response = auth_client.get(
        f"/simulate/test-executions/{test_execution.id}/",
        {"row_groups": json.dumps(["status"])},
    )
    assert grouped_response.status_code == status.HTTP_200_OK
    grouped_cols = _eval_columns_by_id(grouped_response.data["column_order"])
    assert set(grouped_cols) == {str(own_eval.id)}
    assert "other-grouped-secret" not in grouped_response.content.decode("utf-8")

    test_execution.execution_metadata = json.loads(json.dumps(stale_metadata))
    test_execution.save(update_fields=["execution_metadata"])
    invalid_page_response = auth_client.get(
        f"/simulate/test-executions/{test_execution.id}/",
        {"page": 99},
    )
    assert invalid_page_response.status_code == status.HTTP_200_OK
    assert invalid_page_response.data["results"] == []
    invalid_page_cols = _eval_columns_by_id(invalid_page_response.data["column_order"])
    assert set(invalid_page_cols) == {str(own_eval.id)}
    assert "other-grouped-secret" not in invalid_page_response.content.decode("utf-8")


def test_run_grid_harness_output_does_not_retain_other_org_template_column(
    auth_client, grid_run, other_org_workspace
):
    """A persisted column backed by another organization's template is not kept
    through the harness fallback, while genuine harness-native columns stay."""
    run_test = grid_run["run_test"]
    test_execution = grid_run["test_execution"]
    call_execution = grid_run["call_execution"]

    other_template = _make_eval_template(
        "other-harness",
        organization=other_org_workspace.organization,
        workspace=other_org_workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail", "rule_prompt": "other-harness-secret"},
    )
    other_eval = SimulateEvalConfig.objects.create(
        name="Other Harness Eval", eval_template=other_template, run_test=run_test
    )
    native_harness_id = "native-harness-check"

    test_execution.execution_metadata = {
        "Provider": True,
        "column_order": [
            {
                "type": "evaluation",
                "id": str(other_eval.id),
                "column_name": "Other Harness Eval",
                "eval_config": {"rule_prompt": "other-harness-secret"},
                "visible": True,
            },
        ],
    }
    test_execution.save(update_fields=["execution_metadata"])
    call_execution.eval_outputs = {
        str(other_eval.id): _verdict("Other Harness Eval", source="harness"),
        native_harness_id: _verdict("Native Check", source="harness"),
    }
    call_execution.save(update_fields=["eval_outputs"])

    response = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")

    assert response.status_code == status.HTTP_200_OK
    eval_cols = _eval_columns_by_id(response.data["column_order"])
    assert set(eval_cols) == {native_harness_id}
    assert eval_cols[native_harness_id]["source"] == "harness"
    assert "other-harness-secret" not in response.content.decode("utf-8")

    # GET repairs column_order in memory without mutating persisted execution_metadata.
    test_execution.refresh_from_db()
    assert "column_order" in test_execution.execution_metadata


def test_eval_column_helpers_enforce_template_organization_visibility():
    """Unit check for defense-in-depth inside ``build_eval_column`` and
    ``reconcile_eval_column_order`` (including single-pass iterables)."""
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()

    same_ec = SimpleNamespace(
        id="same-id",
        name="Same Org",
        eval_template=SimpleNamespace(
            organization_id=org_a, config={"rule_prompt": "same"}
        ),
    )
    system_ec = SimpleNamespace(
        id="system-id",
        name="System",
        eval_template=SimpleNamespace(
            organization_id=None, config={"rule_prompt": "system"}
        ),
    )
    other_ec = SimpleNamespace(
        id="other-id",
        name="Other Org",
        eval_template=SimpleNamespace(
            organization_id=org_b, config={"rule_prompt": "other"}
        ),
    )

    assert eval_template_visible_to_organization(same_ec.eval_template, org_a) is True
    assert eval_template_visible_to_organization(system_ec.eval_template, org_a) is True
    assert eval_template_visible_to_organization(other_ec.eval_template, org_a) is False
    assert eval_template_visible_to_organization(other_ec.eval_template, None) is False
    assert eval_template_visible_to_organization(None, org_a) is False

    assert build_eval_column(same_ec, organization_id=org_a)["eval_config"] == {
        "rule_prompt": "same"
    }
    assert build_eval_column(system_ec, organization_id=org_a)["eval_config"] == {
        "rule_prompt": "system"
    }
    assert "eval_config" not in build_eval_column(other_ec, organization_id=org_a)
    assert "eval_config" not in build_eval_column(other_ec)

    starting = [
        {"id": "scenario", "column_name": "Scenario", "type": "scenario"},
        {
            "id": "other-id",
            "column_name": "Other Org",
            "eval_config": {"rule_prompt": "stale-other"},
            "visible": True,
            "type": "evaluation",
        },
    ]
    reconciled, changed = reconcile_eval_column_order(
        column_order=starting,
        eval_configs=(ec for ec in (same_ec, system_ec, other_ec)),
        evaluated_eval_ids={"same-id", "system-id", "other-id"},
        organization_id=org_a,
    )

    assert changed is True
    eval_cols = _eval_columns_by_id(reconciled)
    assert set(eval_cols) == {"same-id", "system-id"}
    assert eval_cols["same-id"]["eval_config"] == {"rule_prompt": "same"}
    assert eval_cols["system-id"]["eval_config"] == {"rule_prompt": "system"}

    second_pass, second_changed = reconcile_eval_column_order(
        column_order=reconciled,
        eval_configs=[same_ec, system_ec, other_ec],
        evaluated_eval_ids={"same-id", "system-id", "other-id"},
        organization_id=org_a,
    )
    assert second_changed is False
    assert second_pass == reconciled


def test_run_grid_redacts_other_workspace_template_config_and_keeps_results(
    auth_client,
    grid_run,
    organization,
    workspace,
    user,
):
    """A same-org template from another workspace keeps its column name and
    stored verdicts, but its column eval_config reads as {} and the row metric
    omits template_type."""
    run_test = grid_run["run_test"]
    test_execution = grid_run["test_execution"]
    call_execution = grid_run["call_execution"]

    sibling_workspace = Workspace.no_workspace_objects.create(
        name="Sibling Grid Workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )

    own_config = {"output": "Pass/Fail", "rule_prompt": "same-workspace-prompt"}
    system_config = {"output": "score", "rule_prompt": "builtin-workspace-prompt"}
    sibling_config = {
        "output": "Pass/Fail",
        "rule_prompt": "other-workspace-private-prompt",
    }

    own_template = _make_eval_template(
        "own-ws",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=own_config,
        template_type="single",
    )
    system_template = _make_eval_template(
        "system-ws",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        config=system_config,
        template_type="single",
    )
    sibling_template = _make_eval_template(
        "sibling-ws",
        organization=organization,
        workspace=sibling_workspace,
        owner=OwnerChoices.USER.value,
        config=sibling_config,
        template_type="single",
    )

    own_eval = SimulateEvalConfig.objects.create(
        name="Own Workspace Eval", eval_template=own_template, run_test=run_test
    )
    system_eval = SimulateEvalConfig.objects.create(
        name="System Eval", eval_template=system_template, run_test=run_test
    )
    sibling_eval = SimulateEvalConfig.objects.create(
        name="Sibling Workspace Eval",
        eval_template=sibling_template,
        run_test=run_test,
    )
    call_execution.eval_outputs = {
        str(own_eval.id): _verdict("Own Workspace Eval"),
        str(system_eval.id): _verdict("System Eval"),
        str(sibling_eval.id): _verdict("Sibling Workspace Eval"),
    }
    call_execution.save(update_fields=["eval_outputs"])

    # Seed persisted column_order with stale sibling config to verify scrubbing.
    test_execution.execution_metadata = {
        "Provider": True,
        "column_order": [
            {
                "id": str(sibling_eval.id),
                "column_name": "Sibling Workspace Eval",
                "type": "evaluation",
                "visible": True,
                "eval_config": sibling_config,
            }
        ],
    }
    test_execution.save(update_fields=["execution_metadata"])

    response = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")

    assert response.status_code == status.HTTP_200_OK
    eval_cols = _eval_columns_by_id(response.data["column_order"])
    assert set(eval_cols) == {
        str(own_eval.id),
        str(system_eval.id),
        str(sibling_eval.id),
    }
    assert eval_cols[str(own_eval.id)]["eval_config"] == own_config
    assert eval_cols[str(system_eval.id)]["eval_config"] == system_config
    assert eval_cols[str(sibling_eval.id)]["column_name"] == "Sibling Workspace Eval"
    assert eval_cols[str(sibling_eval.id)]["eval_config"] == {}
    assert "other-workspace-private-prompt" not in response.content.decode("utf-8")

    row = next(
        r for r in response.data["results"] if str(r["id"]) == str(call_execution.id)
    )
    assert row["eval_outputs"][str(sibling_eval.id)]["value"] == "Passed"
    assert row["eval_metrics"][str(own_eval.id)]["template_type"] == "single"
    assert row["eval_metrics"][str(system_eval.id)]["template_type"] == "single"
    assert row["eval_metrics"][str(sibling_eval.id)]["name"] == "Sibling Workspace Eval"
    assert row["eval_metrics"][str(sibling_eval.id)]["value"] == "Passed"
    assert row["eval_metrics"][str(sibling_eval.id)]["template_type"] is None


def test_eval_column_helpers_redact_config_when_template_not_in_visible_ids():
    """Unit check: build_eval_column and reconcile_eval_column_order keep the
    column name and emit empty eval_config when a same-org template id is not
    in visible_template_ids."""
    org_a = uuid.uuid4()
    same_ws_tid = uuid.uuid4()
    other_ws_tid = uuid.uuid4()

    same_ws_ec = SimpleNamespace(
        id="same-ws-id",
        name="Same WS Eval",
        eval_template=SimpleNamespace(
            id=same_ws_tid,
            organization_id=org_a,
            config={"rule_prompt": "same-ws"},
        ),
    )
    other_ws_ec = SimpleNamespace(
        id="other-ws-id",
        name="Other WS Eval",
        eval_template=SimpleNamespace(
            id=other_ws_tid,
            organization_id=org_a,
            config={"rule_prompt": "other-ws-secret"},
        ),
    )
    visible_ids = {str(same_ws_tid)}

    same_col = build_eval_column(
        same_ws_ec, organization_id=org_a, visible_template_ids=visible_ids
    )
    other_col = build_eval_column(
        other_ws_ec, organization_id=org_a, visible_template_ids=visible_ids
    )
    assert same_col["eval_config"] == {"rule_prompt": "same-ws"}
    assert other_col["column_name"] == "Other WS Eval"
    assert other_col["eval_config"] == {}

    reconciled, changed = reconcile_eval_column_order(
        column_order=[
            {
                "id": "other-ws-id",
                "column_name": "Other WS Eval",
                "type": "evaluation",
                "visible": True,
                "eval_config": {"rule_prompt": "other-ws-secret"},
            }
        ],
        eval_configs=[same_ws_ec, other_ws_ec],
        evaluated_eval_ids={"same-ws-id", "other-ws-id"},
        organization_id=org_a,
        visible_template_ids=visible_ids,
    )
    assert changed is True
    cols = _eval_columns_by_id(reconciled)
    assert cols["same-ws-id"]["eval_config"] == {"rule_prompt": "same-ws"}
    assert cols["other-ws-id"]["column_name"] == "Other WS Eval"
    assert cols["other-ws-id"]["eval_config"] == {}


def _soft_delete_template(template):
    EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
        deleted=True, deleted_at=timezone.now()
    )


def _make_legacy_org_template(name_prefix, *, organization, workspace, config):
    """An organization-level template with no workspace (legacy shape)."""
    template = _make_eval_template(
        name_prefix,
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=config,
    )
    EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(workspace=None)
    return template


def test_visible_eval_template_ids_run_grid_opt_ins(
    organization, workspace, user, other_org_workspace
):
    """``include_deleted`` and ``include_legacy_org_level`` widen only within
    the caller's own scope; the defaults stay unchanged for other surfaces."""
    secondary = Workspace.no_workspace_objects.create(
        name="Secondary Visibility Workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )
    config = {"output": "Pass/Fail"}

    def make(prefix, org, ws):
        return _make_eval_template(
            prefix,
            organization=org,
            workspace=ws,
            owner=OwnerChoices.USER.value,
            config=config,
        )

    other_org = other_org_workspace.organization
    legacy = _make_legacy_org_template(
        "legacy", organization=organization, workspace=workspace, config=config
    )
    default_ws = make("default-ws", organization, workspace)
    secondary_ws = make("secondary-ws", organization, secondary)
    removed_default = make("removed-default", organization, workspace)
    removed_secondary = make("removed-secondary", organization, secondary)
    other_live = make("other-live", other_org, other_org_workspace)
    removed_other = make("other-removed", other_org, other_org_workspace)
    for template in (removed_default, removed_secondary, removed_other):
        _soft_delete_template(template)
    ids = [
        t.id
        for t in (
            legacy,
            default_ws,
            secondary_ws,
            removed_default,
            removed_secondary,
            other_live,
            removed_other,
        )
    ]

    def ids_of(*templates):
        return {str(t.id) for t in templates}

    # Defaults: soft-deleted rows are out, legacy rows only on the default
    # workspace, even for a global-access caller.
    assert visible_eval_template_ids(ids, organization.id, workspace) == ids_of(
        legacy, default_ws
    )
    assert visible_eval_template_ids(
        ids, organization.id, secondary, has_global_workspace_access=True
    ) == ids_of(secondary_ws)

    # The legacy opt-in needs global workspace access.
    assert visible_eval_template_ids(
        ids, organization.id, secondary, include_legacy_org_level=True
    ) == ids_of(secondary_ws)
    assert visible_eval_template_ids(
        ids,
        organization.id,
        secondary,
        has_global_workspace_access=True,
        include_legacy_org_level=True,
    ) == ids_of(legacy, secondary_ws)

    # Soft-deleted templates count only inside the caller's scope.
    assert visible_eval_template_ids(
        ids, organization.id, workspace, include_deleted=True
    ) == ids_of(legacy, default_ws, removed_default)
    assert visible_eval_template_ids(
        ids,
        organization.id,
        secondary,
        has_global_workspace_access=True,
        include_deleted=True,
        include_legacy_org_level=True,
    ) == ids_of(legacy, secondary_ws, removed_secondary)

    # A workspace of another organization never opens this organization's rows.
    assert (
        visible_eval_template_ids(
            ids,
            organization.id,
            other_org_workspace,
            has_global_workspace_access=True,
            include_deleted=True,
            include_legacy_org_level=True,
        )
        == set()
    )


def test_run_grid_keeps_config_for_soft_deleted_own_template(
    auth_client, organization, workspace, grid_run
):
    """A soft-deleted template still backs the run's column: its eval_config
    and template_type stay, so the column keeps its typed filters."""
    run_test = grid_run["run_test"]
    test_execution = grid_run["test_execution"]
    call_execution = grid_run["call_execution"]

    removed_config = {"output": "Pass/Fail", "rule_prompt": "removed-tpl-prompt"}
    removed_template = _make_eval_template(
        "removed-tpl",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=removed_config,
        template_type="single",
    )
    removed_eval = SimulateEvalConfig.objects.create(
        name="Removed Template Eval", eval_template=removed_template, run_test=run_test
    )
    _soft_delete_template(removed_template)
    call_execution.eval_outputs = {
        str(removed_eval.id): _verdict("Removed Template Eval"),
    }
    call_execution.save(update_fields=["eval_outputs"])

    response = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")

    assert response.status_code == status.HTTP_200_OK
    eval_cols = _eval_columns_by_id(response.data["column_order"])
    assert eval_cols[str(removed_eval.id)]["eval_config"] == removed_config
    row = next(
        r for r in response.data["results"] if str(r["id"]) == str(call_execution.id)
    )
    assert row["eval_metrics"][str(removed_eval.id)]["template_type"] == "single"


def test_run_grid_keeps_legacy_org_template_config_on_non_default_workspace(
    auth_client, organization, workspace, user, grid_run, other_org_workspace
):
    """An Owner on a non-default workspace keeps the config of a legacy
    organization-level template; another workspace's template stays redacted
    and another organization's template stays out of the grid."""
    run_test = grid_run["run_test"]
    test_execution = grid_run["test_execution"]
    call_execution = grid_run["call_execution"]

    secondary = Workspace.no_workspace_objects.create(
        name="Secondary Grid Workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )
    for model, pk in (
        (RunTest, run_test.pk),
        (AgentDefinition, run_test.agent_definition_id),
        (SimulatorAgent, run_test.simulator_agent_id),
        (Scenarios, call_execution.scenario_id),
    ):
        model.no_workspace_objects.filter(pk=pk).update(workspace=secondary)

    legacy_config = {"output": "Pass/Fail", "rule_prompt": "legacy-org-prompt"}
    default_ws_config = {"output": "Pass/Fail", "rule_prompt": "default-ws-secret"}
    other_config = {"output": "Pass/Fail", "rule_prompt": "other-org-secret"}
    legacy_template = _make_legacy_org_template(
        "legacy-org",
        organization=organization,
        workspace=workspace,
        config=legacy_config,
    )
    default_ws_template = _make_eval_template(
        "default-ws",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=default_ws_config,
    )
    other_template = _make_eval_template(
        "other-org",
        organization=other_org_workspace.organization,
        workspace=other_org_workspace,
        owner=OwnerChoices.USER.value,
        config=other_config,
    )
    legacy_eval = SimulateEvalConfig.objects.create(
        name="Legacy Org Eval", eval_template=legacy_template, run_test=run_test
    )
    default_ws_eval = SimulateEvalConfig.objects.create(
        name="Default WS Eval", eval_template=default_ws_template, run_test=run_test
    )
    other_eval = SimulateEvalConfig.objects.create(
        name="Other Org Eval", eval_template=other_template, run_test=run_test
    )
    call_execution.eval_outputs = {
        str(legacy_eval.id): _verdict("Legacy Org Eval"),
        str(default_ws_eval.id): _verdict("Default WS Eval"),
        str(other_eval.id): _verdict("Other Org Eval"),
    }
    call_execution.save(update_fields=["eval_outputs"])

    auth_client.set_workspace(secondary)
    response = auth_client.get(f"/simulate/test-executions/{test_execution.id}/")

    assert response.status_code == status.HTTP_200_OK
    eval_cols = _eval_columns_by_id(response.data["column_order"])
    assert set(eval_cols) == {str(legacy_eval.id), str(default_ws_eval.id)}
    assert eval_cols[str(legacy_eval.id)]["eval_config"] == legacy_config
    assert eval_cols[str(default_ws_eval.id)]["eval_config"] == {}
    body = response.content.decode("utf-8")
    assert "default-ws-secret" not in body
    assert "other-org-secret" not in body
    row = next(
        r for r in response.data["results"] if str(r["id"]) == str(call_execution.id)
    )
    assert row["eval_metrics"][str(legacy_eval.id)]["template_type"] == "single"
    assert row["eval_metrics"][str(default_ws_eval.id)]["template_type"] is None
