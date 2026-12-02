import json

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import DatasetSourceChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from simulate.models import CallExecution, RunTest, Scenarios
from simulate.models.test_execution import TestExecution as SimulationTestExecution


@pytest.fixture
def execution_with_chat_metrics(db, organization, workspace):
    scenario = Scenarios.objects.create(
        name="Grouped chat scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name="Grouped chat run",
        organization=organization,
        workspace=workspace,
    )
    execution = SimulationTestExecution.objects.create(
        run_test=run_test,
        status=SimulationTestExecution.ExecutionStatus.COMPLETED,
        execution_metadata={
            "Provider": True,
            "column_order": [{"id": "status", "column_name": "Status"}],
        },
    )
    calls = []
    for tokens, latency, csat in [(20, 100, 3.0), (40, 300, 5.0)]:
        calls.append(
            CallExecution.objects.create(
                test_execution=execution,
                scenario=scenario,
                status=CallExecution.CallStatus.COMPLETED,
                simulation_call_type=CallExecution.SimulationCallType.TEXT,
                overall_score=csat,
                response_time_ms=latency,
                conversation_metrics_data={
                    "total_tokens": tokens,
                    "input_tokens": tokens // 2,
                    "output_tokens": tokens // 2,
                    "avg_latency_ms": latency,
                    "turn_count": tokens // 10,
                    "csat_score": csat,
                },
            )
        )
    # Match timestamps because the existing ordering separates otherwise equal groups.
    CallExecution.objects.filter(id=calls[1].id).update(created_at=calls[0].created_at)
    return execution, calls


def test_grouped_execution_detail_averages_chat_metrics(
    auth_client, execution_with_chat_metrics
):
    execution, _ = execution_with_chat_metrics

    response = auth_client.get(
        f"/simulate/test-executions/{execution.id}/",
        {"row_groups": json.dumps(["status"])},
    )

    assert response.status_code == 200, response.data
    assert response.data["count"] == 1
    assert response.data["results"] == [
        {
            "status": CallExecution.CallStatus.COMPLETED,
            "count": 2,
            "avg_overall_score": 4.0,
            "avg_response_time": 200.0,
            "total_tokens": 30.0,
            "input_tokens": 15.0,
            "output_tokens": 15.0,
            "avg_latency_ms": 200.0,
            "turn_count": 3.0,
            "csat_score": 4.0,
        }
    ]


def test_execution_detail_without_grouping_keeps_call_rows(
    auth_client, execution_with_chat_metrics
):
    execution, calls = execution_with_chat_metrics

    response = auth_client.get(f"/simulate/test-executions/{execution.id}/")

    assert response.status_code == 200, response.data
    assert response.data["count"] == 2
    assert {row["id"] for row in response.data["results"]} == {
        str(call.id) for call in calls
    }


def _calls(execution, scenario, count, row_id=None):
    for _ in range(count):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            overall_score=1.0,
            response_time_ms=10,
            row_id=row_id,
        )


@pytest.fixture
def other_runs(user, organization, workspace):
    """Another run in the same workspace, and one in another organization
    whose scenario dataset holds a cell no other organization may see."""
    same_org_scenario = Scenarios.objects.create(
        name="a-other-run",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )
    same_org_run = RunTest.objects.create(
        name="Same org other run", organization=organization, workspace=workspace
    )
    _calls(
        SimulationTestExecution.objects.create(
            run_test=same_org_run,
            status=SimulationTestExecution.ExecutionStatus.COMPLETED,
        ),
        same_org_scenario,
        3,
    )

    other_org = Organization.objects.create(name="Grouping other org")
    other_workspace = Workspace.objects.create(
        name="Grouping other", organization=other_org, is_active=True, created_by=user
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Other org dataset",
        organization=other_org,
        workspace=other_workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    column = Column.objects.create(
        dataset=dataset,
        name="private",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=column, row=row, value="b-cell")
    other_scenario = Scenarios.objects.create(
        name="b-scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=other_org,
        workspace=other_workspace,
        dataset=dataset,
    )
    other_run = RunTest.objects.create(
        name="Other org run", organization=other_org, workspace=other_workspace
    )
    _calls(
        SimulationTestExecution.objects.create(
            run_test=other_run,
            status=SimulationTestExecution.ExecutionStatus.COMPLETED,
        ),
        other_scenario,
        5,
        row_id=row.id,
    )
    return other_scenario, column, row


def _grouped(auth_client, execution, group, **params):
    response = auth_client.get(
        f"/simulate/test-executions/{execution.id}/",
        {"row_groups": json.dumps([group]), **params},
    )
    assert response.status_code == 200, response.data
    return response.data["results"]


def test_dataset_grouping_counts_only_this_runs_calls(
    auth_client, execution_with_chat_metrics, other_runs
):
    execution, _ = execution_with_chat_metrics
    results = _grouped(auth_client, execution, "scenario_dataset")
    assert sum(row["count"] for row in results) == 2


def test_dataset_grouping_shows_only_this_runs_scenario_names(
    auth_client, execution_with_chat_metrics, other_runs
):
    execution, _ = execution_with_chat_metrics
    response = auth_client.put(
        f"/simulate/test-executions/{execution.id}/column-order/",
        {
            "column_order": [
                {"id": "scenario", "column_name": "Scenario", "visible": True}
            ]
        },
        format="json",
    )
    assert response.status_code == 200, response.data

    results = _grouped(auth_client, execution, "scenario_dataset")
    names = {row.get("scenario__name") for row in results}
    assert names == {"Grouped chat scenario"}


def test_dataset_grouping_reads_no_cell_of_another_organizations_dataset(
    auth_client, execution_with_chat_metrics, other_runs
):
    execution, calls = execution_with_chat_metrics
    other_scenario, column, row = other_runs
    # Even a call of this run that names the other organization's row reads
    # nothing from that organization's dataset.
    CallExecution.objects.filter(id=calls[0].id).update(row_id=row.id)
    results = _grouped(
        auth_client, execution, f"scenario_{other_scenario.id}_dataset_{column.id}"
    )
    assert sum(row["count"] for row in results) == 2
    assert "b-cell" not in json.dumps(results, default=str)


def test_dataset_grouping_follows_the_search(
    auth_client, execution_with_chat_metrics, other_runs
):
    execution, calls = execution_with_chat_metrics
    CallExecution.objects.filter(id=calls[0].id).update(phone_number="+15550100")
    results = _grouped(auth_client, execution, "scenario_dataset", search="5550100")
    assert sum(row["count"] for row in results) == 1


def test_dataset_grouping_with_a_filter_that_matches_nothing_is_empty(
    auth_client, execution_with_chat_metrics, other_runs
):
    execution, _ = execution_with_chat_metrics
    nothing = [
        {
            "column_id": "call_execution_id",
            "filter_config": {
                "filter_type": "categorical",
                "filter_op": "in",
                "filter_value": [],
            },
        }
    ]
    results = _grouped(
        auth_client, execution, "scenario_dataset", filters=json.dumps(nothing)
    )
    assert results == []
