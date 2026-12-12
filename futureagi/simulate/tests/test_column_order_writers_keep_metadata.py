"""All TestExecution column_order writers merge into the locked row so sibling
execution_metadata keys (such as result_sink, Provider, and run_budget) survive."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    CallExecution,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.models.agent_version import AgentVersion
from simulate.services import run_regrade
from simulate.services.alk_simulate_ingestion import (
    HOSTED_HARNESS_RESULT_SINK,
    SDK_RESULT_SINK,
    is_sdk_owned_execution,
    with_result_sink,
)
from simulate.services.execution_metadata import (
    append_tool_columns_to_execution_metadata,
)
from simulate.services.regrade_snapshot import GRADING_SNAPSHOT_KEY
from simulate.services.run_regrade import RegradeDispatchFailed, regrade_run_evals
from simulate.services.test_executor import TestExecutor
from tfc.constants.api_calls import APICallStatusChoices

STARTING_SINKS = pytest.mark.parametrize(
    "starting_sink", [None, SDK_RESULT_SINK], ids=["no-sink", "sdk-sink"]
)


def _starting_metadata(starting_sink, *, column_order=None):
    metadata = with_result_sink({}, starting_sink) if starting_sink else {}
    if column_order is not None:
        metadata["column_order"] = column_order
    return metadata


def _stamp_sibling_metadata(execution_id, *, extra_column=None):
    """Stamp hosted result_sink and other sibling keys directly onto the DB row
    after a caller has already loaded a stale TestExecution instance."""
    rows = TestExecution.all_objects.filter(pk=execution_id)
    stored = rows.values_list("execution_metadata", flat=True).get()
    metadata = dict(stored) if isinstance(stored, dict) else {}
    metadata = with_result_sink(metadata, HOSTED_HARNESS_RESULT_SINK)
    metadata["Provider"] = True
    metadata["run_budget"] = {"eval_cost_usd": "0.1500"}
    if extra_column is not None:
        order = list(metadata.get("column_order") or [])
        order.append(extra_column)
        metadata["column_order"] = order
    rows.update(execution_metadata=metadata)


def _make_text_run(
    organization, workspace, *, metadata, enable_tool_evaluation=True, call_kwargs=None
):
    agent_definition = AgentDefinition.objects.create(
        agent_name="Column Merge Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="+15551230001",
        inbound=True,
        description="Test agent for column_order metadata merge",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    agent_version = AgentVersion.objects.create(
        agent_definition=agent_definition,
        organization=organization,
        workspace=workspace,
        version_number=1,
        version_name="v1",
        configuration_snapshot={"description": "Test agent"},
    )
    scenario = Scenarios.objects.create(
        name="Column merge scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
    )
    run_test = RunTest.objects.create(
        name="Column merge run",
        agent_definition=agent_definition,
        enable_tool_evaluation=enable_tool_evaluation,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    execution = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent_definition,
        agent_version=agent_version,
        status=TestExecution.ExecutionStatus.COMPLETED,
        execution_metadata=metadata,
    )
    defaults = {
        "test_execution": execution,
        "scenario": scenario,
        "status": CallExecution.CallStatus.COMPLETED,
        "simulation_call_type": CallExecution.SimulationCallType.TEXT,
        "call_metadata": {"external_runner": "alk"},
    }
    if call_kwargs:
        defaults.update(call_kwargs)
    call_execution = CallExecution.objects.create(**defaults)
    return run_test, execution, call_execution


def _make_eval_config(organization, run_test, *, name="Politeness"):
    template = EvalTemplate.objects.create(
        name=f"tpl_{uuid.uuid4().hex[:8]}",
        config={"required_keys": ["output"], "output": "Pass/Fail"},
        organization=organization,
    )
    return SimulateEvalConfig.objects.create(
        name=name,
        eval_template=template,
        run_test=run_test,
        config={},
        mapping={"output": "transcript"},
    )


@pytest.mark.django_db
@STARTING_SINKS
def test_aggregate_tool_columns_keeps_sibling_metadata_and_non_tool_columns(
    organization, workspace, starting_sink
):
    status_col = {"id": "status", "column_name": "Status", "visible": True}
    stale_tool_col = {
        "id": str(uuid.uuid4()),
        "column_name": "old_tool #1",
        "visible": True,
        "type": "tool_evaluation",
    }
    canonical_id = str(uuid.uuid4())
    canonical_tool_col = {
        "id": canonical_id,
        "column_name": "lookup_order #1",
        "visible": True,
        "type": "tool_evaluation",
    }
    concurrent_eval_col = {
        "id": str(uuid.uuid4()),
        "column_name": "Politeness",
        "visible": True,
        "type": "evaluation",
    }
    _, execution, _ = _make_text_run(
        organization,
        workspace,
        metadata=_starting_metadata(
            starting_sink, column_order=[status_col, stale_tool_col]
        ),
        call_kwargs={
            "evaluation_data": {"tool_column_order": [canonical_tool_col]},
            "tool_outputs": {canonical_id: {"status": "completed", "value": True}},
        },
    )
    assert is_sdk_owned_execution(execution)

    # Concurrent stamp lands after execution is already loaded in memory.
    _stamp_sibling_metadata(execution.id, extra_column=concurrent_eval_col)

    executor = TestExecutor(initialize_voice_service=False)
    executor._aggregate_tool_columns_to_test_execution(execution)

    execution.refresh_from_db()
    stored = execution.execution_metadata
    assert stored["result_sink"] == HOSTED_HARNESS_RESULT_SINK
    assert stored["Provider"] is True
    assert stored["run_budget"] == {"eval_cost_usd": "0.1500"}
    assert not is_sdk_owned_execution(execution)
    assert [col["column_name"] for col in stored["column_order"]] == [
        "Status",
        "Politeness",
        "lookup_order #1",
    ]


@pytest.mark.django_db
@STARTING_SINKS
def test_executor_tool_eval_keeps_sibling_metadata_and_concurrent_columns(
    organization, workspace, starting_sink
):
    status_col = {"id": "status", "column_name": "Status", "visible": True}
    concurrent_tool_col = {
        "id": str(uuid.uuid4()),
        "column_name": "other_tool #1",
        "visible": True,
        "type": "tool_evaluation",
    }
    _, execution, call_execution = _make_text_run(
        organization,
        workspace,
        metadata=_starting_metadata(starting_sink, column_order=[status_col]),
    )
    assert is_sdk_owned_execution(execution)

    # Concurrent stamp and another worker's tool column land after load.
    _stamp_sibling_metadata(execution.id, extra_column=concurrent_tool_col)

    class _FakeJudge:
        def __init__(self):
            self.llm = SimpleNamespace(model_name="synthetic-judge", cost={})

        def _get_chat_data_from_database(self, _call):
            return {"conversation_context": [], "messages": []}

        def _extract_tool_calls(self, _call_data):
            return [{"tool_name": "lookup_order", "tool_call_id": "tc-1"}]

        def _evaluate_single_tool_call(self, **_kwargs):
            return {"result": True, "summary": "ok"}

    logged_call = SimpleNamespace(status=APICallStatusChoices.PROCESSING.value)
    with (
        patch("simulate.services.test_executor.ToolEvalAgent", _FakeJudge),
        patch(
            "simulate.services.test_executor.log_and_deduct_cost_for_api_request",
            return_value=logged_call,
        ),
        patch("simulate.services.scoring_status.mark_eval_progress"),
    ):
        executor = TestExecutor(initialize_voice_service=False)
        executor._run_tool_evaluation(call_execution, execution)

    execution.refresh_from_db()
    stored = execution.execution_metadata
    assert stored["result_sink"] == HOSTED_HARNESS_RESULT_SINK
    assert stored["Provider"] is True
    assert stored["run_budget"] == {"eval_cost_usd": "0.1500"}
    assert not is_sdk_owned_execution(execution)
    assert [col["column_name"] for col in stored["column_order"]] == [
        "Status",
        "other_tool #1",
        "lookup_order #1",
    ]


@pytest.mark.django_db
@pytest.mark.requires_ee
@STARTING_SINKS
def test_xl_standalone_tool_eval_keeps_sibling_metadata_and_concurrent_columns(
    organization, workspace, starting_sink
):
    from simulate.temporal.activities import xl

    status_col = {"id": "status", "column_name": "Status", "visible": True}
    concurrent_tool_col = {
        "id": str(uuid.uuid4()),
        "column_name": "other_tool #1",
        "visible": True,
        "type": "tool_evaluation",
    }
    _, execution, call_execution = _make_text_run(
        organization,
        workspace,
        metadata=_starting_metadata(starting_sink, column_order=[status_col]),
    )
    assert is_sdk_owned_execution(execution)

    # Concurrent stamp and another worker's tool column land after load.
    _stamp_sibling_metadata(execution.id, extra_column=concurrent_tool_col)

    logged_call = SimpleNamespace(status=APICallStatusChoices.PROCESSING.value)
    with (
        patch("ee.agenthub.tool_eval_agent.tool_eval_agent.ToolEvalAgent") as judge,
        patch("ee.agenthub.tool_eval_agent.adapters.ChatToolCallAdapter"),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch(
            "ee.usage.utils.usage_entries.log_and_deduct_cost_for_api_request",
            return_value=logged_call,
        ),
        patch("ee.usage.services.emitter.emit"),
    ):
        agent = judge.return_value
        agent.llm = SimpleNamespace(model_name="synthetic-judge", cost={})
        agent.evaluate_tool_calls.return_value = {
            "tool_calls_data": [{"tool_name": "lookup_order", "tool_call_id": "tc-1"}],
            "conversation_context": [],
        }
        agent._evaluate_single_tool_call.return_value = {
            "result": True,
            "summary": "ok",
        }
        xl._run_tool_evaluation_standalone(call_execution, execution)

    execution.refresh_from_db()
    stored = execution.execution_metadata
    assert stored["result_sink"] == HOSTED_HARNESS_RESULT_SINK
    assert stored["Provider"] is True
    assert stored["run_budget"] == {"eval_cost_usd": "0.1500"}
    assert not is_sdk_owned_execution(execution)
    assert [col["column_name"] for col in stored["column_order"]] == [
        "Status",
        "other_tool #1",
        "lookup_order #1",
    ]


@pytest.mark.django_db
def test_regrade_run_evals_locks_row_and_keeps_sibling_metadata(
    organization, workspace
):
    metadata = {
        "result_sink": HOSTED_HARNESS_RESULT_SINK,
        "Provider": True,
        "selected_scenario_keys": ["s1"],
        "run_budget": {"eval_cost_usd": "0.1000"},
        "eval_dispatch_failed": "stale failure",
        "column_order": [{"id": "status", "columnName": "Status", "visible": True}],
    }
    run_test, execution, _ = _make_text_run(
        organization, workspace, metadata=metadata, enable_tool_evaluation=False
    )
    eval_cfg = _make_eval_config(organization, run_test, name="Politeness")

    with (
        patch.object(
            TestExecution.all_objects,
            "select_for_update",
            wraps=TestExecution.all_objects.select_for_update,
        ) as lock_spy,
        patch.object(
            run_regrade.run_new_evals_on_call_executions_task,
            "apply_async",
            return_value=SimpleNamespace(id="task-1"),
        ) as dispatch_mock,
    ):
        queued = regrade_run_evals(
            run_test,
            [str(execution.id)],
            {str(execution.id): TestExecution.ExecutionStatus.COMPLETED},
            [eval_cfg.id],
            harness_run=False,
        )

    assert queued == 1
    dispatch_mock.assert_called_once()
    lock_spy.assert_called()
    execution.refresh_from_db()
    stored = execution.execution_metadata
    assert stored["result_sink"] == HOSTED_HARNESS_RESULT_SINK
    assert stored["Provider"] is True
    assert stored["selected_scenario_keys"] == ["s1"]
    assert stored["run_budget"] == {"eval_cost_usd": "0.1000"}
    assert "eval_dispatch_failed" not in stored
    assert GRADING_SNAPSHOT_KEY in stored
    assert [col["column_name"] for col in stored["column_order"]] == [
        "Status",
        "Politeness",
    ]


@pytest.mark.django_db
def test_regrade_dispatch_failure_locks_row_and_keeps_concurrent_metadata(
    organization, workspace
):
    status_col = {"id": "status", "column_name": "Status", "visible": True}
    run_test, execution, _ = _make_text_run(
        organization,
        workspace,
        metadata={"Provider": True, "column_order": [status_col]},
        enable_tool_evaluation=False,
    )
    eval_cfg = _make_eval_config(organization, run_test, name="Politeness")

    def stamp_then_fail(*_args, **_kwargs):
        _stamp_sibling_metadata(execution.id)
        raise RuntimeError("broker down")

    with (
        patch.object(
            TestExecution.all_objects,
            "select_for_update",
            wraps=TestExecution.all_objects.select_for_update,
        ) as lock_spy,
        patch.object(
            run_regrade.run_new_evals_on_call_executions_task,
            "apply_async",
            side_effect=stamp_then_fail,
        ),
    ):
        with pytest.raises(RegradeDispatchFailed) as exc_info:
            regrade_run_evals(
                run_test,
                [str(execution.id)],
                {str(execution.id): TestExecution.ExecutionStatus.COMPLETED},
                [eval_cfg.id],
                harness_run=False,
            )

    assert isinstance(exc_info.value.__cause__, RuntimeError)
    assert str(exc_info.value.__cause__) == "broker down"
    # Locked on both the initial batch update and the dispatch-failure rollback.
    assert lock_spy.call_count == 2
    execution.refresh_from_db()
    stored = execution.execution_metadata
    assert execution.status == TestExecution.ExecutionStatus.COMPLETED
    assert stored["result_sink"] == HOSTED_HARNESS_RESULT_SINK
    assert stored["Provider"] is True
    assert stored["run_budget"] == {"eval_cost_usd": "0.1500"}
    assert stored["eval_dispatch_failed"] == "broker down"


@pytest.mark.django_db
def test_append_tool_columns_deduplicates_by_name_and_keeps_sibling_metadata(
    organization, workspace
):
    first_col = {
        "id": str(uuid.uuid4()),
        "columnName": "lookup_order #1",
        "visible": True,
        "type": "tool_evaluation",
    }
    _, execution, _ = _make_text_run(
        organization, workspace, metadata={"column_order": [first_col]}
    )
    duplicate_col = {
        "id": str(uuid.uuid4()),
        "column_name": "lookup_order #1",
        "visible": True,
        "type": "tool_evaluation",
    }
    second_col = {
        "id": str(uuid.uuid4()),
        "column_name": "send_email #1",
        "visible": True,
        "type": "tool_evaluation",
    }

    _stamp_sibling_metadata(execution.id)
    append_tool_columns_to_execution_metadata(execution, [duplicate_col, second_col])

    execution.refresh_from_db()
    stored = execution.execution_metadata
    assert stored["result_sink"] == HOSTED_HARNESS_RESULT_SINK
    assert stored["Provider"] is True
    assert [
        col.get("column_name") or col.get("columnName")
        for col in stored["column_order"]
    ] == ["lookup_order #1", "send_email #1"]
    assert stored["column_order"][0]["id"] == first_col["id"]
