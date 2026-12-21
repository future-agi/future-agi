from contextlib import contextmanager
from unittest import mock

import pytest
from django.shortcuts import get_object_or_404

from simulate.models import CallExecution, RunTest, Scenarios
from simulate.models.test_execution import TestExecution as SimulationTestExecution
from simulate.services.alk_simulate_ingestion import (
    HOSTED_HARNESS_RESULT_SINK,
    SDK_RESULT_SINK,
    is_sdk_owned_execution,
    with_result_sink,
)

# A legacy execution records no sink; an SDK one is re-stamped by a hosted rerun.
STARTING_SINKS = pytest.mark.parametrize(
    "starting_sink", [None, SDK_RESULT_SINK], ids=["no-sink", "sdk-sink"]
)


def _execution(organization, workspace, metadata):
    """An execution whose one call is marked for an ALK runner and was never
    queued for the platform, so /batch reads it as the SDK's unless a platform
    sink is recorded."""
    scenario = Scenarios.objects.create(
        name="Column order scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name="Column order run", organization=organization, workspace=workspace
    )
    execution = SimulationTestExecution.objects.create(
        run_test=run_test,
        status=SimulationTestExecution.ExecutionStatus.COMPLETED,
        execution_metadata=metadata,
    )
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        overall_score=4.0,
        response_time_ms=100,
        conversation_metrics_data={
            "total_tokens": 20,
            "input_tokens": 10,
            "output_tokens": 10,
            "avg_latency_ms": 100,
            "turn_count": 2,
            "csat_score": 4.0,
        },
        call_metadata={"external_runner": "alk"},
    )
    return execution


def _starting_metadata(starting_sink):
    return with_result_sink({}, starting_sink) if starting_sink else {}


def _hosted_rerun_stamp(execution_id):
    """Record the hosted harness as the sink, as a rerun does, on the row as it
    is now."""
    rows = SimulationTestExecution.all_objects.filter(pk=execution_id)
    metadata = rows.values_list("execution_metadata", flat=True).get()
    rows.update(
        execution_metadata=with_result_sink(metadata, HOSTED_HARNESS_RESULT_SINK)
    )


@contextmanager
def _rerun_stamps_after_load(execution_id):
    """Stamp the row once, after the view has loaded its copy of the execution
    and before it writes that copy back. Once only: a later stamp would hide a
    dropped one."""
    stamped = []

    def load_then_stamp(*args, **kwargs):
        loaded = get_object_or_404(*args, **kwargs)
        if not stamped:
            _hosted_rerun_stamp(execution_id)
            stamped.append(loaded.pk)
        return loaded

    with mock.patch(
        "simulate.views.run_test.get_object_or_404", side_effect=load_then_stamp
    ):
        yield stamped


@STARTING_SINKS
def test_detail_read_keeps_a_sink_stamped_after_it_loaded_the_execution(
    auth_client, organization, workspace, starting_sink
):
    # No Provider flag stored; the read derives the default order and writes nothing.
    execution = _execution(organization, workspace, _starting_metadata(starting_sink))
    assert is_sdk_owned_execution(execution)

    with _rerun_stamps_after_load(execution.id) as stamped:
        response = auth_client.get(f"/simulate/test-executions/{execution.id}/")

    assert response.status_code == 200, response.data
    assert stamped == [execution.id]
    execution.refresh_from_db()
    stored = execution.execution_metadata
    assert "Provider" not in stored
    assert response.data["column_order"]
    assert stored.get("result_sink") == HOSTED_HARNESS_RESULT_SINK
    assert not is_sdk_owned_execution(execution)


@STARTING_SINKS
def test_column_order_save_keeps_a_sink_stamped_after_it_loaded_the_execution(
    auth_client, organization, workspace, starting_sink
):
    old_order = [{"id": "status", "column_name": "Status", "visible": True}]
    metadata = _starting_metadata(starting_sink)
    metadata["column_order"] = old_order
    execution = _execution(organization, workspace, metadata)
    assert is_sdk_owned_execution(execution)
    new_order = [
        {"id": "latency", "column_name": "Latency", "visible": True},
        {"id": "status", "column_name": "Status", "visible": False},
    ]

    with _rerun_stamps_after_load(execution.id) as stamped:
        response = auth_client.put(
            f"/simulate/test-executions/{execution.id}/column-order/",
            {"column_order": new_order},
            format="json",
        )

    assert response.status_code == 200, response.data
    assert stamped == [execution.id]
    execution.refresh_from_db()
    stored = execution.execution_metadata
    assert stored["column_order"] == new_order
    assert stored.get("result_sink") == HOSTED_HARNESS_RESULT_SINK
    assert not is_sdk_owned_execution(execution)
