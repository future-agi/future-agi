"""The ALK result endpoint rejects a call_metadata that is not a JSON object."""

import importlib
from unittest.mock import patch

import pytest

from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    RunTest,
    Scenarios,
    SimulatorAgent,
)
from simulate.models.test_execution import CallExecution

ALK_BASE = "/simulate/api/alk-simulate"


@pytest.fixture(autouse=True)
def _patch_side_effects():
    """No-op the async dispatch and websocket so the service runs inline."""
    importlib.import_module("simulate.services.alk_simulate_ingestion")
    with (
        patch("simulate.services.alk_simulate_ingestion.notify_simulation_update"),
        patch(
            "simulate.services.test_executor._run_simulate_evaluations_task.apply_async"
        ),
        patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"),
        patch("simulate.tasks.alk_sim.calculate_alk_voice_csat_score.apply_async"),
    ):
        yield


@pytest.fixture
def text_call_id(auth_client, db, organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="Metadata Chat Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="",
        inbound=True,
        description="Chat agent under test",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator = SimulatorAgent.objects.create(
        name="Metadata Simulator",
        prompt="You are a customer.",
        voice_provider="livekit",
        voice_name="alk-simulator",
        model="gpt-4o",
        initial_message="Hi!",
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name="Metadata Scenario",
        description="Scenario for call_metadata validation",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        simulator_agent=simulator,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name="Metadata Run Test",
        description="Run for call_metadata validation",
        agent_definition=agent,
        simulator_agent=simulator,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)

    start = auth_client.post(
        f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/", {}, format="json"
    )
    assert start.status_code == 200, start.content
    test_execution_id = start.json()["result"]["test_execution_id"]
    batch = auth_client.post(
        f"{ALK_BASE}/test-executions/{test_execution_id}/batch/", {}, format="json"
    )
    assert batch.status_code == 200, batch.content
    return batch.json()["result"]["call_execution_ids"][0]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestResultCallMetadataValidation:
    @pytest.mark.parametrize("bad_value", [["x"], "x", 5, [], ""])
    def test_non_object_call_metadata_is_a_400(
        self, auth_client, text_call_id, bad_value
    ):
        before = CallExecution.objects.get(id=text_call_id)
        status_before = before.status
        metadata_before = dict(before.call_metadata or {})

        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{text_call_id}/result/",
            {"status": "completed", "call_metadata": bad_value},
            format="json",
        )

        assert resp.status_code == 400, resp.content
        assert "call_metadata" in resp.content.decode()
        after = CallExecution.objects.get(id=text_call_id)
        assert after.status == status_before
        assert (after.call_metadata or {}) == metadata_before

    def test_object_call_metadata_is_still_accepted(self, auth_client, text_call_id):
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{text_call_id}/result/",
            {"status": "completed", "call_metadata": {"run": "run-1"}},
            format="json",
        )

        assert resp.status_code == 200, resp.content
        call = CallExecution.objects.get(id=text_call_id)
        assert call.call_metadata["run"] == "run-1"
