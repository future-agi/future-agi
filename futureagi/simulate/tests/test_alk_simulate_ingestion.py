"""Integration tests for the ALK sim ingestion surface.

Covers the full external-runner flow end to end against the real DB:
  start test execution -> batch call executions -> ingest result
plus recording upload and the backend-owned derivations (conversation
metrics, duration backfill, token usage, CSAT preservation).

External side effects are patched at the service boundary: Temporal
dispatch (evals / CSAT / monitor), the websocket notification, and the
object-storage upload. Everything else — metric computation, DB writes,
the API envelope — runs for real.
"""

import importlib
import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.models.choices import StatusType
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    SimulatorAgent,
)
from simulate.models.test_execution import (
    CallExecution,
    CallTranscript,
)
from simulate.models.test_execution import TestExecution as SimTestExecution

ALK_BASE = "/simulate/api/alk-simulate"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="ALK Ingestion Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12813716796",
        inbound=True,
        description="Agent under test for ALK ingestion",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="ALK Simulator",
        prompt="You are a customer.",
        voice_provider="livekit",
        voice_name="alk-simulator",
        model="gpt-4o",
        initial_message="Hi!",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def scenario(db, organization, workspace, agent_definition, simulator_agent):
    return Scenarios.objects.create(
        name="ALK Ingestion Scenario",
        description="Scenario for ALK ingestion tests",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, scenario, simulator_agent):
    rt = RunTest.objects.create(
        name="ALK Ingestion Run Test",
        description="Run for ALK ingestion tests",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.fixture(autouse=True)
def _patch_side_effects():
    """No-op the async dispatch + websocket so the service runs inline."""
    # The string targets below are attribute paths; make sure the module is
    # imported even when a -k selection runs only tests that never import it.
    importlib.import_module("simulate.services.alk_simulate_ingestion")
    targets = (
        "simulate.services.alk_simulate_ingestion.notify_simulation_update",
        "simulate.services.test_executor._run_simulate_evaluations_task.apply_async",
    )
    with patch(targets[0]), patch(targets[1]):
        with (
            patch(
                "simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"
            ),
            patch("simulate.tasks.alk_sim.calculate_alk_voice_csat_score.apply_async"),
        ):
            yield


def _transcript_payload():
    """A short two-turn transcript with real speech offsets (ms)."""
    return [
        {
            "speaker_role": "user",
            "content": "Hi, my package is late. Can you check the status?",
            "start_time_ms": 0,
            "end_time_ms": 5000,
        },
        {
            "speaker_role": "assistant",
            "content": "Of course, let me look that up for you right away.",
            "start_time_ms": 6000,
            "end_time_ms": 11000,
        },
        {
            "speaker_role": "user",
            "content": "Thank you, I appreciate it.",
            "start_time_ms": 12000,
            "end_time_ms": 15000,
        },
    ]


def _start_and_batch(auth_client, run_test, **start_body):
    """Helper: start a test execution and allocate its call executions."""
    start = auth_client.post(
        f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
        start_body,
        format="json",
    )
    assert start.status_code == 200, start.content
    test_execution_id = start.json()["result"]["test_execution_id"]

    batch = auth_client.post(
        f"{ALK_BASE}/test-executions/{test_execution_id}/batch/",
        {},
        format="json",
    )
    assert batch.status_code == 200, batch.content
    call_ids = batch.json()["result"]["call_execution_ids"]
    return test_execution_id, call_ids


def _start_paged_run(auth_client, run_test):
    """Start an SDK run with two scenarios; returns its id and a function that
    asks for the next one-call page."""
    second_scenario = Scenarios.objects.create(
        name="Second ALK Chat Scenario",
        description="Second page of an SDK run",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=run_test.organization,
        workspace=run_test.workspace,
        agent_definition=run_test.agent_definition,
        simulator_agent=run_test.simulator_agent,
        status=StatusType.COMPLETED.value,
    )
    run_test.scenarios.add(second_scenario)
    start = auth_client.post(
        f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
        {},
        format="json",
    )
    assert start.status_code == 200, start.content
    test_execution_id = start.json()["result"]["test_execution_id"]

    def _next_page():
        resp = auth_client.post(
            f"{ALK_BASE}/test-executions/{test_execution_id}/batch/",
            {"count": 1},
            format="json",
        )
        assert resp.status_code == 200, resp.content
        (call_id,) = resp.json()["result"]["call_execution_ids"]
        return call_id

    return test_execution_id, _next_page


# ---------------------------------------------------------------------------
# provision (SDK-first RunTest + scenario-of-record)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestProvisionRunTest:
    """Stand up a chat RunTest + scenario-of-record from SDK personas (no async
    generation), then confirm it feeds the normal ingestion flow."""

    def _provision(self, auth_client, **body):
        return auth_client.post(f"{ALK_BASE}/run-tests/provision/", body, format="json")

    def test_provision_creates_text_agent_scenario_and_run_test(self, auth_client):
        resp = self._provision(
            auth_client,
            name="sdk-e2e",
            personas=[
                {
                    "name": "Sam",
                    "scenario_name": "Resolve a late refund",
                    "situation": "refund please",
                    "outcome": "refunded",
                }
            ],
        )
        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        assert len(result["scenario_ids"]) == 1

        run_test = RunTest.objects.get(id=result["run_test_id"])
        assert (
            run_test.agent_definition.agent_type
            == AgentDefinition.AgentTypeChoices.TEXT
        )
        assert run_test.scenarios.count() == 1
        scenario = Scenarios.objects.get(id=result["scenario_ids"][0])
        assert scenario.name == "Resolve a late refund"
        assert not scenario.name.startswith(run_test.name)
        assert scenario.status == StatusType.COMPLETED.value
        assert scenario.metadata["persona"]["name"] == "Sam"

        # A real persona dataset backs the scenario so it renders with a row
        # and the {{persona}}/{{situation}} placeholders resolve.
        from model_hub.models.develop_dataset import Cell, Row

        assert scenario.dataset_id is not None
        rows = Row.objects.filter(dataset=scenario.dataset)
        assert rows.count() == 1
        cell_values = {
            c.column.name: c.value
            for c in Cell.objects.filter(row=rows.first()).select_related("column")
        }
        assert cell_values["situation"] == "refund please"
        assert cell_values["outcome"] == "refunded"
        assert json.loads(cell_values["persona"])["name"] == "Sam"

    def test_provision_groups_personas_as_rows_in_one_dataset(self, auth_client):
        resp = self._provision(
            auth_client,
            name="refund-suite",
            personas=[
                {
                    "name": "Sam",
                    "scenario_name": "Late refund",
                    "situation": "My refund is late",
                    "outcome": "Explain the status",
                },
                {
                    "name": "Avery",
                    "scenario_name": "Duplicate charge",
                    "situation": "I was charged twice",
                    "outcome": "Reverse the duplicate",
                },
            ],
        )
        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        assert len(result["scenario_ids"]) == 1

        run_test = RunTest.objects.get(id=result["run_test_id"])
        scenario = run_test.scenarios.get()
        assert scenario.name == "refund-suite"
        assert scenario.metadata["origin"] == "alk_sdk_ingestion_grouped"
        assert scenario.metadata["persona_count"] == 2

        from model_hub.models.develop_dataset import Cell, Dataset, Row

        assert Dataset.objects.filter(id=scenario.dataset_id).count() == 1
        rows = list(Row.objects.filter(dataset=scenario.dataset).order_by("order"))
        assert len(rows) == 2
        situations = [
            Cell.objects.get(row=row, column__name="situation").value for row in rows
        ]
        assert situations == ["My refund is late", "I was charged twice"]

        _test_execution_id, call_ids = _start_and_batch(auth_client, run_test)
        assert len(call_ids) == 2
        assert set(
            CallExecution.objects.filter(id__in=call_ids).values_list(
                "row_id", flat=True
            )
        ) == {row.id for row in rows}

    def test_grouped_saved_run_batches_only_selected_rows_in_runner_order(
        self, auth_client
    ):
        # Display names differ from runner keys, and the same persona plays every case.
        resp = self._provision(
            auth_client,
            name="refund-suite",
            personas=[
                {"name": "Sam", "scenario_name": f"Refund {case}"} for case in "ABC"
            ],
        )
        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        run_test = RunTest.objects.get(id=result["run_test_id"])
        scenario = run_test.scenarios.get()
        rows = list(scenario.dataset.row_set.order_by("order"))
        selectors = [
            {"scenario_key": f"case-{case}", "persona_name": "Sam"} for case in "ABC"
        ]
        first_id, first_calls = _start_and_batch(
            auth_client,
            run_test,
            scenario_ids=result["scenario_ids"],
            scenario_selectors=selectors,
        )
        assert [CallExecution.objects.get(id=cid).row_id for cid in first_calls] == [
            row.id for row in rows
        ]

        rerun_id, call_ids = _start_and_batch(
            auth_client, run_test, scenario_selectors=[selectors[2], selectors[0]]
        )
        assert rerun_id != first_id
        rerun = run_test.executions.get(id=rerun_id)
        assert rerun.scenario_ids == [str(scenario.id)]
        calls = [rerun.calls.get(id=cid) for cid in call_ids]
        assert [call.row_id for call in calls] == [rows[2].id, rows[0].id]
        assert len({call.call_metadata["harness_execution_key"] for call in calls}) == 2
        assert all(call.call_metadata["harness_trial_index"] == 1 for call in calls)

    def test_grouped_run_without_saved_keys_matches_row_name_or_persona(
        self, auth_client
    ):
        resp = self._provision(
            auth_client,
            name="refund-suite",
            personas=[
                {"scenario_name": "case-a", "persona": {"name": "Sam"}},
                {"scenario_name": "Late refund", "persona": {"name": "Avery"}},
            ],
        )
        assert resp.status_code == 200, resp.content
        run_test = RunTest.objects.get(id=resp.json()["result"]["run_test_id"])
        rows = list(run_test.scenarios.get().dataset.row_set.order_by("order"))
        _, call_ids = _start_and_batch(
            auth_client,
            run_test,
            scenario_selectors=[
                {"scenario_key": "case-b", "persona_name": "Avery"},
                {"scenario_key": "case-a"},
            ],
        )
        assert [CallExecution.objects.get(id=cid).row_id for cid in call_ids] == [
            rows[1].id,
            rows[0].id,
        ]

    @pytest.mark.parametrize(
        "selectors",
        [
            [{"scenario_key": "missing"}],
            [{"persona_name": "Sam"}],
            [{"scenario_key": "case-a"}, {"scenario_key": "case-a"}],
            [{"scenario_key": "refund", "persona_name": "Avery"}],
        ],
    )
    def test_grouped_run_rejects_missing_ambiguous_or_repeated_rows(
        self, auth_client, selectors
    ):
        resp = self._provision(
            auth_client,
            name="refund-suite",
            personas=[
                {"scenario_name": "case-a", "name": "Sam"},
                {"scenario_name": "case-b", "name": "Sam"},
                {"scenario_name": "Refund", "name": "Avery"},
                {"scenario_name": "refund", "name": "Lee"},
            ],
        )
        assert resp.status_code == 200, resp.content
        run_test = RunTest.objects.get(id=resp.json()["result"]["run_test_id"])
        start = auth_client.post(
            f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
            {"scenario_selectors": selectors},
            format="json",
        )
        assert start.status_code == 400, start.content
        assert not run_test.executions.exists()

    @pytest.mark.parametrize("rerun", [False, True])
    def test_grouped_batch_rejects_a_row_deleted_after_start(self, auth_client, rerun):
        resp = self._provision(
            auth_client,
            name="refund-suite",
            personas=[{"name": "Sam"}, {"name": "Avery"}],
        )
        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        run_test = RunTest.objects.get(id=result["run_test_id"])
        body = {
            "scenario_ids": result["scenario_ids"],
            "scenario_selectors": [
                {"scenario_key": "case-a"},
                {"scenario_key": "case-b"},
            ],
        }
        if rerun:
            _start_and_batch(auth_client, run_test, **body)
            del body["scenario_ids"]

        start = auth_client.post(
            f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/", body, format="json"
        )
        assert start.status_code == 200, start.content
        execution_id = start.json()["result"]["test_execution_id"]
        run_test.scenarios.get().dataset.row_set.get(order=0).delete()

        batch = auth_client.post(
            f"{ALK_BASE}/test-executions/{execution_id}/batch/", {}, format="json"
        )
        assert batch.status_code == 400, batch.content
        assert not run_test.executions.get(id=execution_id).calls.exists()

    def test_grouped_hosted_rerun_takes_back_its_calls_in_the_job_case_order(
        self, auth_client
    ):
        from django.test import override_settings

        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_call_execution_batch,
        )
        from simulate.services.hosted_runner import build_start_runner_job

        resp = self._provision(
            auth_client,
            name="refund-suite",
            personas=[{"name": f"Customer {case}"} for case in "ABC"],
        )
        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        run_test = RunTest.objects.get(id=result["run_test_id"])
        selectors = [{"scenario_key": f"case-{case}"} for case in "abc"]
        _start_and_batch(
            auth_client,
            run_test,
            scenario_ids=result["scenario_ids"],
            scenario_selectors=selectors,
        )
        execution_id, call_ids = _start_and_batch(
            auth_client, run_test, scenario_selectors=[selectors[2], selectors[0]]
        )
        execution = SimTestExecution.objects.get(id=execution_id)
        calls = [CallExecution.objects.get(id=cid) for cid in call_ids]
        for call in calls:
            call.status = CallExecution.CallStatus.COMPLETED
            call.save(update_fields=["status"])

        dispatched = _hosted_rerun(execution, calls)
        with override_settings(
            ALK_RUNNER_DEFAULT_CHAT_TARGET="my_module:reply",
            ALK_RUNNER_API_URL="http://localhost:8000",
        ):
            job = build_start_runner_job(
                test_execution_id=execution_id,
                run_test_id=str(run_test.id),
                scenario_ids=dispatched["scenario_ids"],
                mode="chat",
                call_execution_ids=dispatched["call_execution_ids"],
            )
        batch = create_alk_sim_call_execution_batch(execution)

        # The runner's batch takes back the reset calls rather than adding new
        # ones, and its cases name their rows in the same positions.
        assert batch.call_execution_ids == call_ids
        assert execution.calls.count() == 2
        cases = job["spec"]["scenario"]["dataset"]
        assert [case["persona"]["name"] for case in cases] == [
            "Customer C",
            "Customer A",
        ]

    @pytest.mark.parametrize(
        "personas",
        [
            [{"name": "Sam", "scenario_name": f"case-{case}"} for case in "ab"],
            [
                {"name": "Sam", "scenario_name": "Late refund"},
                {"name": "Avery", "scenario_name": "Duplicate charge"},
            ],
        ],
        ids=["by-name", "by-persona"],
    )
    def test_grouped_start_binds_no_selector_to_another_row(
        self, auth_client, personas
    ):
        resp = self._provision(auth_client, name="refund-suite", personas=personas)
        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        run_test = RunTest.objects.get(id=result["run_test_id"])
        rows = list(run_test.scenarios.get().dataset.row_set.order_by("order"))
        selectors = [
            {"scenario_key": f"case-{case}", "persona_name": persona["name"]}
            for case, persona in zip("ab", personas, strict=True)
        ]
        # The selectors arrive in the reverse of the provisioned order.
        first_id, first_calls = _start_and_batch(
            auth_client,
            run_test,
            scenario_ids=result["scenario_ids"],
            scenario_selectors=selectors[::-1],
        )
        assert [CallExecution.objects.get(id=cid).row_id for cid in first_calls] == [
            rows[1].id,
            rows[0].id,
        ]
        first = run_test.executions.get(id=first_id)
        assert "alk_grouped_binding" not in first.execution_metadata

        _, (call_id,) = _start_and_batch(
            auth_client, run_test, scenario_selectors=[selectors[0]]
        )
        assert CallExecution.objects.get(id=call_id).row_id == rows[0].id

    def test_grouped_binding_survives_deleting_the_first_execution(self, auth_client):
        resp = self._provision(
            auth_client,
            name="refund-suite",
            personas=[
                {"name": "Sam", "scenario_name": "Shared"},
                {"name": "Sam", "scenario_name": "Shared"},
            ],
        )
        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        run_test = RunTest.objects.get(id=result["run_test_id"])
        rows = list(run_test.scenarios.get().dataset.row_set.order_by("order"))
        selectors = [
            {"scenario_key": "folder-alpha", "persona_name": "Sam"},
            {"scenario_key": "folder-beta", "persona_name": "Sam"},
        ]

        first_id, _ = _start_and_batch(
            auth_client,
            run_test,
            scenario_ids=result["scenario_ids"],
            scenario_selectors=selectors,
        )
        first = SimTestExecution.objects.get(id=first_id)
        assert first.execution_metadata.get("alk_grouped_binding") is True
        first.deleted = True
        first.save(update_fields=["deleted"])

        _, (call_id,) = _start_and_batch(
            auth_client, run_test, scenario_selectors=[selectors[1]]
        )
        assert CallExecution.objects.get(id=call_id).row_id == rows[1].id

    def test_grouped_opaque_folder_keys_sharing_persona_distinguished_after_reorder(
        self, auth_client
    ):
        resp = self._provision(
            auth_client,
            name="refund-suite",
            personas=[
                {
                    "name": "Sam",
                    "scenario_key": "folder-alpha",
                    "scenario_name": "Refund flow",
                },
                {
                    "name": "Sam",
                    "scenario_key": "folder-beta",
                    "scenario_name": "Refund flow",
                },
            ],
        )
        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        run_test = RunTest.objects.get(id=result["run_test_id"])
        rows = list(run_test.scenarios.get().dataset.row_set.order_by("order"))
        selectors = [
            {"scenario_key": "folder-alpha", "persona_name": "Sam"},
            {"scenario_key": "folder-beta", "persona_name": "Sam"},
        ]

        first_id, first_calls = _start_and_batch(
            auth_client,
            run_test,
            scenario_ids=result["scenario_ids"],
            scenario_selectors=selectors[::-1],
        )
        assert [CallExecution.objects.get(id=cid).row_id for cid in first_calls] == [
            rows[1].id,
            rows[0].id,
        ]
        first = run_test.executions.get(id=first_id)
        assert "alk_grouped_binding" not in first.execution_metadata

    def test_grouped_start_after_a_row_deletion_binds_no_shifted_row(self, auth_client):
        resp = self._provision(
            auth_client,
            name="refund-suite",
            personas=[
                {"name": name, "scenario_name": f"Refund {name}"}
                for name in ("Sam", "Avery", "Lee")
            ],
        )
        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        run_test = RunTest.objects.get(id=result["run_test_id"])
        run_test.scenarios.get().dataset.row_set.get(order=1).delete()

        # Two selectors now match the row count, but the second names a
        # persona that is not on the second remaining row.
        start = auth_client.post(
            f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
            {
                "scenario_ids": result["scenario_ids"],
                "scenario_selectors": [
                    {"scenario_key": "case-a", "persona_name": "Sam"},
                    {"scenario_key": "case-b", "persona_name": "Avery"},
                ],
            },
            format="json",
        )
        assert start.status_code == 400, start.content
        assert not run_test.executions.exists()

    def test_grouped_rerun_selects_a_row_appended_after_the_binding(self, auth_client):
        from simulate.services.alk_simulate_ingestion import append_alk_sim_scenarios

        resp = self._provision(
            auth_client,
            name="refund-suite",
            personas=[
                {"name": "Sam", "scenario_name": f"Refund {case}"} for case in "AB"
            ],
        )
        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        run_test = RunTest.objects.get(id=result["run_test_id"])
        selectors = [
            {"scenario_key": f"case-{case}", "persona_name": "Sam"} for case in "ABC"
        ]
        _start_and_batch(
            auth_client,
            run_test,
            scenario_ids=result["scenario_ids"],
            scenario_selectors=selectors[:2],
        )
        _scenario, (appended,) = append_alk_sim_scenarios(
            run_test, [{"name": "Sam", "scenario_name": "Refund C"}]
        )

        _, call_ids = _start_and_batch(
            auth_client, run_test, scenario_selectors=[selectors[2], selectors[0]]
        )
        rows = list(run_test.scenarios.get().dataset.row_set.order_by("order"))
        assert [CallExecution.objects.get(id=cid).row_id for cid in call_ids] == [
            appended.id,
            rows[0].id,
        ]

        # A bound row answers only to its own key, not to its display name.
        start = auth_client.post(
            f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
            {"scenario_selectors": [{"scenario_key": "Refund A"}]},
            format="json",
        )
        assert start.status_code == 400, start.content

    def test_provision_records_the_scenario_dataset_column_order(self, auth_client):
        """`scenario_columns.situation.value` resolves only through `column_order`."""
        from model_hub.models.develop_dataset import Column

        resp = self._provision(
            auth_client,
            name="column-order",
            personas=[
                {
                    "name": "Sam",
                    "scenario_name": "Late refund",
                    "situation": "My refund is late",
                    "outcome": "Explain the status",
                }
            ],
        )
        assert resp.status_code == 200, resp.content
        run_test = RunTest.objects.get(id=resp.json()["result"]["run_test_id"])
        dataset = run_test.scenarios.get().dataset

        ordered = list(
            Column.objects.filter(id__in=dataset.column_order).values_list("id", "name")
        )
        by_id = dict(ordered)
        assert [
            by_id[column_id]
            for column_id in map(__import__("uuid").UUID, dataset.column_order)
        ] == [
            "persona",
            "situation",
            "outcome",
        ]

        # And the path the mapping uses resolves to the situation text.
        from simulate.serializers.test_execution import (
            CallExecutionDetailSerializer,
        )
        from simulate.temporal.activities.xl import walk_subject_path

        # `CallExecution` has no `run_test` field: the run test hangs off its
        # `test_execution`, so the filter spans the relation.
        call = CallExecution.objects.filter(test_execution__run_test=run_test).first()
        if call is None:
            _execution_id, call_ids = _start_and_batch(auth_client, run_test)
            call = CallExecution.objects.get(id=call_ids[0])
        columns = CallExecutionDetailSerializer().get_scenario_columns(call) or {}
        assert (
            walk_subject_path(
                {"scenario_columns": columns}, "scenario_columns.situation.value"
            )
            == "My refund is late"
        )

    def test_provision_voice_preserves_voice_call_type(self, auth_client):
        resp = self._provision(
            auth_client,
            name="sdk-voice-e2e",
            modality="voice",
            personas=[{"name": "Avery", "situation": "book a ride"}],
        )
        assert resp.status_code == 200, resp.content
        run_test = RunTest.objects.get(id=resp.json()["result"]["run_test_id"])
        assert (
            run_test.agent_definition.agent_type
            == AgentDefinition.AgentTypeChoices.VOICE
        )

        _test_execution_id, call_ids = _start_and_batch(auth_client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.simulation_call_type == CallExecution.SimulationCallType.VOICE

    def test_provision_accepts_alk_chat_alias_as_text(self, auth_client):
        resp = self._provision(
            auth_client,
            name="sdk-chat-e2e",
            modality="chat",
            personas=[{"name": "Mina", "situation": "check account status"}],
        )
        assert resp.status_code == 200, resp.content
        run_test = RunTest.objects.get(id=resp.json()["result"]["run_test_id"])
        assert (
            run_test.agent_definition.agent_type
            == AgentDefinition.AgentTypeChoices.TEXT
        )

        _test_execution_id, call_ids = _start_and_batch(auth_client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.simulation_call_type == CallExecution.SimulationCallType.TEXT

    def test_provisioned_run_test_batches_one_call_per_persona(self, auth_client):
        resp = self._provision(
            auth_client,
            name="sdk-e2e-batch",
            personas=[{"name": "Morgan", "situation": "late delivery"}],
        )
        run_test = RunTest.objects.get(id=resp.json()["result"]["run_test_id"])
        _te_id, call_ids = _start_and_batch(auth_client, run_test)
        assert len(call_ids) == 1

    def test_provision_reuses_existing_scenario(self, auth_client, scenario):
        before = Scenarios.objects.count()
        resp = self._provision(
            auth_client, name="sdk-reuse", scenario_ids=[str(scenario.id)]
        )
        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        assert result["scenario_ids"] == [str(scenario.id)]
        # No scenario fabricated — the existing one is attached as-is.
        assert Scenarios.objects.count() == before

        run_test = RunTest.objects.get(id=result["run_test_id"])
        assert list(run_test.scenarios.values_list("id", flat=True)) == [scenario.id]
        # Run-test-level simulator agent set from the scenario so batch never
        # writes simulator_agent back onto the shared scenario.
        assert run_test.simulator_agent_id == scenario.simulator_agent_id
        # Chat run test carries a fresh TEXT agent, not the scenario's VOICE one.
        assert (
            run_test.agent_definition.agent_type
            == AgentDefinition.AgentTypeChoices.TEXT
        )

    def test_provision_rejects_both_personas_and_scenario_ids(
        self, auth_client, scenario
    ):
        resp = self._provision(
            auth_client,
            name="both",
            personas=[{"name": "x"}],
            scenario_ids=[str(scenario.id)],
        )
        assert resp.status_code == 400, resp.content

    def test_provision_rejects_neither_personas_nor_scenario_ids(self, auth_client):
        resp = self._provision(auth_client, name="neither")
        assert resp.status_code == 400, resp.content

    def test_provision_reuse_rejects_missing_scenario(self, auth_client):
        import uuid as _uuid

        resp = self._provision(
            auth_client, name="missing", scenario_ids=[str(_uuid.uuid4())]
        )
        assert resp.status_code == 400, resp.content

    def test_provision_rejects_voice_agent_definition(
        self, auth_client, agent_definition
    ):
        # `agent_definition` fixture is VOICE — provisioning must refuse it so it
        # cannot bypass the voice entitlement gate.
        resp = self._provision(
            auth_client,
            name="voice-nope",
            personas=[{"name": "x"}],
            agent_definition_id=str(agent_definition.id),
        )
        assert resp.status_code == 400, resp.content

    def test_provision_reusing_an_agent_moves_it_up_the_agents_list(
        self, organization, workspace
    ):
        from datetime import timedelta

        from django.utils import timezone

        from simulate.services import alk_simulate_ingestion as ingestion

        text_agent = AgentDefinition.objects.create(
            agent_name="Reused text agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="reused",
            organization=organization,
            workspace=workspace,
        )
        long_ago = timezone.now() - timedelta(days=30)
        AgentDefinition.no_workspace_objects.filter(id=text_agent.id).update(
            updated_at=long_ago
        )

        found = ingestion._provision_agent_definition(
            organization, str(text_agent.id), None, "", workspace=workspace
        )

        assert found.id == text_agent.id
        text_agent.refresh_from_db()
        assert text_agent.updated_at > long_ago

    def test_provision_with_a_supplied_agent_moves_it_up_the_agents_list(
        self, organization, workspace
    ):
        from datetime import timedelta

        from django.utils import timezone

        from simulate.services import alk_simulate_ingestion as ingestion

        text_agent = AgentDefinition.objects.create(
            agent_name="Supplied text agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="supplied",
            organization=organization,
            workspace=workspace,
        )
        long_ago = timezone.now() - timedelta(days=30)
        AgentDefinition.no_workspace_objects.filter(id=text_agent.id).update(
            updated_at=long_ago
        )

        _run_test, _scenarios, agent = ingestion.provision_alk_sim_run_test(
            organization,
            workspace=workspace,
            name="supplied-agent-run",
            personas=[{"name": "Caller", "situation": "Asks", "outcome": "Answered"}],
            agent_definition=text_agent,
            modality="text",
        )

        assert agent.id == text_agent.id
        text_agent.refresh_from_db()
        assert text_agent.updated_at > long_ago

    def test_provision_refusing_a_wrong_modality_leaves_the_agent_where_it_was(
        self, organization, workspace
    ):
        from datetime import timedelta

        from django.utils import timezone

        from simulate.services import alk_simulate_ingestion as ingestion

        text_agent = AgentDefinition.objects.create(
            agent_name="Text agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="text",
            organization=organization,
            workspace=workspace,
        )
        long_ago = timezone.now() - timedelta(days=30)
        AgentDefinition.no_workspace_objects.filter(id=text_agent.id).update(
            updated_at=long_ago
        )

        with pytest.raises(ingestion.ALKSimulateIngestionError):
            ingestion._provision_agent_definition(
                organization,
                str(text_agent.id),
                None,
                "",
                modality="voice",
                workspace=workspace,
            )

        text_agent.refresh_from_db()
        assert text_agent.updated_at == long_ago

    def test_provisioned_run_test_defaults_tool_evaluation_off(self, auth_client):
        """A caller who says nothing gets the tool-call judge off by default."""
        resp = self._provision(
            auth_client,
            name="tool-eval-default",
            personas=[
                {
                    "name": "Sam",
                    "scenario_name": "Late refund",
                    "situation": "My refund is late",
                    "outcome": "Explain the status",
                }
            ],
        )
        assert resp.status_code == 200, resp.content
        run_test = RunTest.objects.get(id=resp.json()["result"]["run_test_id"])
        assert run_test.enable_tool_evaluation is False

    def test_provisioned_run_test_accepts_tool_evaluation_on(self, auth_client):
        """The SDK-first door can start a run test with the judge already on."""
        resp = self._provision(
            auth_client,
            name="tool-eval-on",
            enable_tool_evaluation=True,
            personas=[
                {
                    "name": "Sam",
                    "scenario_name": "Late refund",
                    "situation": "My refund is late",
                    "outcome": "Explain the status",
                }
            ],
        )
        assert resp.status_code == 200, resp.content
        run_test = RunTest.objects.get(id=resp.json()["result"]["run_test_id"])
        assert run_test.enable_tool_evaluation is True

    def test_provisioning_refuses_tool_evaluation_for_a_versionless_voice_agent(
        self, auth_client
    ):
        """The SDK door must refuse the same shape the PUT endpoint answers 409 for."""
        resp = self._provision(
            auth_client,
            name="voice-tool-eval",
            modality="voice",
            enable_tool_evaluation=True,
            personas=[
                {
                    "name": "Sam",
                    "scenario_name": "s",
                    "situation": "x",
                    "outcome": "y",
                }
            ],
        )
        assert resp.status_code == 400, resp.content
        assert not RunTest.objects.filter(enable_tool_evaluation=True).exists()

    def test_a_bad_scenario_id_is_reported_before_the_voice_refusal(self, auth_client):
        """Error precedence: an unknown scenario id is what a request with both
        faults hears about, not the tool-evaluation refusal -- the scenario
        lookup runs before the agent definition is resolved."""
        resp = self._provision(
            auth_client,
            name="voice-tool-eval-bad-scenario",
            modality="voice",
            enable_tool_evaluation=True,
            scenario_ids=[str(uuid.uuid4())],
        )
        assert resp.status_code == 400, resp.content
        assert "scenario(s) not found" in json.dumps(resp.json()).lower()
        assert not RunTest.objects.filter(enable_tool_evaluation=True).exists()

    def test_scenario_id_provisioning_also_carries_the_switch(
        self, auth_client, scenario
    ):
        """The `scenario_ids` provisioning branch writes the switch too."""
        resp = self._provision(
            auth_client,
            name="tool-eval-scenarios",
            enable_tool_evaluation=True,
            scenario_ids=[str(scenario.id)],
        )
        assert resp.status_code == 200, resp.content
        run_test = RunTest.objects.get(id=resp.json()["result"]["run_test_id"])
        assert run_test.enable_tool_evaluation is True


# ---------------------------------------------------------------------------
# start_test_execution
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestStartTestExecution:
    def test_creates_execution_inheriting_run_test(
        self, auth_client, run_test, scenario
    ):
        resp = auth_client.post(
            f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
            {},
            format="json",
        )
        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        assert result["run_test_id"] == str(run_test.id)
        assert result["total_scenarios"] == 1
        assert str(scenario.id) in result["scenario_ids"]

        te = SimTestExecution.objects.get(id=result["test_execution_id"])
        # Inherits agent_definition + scenarios from the run test, no orchestration.
        assert te.agent_definition_id == run_test.agent_definition_id
        assert te.scenario_ids == [str(scenario.id)]
        assert te.status == SimTestExecution.ExecutionStatus.PENDING

    def test_unknown_run_test_returns_404(self, auth_client):
        unknown = "00000000-0000-4000-8000-0000deadbeef"
        resp = auth_client.post(
            f"{ALK_BASE}/run-tests/{unknown}/test-executions/", {}, format="json"
        )
        assert resp.status_code == 404
        assert resp.json()["status"] is False

    def test_scenario_selectors_preserve_runner_order_for_saved_run(
        self, auth_client, run_test, scenario
    ):
        scenario.metadata = {
            "origin": "alk_sdk_ingestion",
            "persona": {"scenario_key": "case-a", "persona": {"name": "A"}},
        }
        scenario.save(update_fields=["metadata"])
        second = Scenarios.objects.create(
            name="Second saved case",
            source="second",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=run_test.organization,
            workspace=run_test.workspace,
            agent_definition=run_test.agent_definition,
            status=StatusType.COMPLETED.value,
            metadata={
                "origin": "alk_sdk_ingestion",
                "persona": {
                    "scenario_key": "case-b",
                    "persona": {"name": "B"},
                },
            },
        )
        run_test.scenarios.add(second)

        resp = auth_client.post(
            f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
            {
                "scenario_selectors": [
                    {"scenario_key": "case-b", "persona_name": "B"},
                    {"scenario_key": "case-a", "persona_name": "A"},
                ]
            },
            format="json",
        )

        assert resp.status_code == 200, resp.content
        assert resp.json()["result"]["scenario_ids"] == [
            str(second.id),
            str(scenario.id),
        ]

    @pytest.mark.requires_ee
    def test_at_the_plan_limit_creates_no_execution(
        self, auth_client, run_test, monkeypatch
    ):
        from ee.usage.schemas.events import CheckResult
        from ee.usage.services import metering

        checked = []

        def refuse(org_id, event_type, *args, **kwargs):
            checked.append(event_type)
            return CheckResult(
                allowed=False,
                error_code="FREE_TIER_LIMIT",
                dimension="voice_sim_minutes",
                reason="Free plan limit reached",
            )

        monkeypatch.setattr(
            "simulate.views.alk_simulate_ingestion.predates_pricing_v2",
            lambda organization_id: False,
        )
        monkeypatch.setattr("simulate.services.harness_usage.is_oss", lambda: False)
        monkeypatch.setattr(metering, "check_usage", refuse)

        resp = auth_client.post(
            f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
            {},
            format="json",
        )

        assert resp.status_code == 402, resp.content
        assert resp.json()["error_code"] == "FREE_TIER_LIMIT"
        assert checked == ["voice_call"]
        assert not SimTestExecution.objects.filter(run_test=run_test).exists()

    @pytest.mark.requires_ee
    def test_a_replayed_start_is_not_refused_at_the_plan_limit(
        self, auth_client, run_test, monkeypatch
    ):
        from ee.usage.schemas.events import CheckResult
        from ee.usage.services import metering

        checked = []
        at_cap = False

        def check(org_id, event_type, *args, **kwargs):
            checked.append(event_type)
            if not at_cap:
                return CheckResult(allowed=True)
            return CheckResult(
                allowed=False,
                error_code="FREE_TIER_LIMIT",
                dimension="voice_sim_minutes",
                reason="Free plan limit reached",
            )

        monkeypatch.setattr(
            "simulate.views.alk_simulate_ingestion.predates_pricing_v2",
            lambda organization_id: False,
        )
        monkeypatch.setattr("simulate.services.harness_usage.is_oss", lambda: False)
        monkeypatch.setattr(metering, "check_usage", check)
        url = f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/"

        first = auth_client.post(
            url, {}, format="json", HTTP_IDEMPOTENCY_KEY="sdk-start-retry"
        )
        assert first.status_code == 200, first.content
        assert checked == ["voice_call"]

        at_cap = True
        replay = auth_client.post(
            url, {}, format="json", HTTP_IDEMPOTENCY_KEY="sdk-start-retry"
        )

        assert replay.status_code == 200, replay.content
        assert replay.json()["result"] == first.json()["result"]
        assert checked == ["voice_call"]
        assert SimTestExecution.objects.filter(run_test=run_test).count() == 1

        fresh = auth_client.post(
            url, {}, format="json", HTTP_IDEMPOTENCY_KEY="sdk-start-new"
        )
        assert fresh.status_code == 402, fresh.content
        assert SimTestExecution.objects.filter(run_test=run_test).count() == 1

    def test_scenario_not_on_run_test_returns_400(self, auth_client, run_test):
        other = "11111111-1111-4111-8111-111111111111"
        resp = auth_client.post(
            f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
            {"scenario_ids": [other]},
            format="json",
        )
        assert resp.status_code == 400
        assert resp.json()["status"] is False


# ---------------------------------------------------------------------------
# batch
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestBatchCreate:
    def test_batch_creates_pending_voice_call(self, auth_client, run_test, scenario):
        te_id, call_ids = _start_and_batch(auth_client, run_test)
        assert len(call_ids) == 1

        call = CallExecution.objects.get(id=call_ids[0])
        assert call.status == CallExecution.CallStatus.PENDING
        assert call.simulation_call_type == CallExecution.SimulationCallType.VOICE
        assert call.scenario_id == scenario.id
        assert call.call_metadata["external_runner"] == "alk"

    def test_batch_count_is_exact_and_has_more_is_accurate(
        self, auth_client, run_test, scenario
    ):
        second_scenario = Scenarios.objects.create(
            name="Second ALK Ingestion Scenario",
            description="Second scenario for ALK batch tests",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=run_test.organization,
            workspace=run_test.workspace,
            agent_definition=run_test.agent_definition,
            simulator_agent=run_test.simulator_agent,
            status=StatusType.COMPLETED.value,
        )
        run_test.scenarios.add(second_scenario)

        start = auth_client.post(
            f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
            {},
            format="json",
        )
        test_execution_id = start.json()["result"]["test_execution_id"]

        first = auth_client.post(
            f"{ALK_BASE}/test-executions/{test_execution_id}/batch/",
            {"count": 1},
            format="json",
        )
        assert first.status_code == 200, first.content
        assert len(first.json()["result"]["call_execution_ids"]) == 1
        assert first.json()["result"]["has_more"] is True

        second = auth_client.post(
            f"{ALK_BASE}/test-executions/{test_execution_id}/batch/",
            {"count": 1},
            format="json",
        )
        assert second.status_code == 200, second.content
        assert len(second.json()["result"]["call_execution_ids"]) == 1
        assert second.json()["result"]["has_more"] is False

    def test_batch_rejects_non_positive_count(self, auth_client, run_test):
        start = auth_client.post(
            f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
            {},
            format="json",
        )
        test_execution_id = start.json()["result"]["test_execution_id"]

        response = auth_client.post(
            f"{ALK_BASE}/test-executions/{test_execution_id}/batch/",
            {"count": 0},
            format="json",
        )
        assert response.status_code == 400

    def test_second_batch_has_nothing_to_create(self, auth_client, run_test):
        te_id, _ = _start_and_batch(auth_client, run_test)
        second = auth_client.post(
            f"{ALK_BASE}/test-executions/{te_id}/batch/", {}, format="json"
        )
        assert second.status_code == 400
        assert second.json()["status"] is False

    def test_hosted_execute_precreates_rows_and_batch_adopts_them(
        self, api_client, run_test, scenario
    ):
        from django.test import override_settings

        from simulate.views.run_test import RunTestExecutionView

        view = RunTestExecutionView()

        def assert_rows_visible_before_dispatch(**_kwargs):
            execution = SimTestExecution.objects.get(run_test=run_test)
            assert execution.calls.count() == 1
            assert execution.calls.get().status == CallExecution.CallStatus.PENDING
            return f"sim-runner-{execution.id}"

        with (
            patch.object(view, "_hosted_runner_mode", return_value="voice_webrtc"),
            patch(
                "simulate.temporal.client.start_simulation_runner_workflow",
                side_effect=assert_rows_visible_before_dispatch,
            ),
        ):
            result = view._execute_with_hosted_runner(
                run_test=run_test,
                scenario_ids=[str(scenario.id)],
                simulator_id=None,
            )

        execution = SimTestExecution.objects.get(id=result["execution_id"])
        precreated_id = str(execution.calls.get().id)
        assert result["total_calls"] == 1
        assert execution.total_calls == 1
        assert execution.execution_metadata["result_sink"] == "hosted_runner"

        # The hosted runner allocates its execution's calls.
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_INTERNAL_SECRET}")
        with override_settings(INTERNAL_API_SECRET=_INTERNAL_SECRET):
            batch = api_client.post(
                f"{ALK_BASE}/test-executions/{execution.id}/batch/", {}, format="json"
            )

        assert batch.status_code == 200, batch.content
        assert batch.json()["result"]["call_execution_ids"] == [precreated_id]
        assert execution.calls.count() == 1
        adopted_call = execution.calls.get()
        assert adopted_call.call_metadata["alk_batch_claimed"] is True

    def test_batch_readopts_reset_row_after_rerun(self, auth_client, run_test):
        """A hosted rerun clears call_metadata to {}; the batch must re-adopt the
        PENDING row (absent claimed-flag == unclaimed), not 400."""
        te_id, call_ids = _start_and_batch(auth_client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        call.status = CallExecution.CallStatus.PENDING
        call.call_metadata = {}
        call.save(update_fields=["status", "call_metadata"])

        second = auth_client.post(
            f"{ALK_BASE}/test-executions/{te_id}/batch/", {}, format="json"
        )
        assert second.status_code == 200, second.content
        assert second.json()["result"]["call_execution_ids"] == [str(call.id)]


def _start_two_case_run(auth_client, run_test):
    """Start an SDK run with two one-call scenarios; returns the run id and a
    function that posts a batch body and returns the response."""
    second_scenario = Scenarios.objects.create(
        name="Second ALK Reclaim Scenario",
        description="Second case of a run whose page was lost",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=run_test.organization,
        workspace=run_test.workspace,
        agent_definition=run_test.agent_definition,
        simulator_agent=run_test.simulator_agent,
        status=StatusType.COMPLETED.value,
    )
    run_test.scenarios.add(second_scenario)
    start = auth_client.post(
        f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
        {},
        format="json",
    )
    assert start.status_code == 200, start.content
    test_execution_id = start.json()["result"]["test_execution_id"]

    def _batch(body):
        return auth_client.post(
            f"{ALK_BASE}/test-executions/{test_execution_id}/batch/",
            body,
            format="json",
        )

    return test_execution_id, _batch


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestBatchReclaimAfterLostPage:
    """A runner whose page failed asks again for the whole execution. Rows an
    earlier page claimed, but that have not started, must come back so their
    results can still land."""

    def test_whole_run_count_returns_rows_an_earlier_page_claimed(
        self, auth_client, run_test
    ):
        te_id, batch = _start_two_case_run(auth_client, run_test)
        first = batch({"count": 1})
        assert first.status_code == 200, first.content
        (first_id,) = first.json()["result"]["call_execution_ids"]

        again = batch({"count": 2})

        assert again.status_code == 200, again.content
        ids = again.json()["result"]["call_execution_ids"]
        assert len(ids) == 2
        assert ids[0] == first_id
        assert again.json()["result"]["has_more"] is False
        execution = SimTestExecution.objects.get(id=te_id)
        assert execution.calls.count() == 2
        assert execution.total_calls == 2

    def test_whole_run_count_after_everything_was_claimed_is_idempotent(
        self, auth_client, run_test
    ):
        te_id, batch = _start_two_case_run(auth_client, run_test)
        claimed = batch({})
        assert claimed.status_code == 200, claimed.content
        claimed_ids = claimed.json()["result"]["call_execution_ids"]
        assert len(claimed_ids) == 2

        again = batch({"count": 2})

        assert again.status_code == 200, again.content
        assert again.json()["result"]["call_execution_ids"] == claimed_ids
        execution = SimTestExecution.objects.get(id=te_id)
        assert execution.calls.count() == 2
        assert execution.total_calls == 2
        # A plain next-page request still reports there is nothing left.
        assert batch({}).status_code == 400

    def test_started_and_finished_rows_are_never_reissued(self, auth_client, run_test):
        _, batch = _start_two_case_run(auth_client, run_test)
        first_id, second_id = batch({}).json()["result"]["call_execution_ids"]
        CallExecution.objects.filter(id=first_id).update(
            status=CallExecution.CallStatus.ONGOING
        )

        again = batch({"count": 2})
        assert again.status_code == 200, again.content
        assert again.json()["result"]["call_execution_ids"] == [second_id]

        CallExecution.objects.filter(id=second_id).update(
            status=CallExecution.CallStatus.COMPLETED
        )
        assert batch({"count": 2}).status_code == 400

    def test_page_sized_count_never_reissues_a_claimed_row(self, auth_client, run_test):
        _, batch = _start_two_case_run(auth_client, run_test)
        (first_id,) = batch({"count": 1}).json()["result"]["call_execution_ids"]
        (second_id,) = batch({"count": 1}).json()["result"]["call_execution_ids"]

        assert second_id != first_id
        assert batch({"count": 1}).status_code == 400

    def test_hosted_precreated_whole_run_reclaim(self, api_client, run_test):
        from django.test import override_settings

        from simulate.services.alk_simulate_ingestion import (
            HOSTED_RUNNER_RESULT_SINK,
            create_alk_sim_test_execution,
            precreate_alk_sim_call_executions,
        )

        for idx in range(14):
            extra = Scenarios.objects.create(
                name=f"Hosted Reclaim Scenario {idx}",
                description="Hosted scenario for 15-case reclaim test",
                source="test",
                scenario_type=Scenarios.ScenarioTypes.DATASET,
                organization=run_test.organization,
                workspace=run_test.workspace,
                agent_definition=run_test.agent_definition,
                simulator_agent=run_test.simulator_agent,
                status=StatusType.COMPLETED.value,
            )
            run_test.scenarios.add(extra)

        execution = create_alk_sim_test_execution(
            run_test, result_sink=HOSTED_RUNNER_RESULT_SINK
        )
        precreated_ids = precreate_alk_sim_call_executions(execution)
        assert len(precreated_ids) == 15

        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_INTERNAL_SECRET}")
        with override_settings(INTERNAL_API_SECRET=_INTERNAL_SECRET):
            first_page = api_client.post(
                f"{ALK_BASE}/test-executions/{execution.id}/batch/",
                {},
                format="json",
            )
            assert first_page.status_code == 200, first_page.content
            first_payload = first_page.json()["result"]
            assert len(first_payload["call_execution_ids"]) == 10
            assert first_payload["call_execution_ids"] == precreated_ids[:10]
            assert first_payload["has_more"] is True

            reclaim = api_client.post(
                f"{ALK_BASE}/test-executions/{execution.id}/batch/",
                {"count": 15},
                format="json",
            )

        assert reclaim.status_code == 200, reclaim.content
        reclaim_payload = reclaim.json()["result"]
        assert reclaim_payload["call_execution_ids"] == precreated_ids
        assert reclaim_payload["has_more"] is False
        execution.refresh_from_db()
        assert execution.calls.count() == 15
        assert execution.total_calls == 15
        for call in execution.calls.all():
            assert call.call_metadata["alk_batch_claimed"] is True

    def test_whole_run_reclaim_skips_platform_owned_call_for_sdk_caller(
        self, auth_client, run_test
    ):
        from simulate.services.alk_simulate_ingestion import (
            HOSTED_RUNNER_RESULT_SINK,
            with_result_sink,
        )

        _, batch = _start_two_case_run(auth_client, run_test)
        first_id, second_id = batch({}).json()["result"]["call_execution_ids"]

        # Hand the first call over to the platform runner while leaving it PENDING.
        first_call = CallExecution.objects.get(id=first_id)
        first_call.call_metadata = with_result_sink({}, HOSTED_RUNNER_RESULT_SINK)
        first_call.save(update_fields=["call_metadata"])

        reclaim = batch({"count": 2})
        assert reclaim.status_code == 200, reclaim.content
        assert reclaim.json()["result"]["call_execution_ids"] == [second_id]
        assert reclaim.json()["result"]["has_more"] is False
        first_call.refresh_from_db()
        assert "alk_batch_claimed" not in first_call.call_metadata

        # Once the second call is also handed to the platform, whole-run reclaim
        # returns nothing for the SDK caller.
        second_call = CallExecution.objects.get(id=second_id)
        second_call.call_metadata = with_result_sink(
            second_call.call_metadata, HOSTED_RUNNER_RESULT_SINK
        )
        second_call.save(update_fields=["call_metadata"])

        assert batch({"count": 2}).status_code == 400

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_whole_run_reclaim_returns_same_ids_without_duplicates(
        self, run_test
    ):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from django.db import connections

        from simulate.services.alk_simulate_ingestion import (
            HOSTED_RUNNER_RESULT_SINK,
            create_alk_sim_call_execution_batch,
            create_alk_sim_test_execution,
            precreate_alk_sim_call_executions,
        )

        for idx in range(4):
            extra = Scenarios.objects.create(
                name=f"Concurrent Reclaim Scenario {idx}",
                description="Concurrent whole-run reclaim scenario",
                source="test",
                scenario_type=Scenarios.ScenarioTypes.DATASET,
                organization=run_test.organization,
                workspace=run_test.workspace,
                agent_definition=run_test.agent_definition,
                simulator_agent=run_test.simulator_agent,
                status=StatusType.COMPLETED.value,
            )
            run_test.scenarios.add(extra)

        execution = create_alk_sim_test_execution(
            run_test, result_sink=HOSTED_RUNNER_RESULT_SINK
        )
        precreated_ids = precreate_alk_sim_call_executions(execution)
        assert len(precreated_ids) == 5
        # Simulate an earlier page having already claimed 2 rows.
        first_batch = create_alk_sim_call_execution_batch(execution, count=2)
        assert first_batch.call_execution_ids == precreated_ids[:2]

        barrier = Barrier(2)

        def _allocate():
            try:
                barrier.wait(timeout=5)
                result = create_alk_sim_call_execution_batch(execution, count=5)
                return result.call_execution_ids
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            future_a = pool.submit(_allocate)
            future_b = pool.submit(_allocate)
            ids_a = future_a.result(timeout=15)
            ids_b = future_b.result(timeout=15)

        assert ids_a == precreated_ids
        assert ids_b == precreated_ids
        execution.refresh_from_db()
        assert execution.calls.count() == 5
        assert execution.total_calls == 5


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestInternalServiceIngestion:
    def test_internal_service_batches_and_ingests_precreated_execution(
        self, api_client, run_test
    ):
        from django.test import override_settings

        from simulate.services.alk_simulate_ingestion import (
            HOSTED_RUNNER_RESULT_SINK,
            create_alk_sim_test_execution,
        )

        test_execution = create_alk_sim_test_execution(
            run_test, result_sink=HOSTED_RUNNER_RESULT_SINK
        )
        test_execution_id = str(test_execution.id)
        api_client.credentials(
            HTTP_AUTHORIZATION="Bearer hosted-runner-internal-secret"
        )

        with override_settings(INTERNAL_API_SECRET="hosted-runner-internal-secret"):
            batch = api_client.post(
                f"{ALK_BASE}/test-executions/{test_execution_id}/batch/",
                {},
                format="json",
            )
            assert batch.status_code == 200, batch.content
            call_id = batch.json()["result"]["call_execution_ids"][0]

            result = api_client.patch(
                f"{ALK_BASE}/call-executions/{call_id}/result/",
                {"status": "completed", "transcript": _transcript_payload()},
                format="json",
            )

        assert result.status_code == 200, result.content
        call = CallExecution.objects.get(id=call_id)
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert call.test_execution.run_test.organization_id == run_test.organization_id

    def test_internal_service_cannot_create_execution(self, api_client, run_test):
        from django.test import override_settings

        api_client.credentials(
            HTTP_AUTHORIZATION="Bearer hosted-runner-internal-secret"
        )
        with override_settings(INTERNAL_API_SECRET="hosted-runner-internal-secret"):
            response = api_client.post(
                f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
                {},
                format="json",
            )

        assert response.status_code == 404

    def test_wrong_internal_secret_is_rejected(self, api_client, run_test):
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_test_execution,
        )

        test_execution = create_alk_sim_test_execution(run_test)
        api_client.credentials(HTTP_AUTHORIZATION="Bearer wrong-secret")
        response = api_client.post(
            f"{ALK_BASE}/test-executions/{test_execution.id}/batch/",
            {},
            format="json",
        )

        assert response.status_code == 403

    def test_execution_is_filed_under_the_active_version_not_the_latest(
        self, run_test, agent_definition
    ):
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_test_execution,
        )

        active = agent_definition.create_version(
            description="p", commit_message="v1", status="active"
        )
        agent_definition.create_version(
            description="p2", commit_message="v2", status="archived"
        )
        newest = agent_definition.create_version(
            description="p3", commit_message="v3", status="draft"
        )
        assert agent_definition.latest_version.id == newest.id

        test_execution = create_alk_sim_test_execution(run_test)

        assert test_execution.agent_version_id == active.id

    def test_a_pinned_version_still_wins_over_the_active_one(
        self, run_test, agent_definition
    ):
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_test_execution,
        )

        agent_definition.create_version(
            description="p", commit_message="v1", status="active"
        )
        pinned = agent_definition.create_version(
            description="p2", commit_message="v2", status="archived"
        )
        run_test.agent_version = pinned
        run_test.save(update_fields=["agent_version"])

        test_execution = create_alk_sim_test_execution(run_test)

        assert test_execution.agent_version_id == pinned.id


@pytest.mark.django_db
class TestPinnedAgentPrompt:
    @staticmethod
    def _pinned_job(organization, workspace, version):
        from datetime import timedelta

        from django.utils import timezone

        from simulate.models import HostedHarnessJob

        return HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_id=uuid.uuid4(),
            idempotency_key=uuid.uuid4().hex,
            request_digest=uuid.uuid4().hex,
            schema_version="1.6",
            seed=1,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            scenario_count=1,
            payload={
                "metadata": {"version_pins": {"agent_version_id": str(version.id)}},
                "agent": {
                    "connector": "phone",
                    "config": {"target_system_prompt": "Pinned job prompt"},
                },
                "runtime": {"max_duration_seconds": 600},
            },
        )

    def _execution_naming(self, run_test, agent_definition, organization, workspace):
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_test_execution,
        )

        version = agent_definition.create_version(
            description="v1 prompt", commit_message="v1", status="active"
        )
        job = self._pinned_job(organization, workspace, version)
        return create_alk_sim_test_execution(
            run_test, harness_job_id=str(job.id), agent_version=version
        )

    def test_a_job_outside_the_run_s_organization_gives_no_pinned_prompt(
        self, run_test, agent_definition
    ):
        from accounts.models import Organization
        from simulate.services.alk_simulate_ingestion import _pinned_agent_prompt

        other = Organization.objects.create(name="Other org")
        test_execution = self._execution_naming(run_test, agent_definition, other, None)

        prompt = _pinned_agent_prompt(test_execution)

        assert prompt == ""
        description = prompt or agent_definition.description
        assert description == "Agent under test for ALK ingestion"

    def test_a_job_in_the_run_s_organization_still_gives_its_pinned_prompt(
        self, run_test, agent_definition, organization, workspace
    ):
        from simulate.services.alk_simulate_ingestion import _pinned_agent_prompt

        test_execution = self._execution_naming(
            run_test, agent_definition, organization, workspace
        )

        assert _pinned_agent_prompt(test_execution) == "Pinned job prompt"


@pytest.mark.integration
@pytest.mark.django_db
class TestMixedResultRollup:
    def test_failed_calls_do_not_block_completed_call_evaluations(
        self, auth_client, run_test
    ):
        from simulate.services.test_executor import TestExecutor

        test_execution_id, call_ids = _start_and_batch(auth_client, run_test)
        test_execution = SimTestExecution.objects.get(id=test_execution_id)
        completed_call = CallExecution.objects.get(id=call_ids[0])
        completed_call.status = CallExecution.CallStatus.COMPLETED
        completed_call.call_metadata = {"eval_started": True, "eval_completed": True}
        completed_call.save(update_fields=["status", "call_metadata"])
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=completed_call.scenario,
            status=CallExecution.CallStatus.FAILED,
            simulation_call_type=completed_call.simulation_call_type,
            call_metadata={},
        )
        test_execution.status = SimTestExecution.ExecutionStatus.EVALUATING
        test_execution.save(update_fields=["status"])

        TestExecutor(
            initialize_voice_service=False
        )._check_and_update_test_execution_completion(test_execution.id)

        test_execution.refresh_from_db()
        assert test_execution.status == SimTestExecution.ExecutionStatus.COMPLETED
        assert test_execution.completed_at is not None
        assert test_execution.total_calls == 2
        assert test_execution.completed_calls == 1
        assert test_execution.failed_calls == 1

    def test_eval_task_does_not_initialize_a_voice_provider(self):
        """Provider-neutral eval replay must not require Vapi credentials."""
        from simulate.services.test_executor import _run_simulate_evaluations_task

        call_execution = SimpleNamespace(id="call-id")
        with (
            patch(
                "simulate.services.test_executor.CallExecution.objects.select_related"
            ) as selected,
            patch("simulate.services.test_executor.TestExecutor") as executor_cls,
        ):
            selected.return_value.get.return_value = call_execution
            assert _run_simulate_evaluations_task._original_func("call-id") is True
            executor_cls.assert_called_once_with(initialize_voice_service=False)
            executor_cls.return_value._run_simulate_evaluations.assert_called_once_with(
                call_execution,
                eval_config_ids=None,
                skip_existing=False,
            )


# ---------------------------------------------------------------------------
# result ingest — metrics, duration, tokens, csat
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestResultIngest:
    def test_sealed_result_retry_is_idempotent_and_conflicting_digest_is_rejected(
        self, auth_client, run_test
    ):
        from simulate.services.alk_simulate_ingestion import (
            FINISHED_CALL_WRITE_REFUSAL,
        )

        _, call_ids = _start_and_batch(auth_client, run_test)
        endpoint = f"{ALK_BASE}/call-executions/{call_ids[0]}/result/"
        body = {
            "status": "completed",
            "transcript": _transcript_payload(),
            "result_digest": "sha256:" + "a" * 64,
            "artifact_manifest_digest": "sha256:" + "b" * 64,
        }

        first = auth_client.patch(endpoint, body, format="json")
        retry = auth_client.patch(endpoint, body, format="json")
        conflict = auth_client.patch(
            endpoint,
            {**body, "result_digest": "sha256:" + "c" * 64},
            format="json",
        )

        assert first.status_code == 200, first.content
        assert retry.status_code == 200, retry.content
        assert conflict.status_code == 400
        # The first result finished the call, so a different digest is refused
        # as a write to a finished call.
        assert FINISHED_CALL_WRITE_REFUSAL in json.dumps(conflict.json())
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.call_metadata["alk_result_digest"] == "sha256:" + "a" * 64
        assert (
            call.call_metadata["alk_artifact_manifest_digest"] == "sha256:" + "b" * 64
        )

    def test_harness_checks_complete_external_parent_without_platform_eval_wait(
        self, auth_client, run_test
    ):
        test_execution_id, call_ids = _start_and_batch(auth_client, run_test)
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {
                "status": "completed",
                "transcript": _transcript_payload(),
                "call_metadata": {
                    "harness_evaluations": [{"name": "ride_booked", "passed": False}]
                },
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content

        call = CallExecution.objects.get(id=call_ids[0])
        execution = SimTestExecution.objects.get(id=test_execution_id)
        assert call.call_metadata["eval_started"] is True
        assert call.call_metadata["eval_completed"] is True
        assert len(call.eval_outputs) == 1
        direct_result = next(iter(call.eval_outputs.values()))
        assert direct_result == {
            "name": "ride_booked",
            "output": "Failed",
            "output_type": "Pass/Fail",
            "reason": "",
            "status": "completed",
            "source": "harness",
            "kind": "checkpoint",
            "platform_template": "",
        }
        # Transport is done: the roll-up moves the run to EVALUATING and hands
        # it to the settle after commit, which a test transaction never runs.
        # Whether CSAT holds the run is pinned elsewhere; here the settle
        # completes it once CSAT lands.
        assert execution.status == SimTestExecution.ExecutionStatus.EVALUATING
        assert execution.completed_at is None
        assert execution.total_calls == 1
        assert execution.completed_calls == 1
        assert execution.failed_calls == 0

        from simulate.services.test_executor import TestExecutor
        from simulate.tasks.alk_sim import _set_csat_state

        _set_csat_state(call, "completed")
        TestExecutor(
            initialize_voice_service=False
        )._check_and_update_test_execution_completion(test_execution_id)
        execution.refresh_from_db()
        assert execution.status == SimTestExecution.ExecutionStatus.COMPLETED
        assert execution.completed_at is not None

    def test_a_later_batch_reopens_a_settled_run_until_its_calls_finish(
        self, auth_client, text_run_test
    ):
        """An SDK that pages its calls can see its first page settle the run
        before it asks for the next one; the next page puts the run back in
        transport, so the roll-up and the settle count every page."""
        from simulate.services.scoring_status import settle_run
        from simulate.tasks.alk_sim import _set_csat_state

        test_execution_id, _next_page = _start_paged_run(auth_client, text_run_test)
        first_call_id = _next_page()
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{first_call_id}/result/",
            {
                "status": "completed",
                "transcript": _transcript_payload(),
                "call_metadata": {
                    "harness_evaluations": [{"name": "ride_booked", "passed": True}]
                },
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content
        _set_csat_state(CallExecution.objects.get(id=first_call_id), "completed")
        settle_run(test_execution_id)
        execution = SimTestExecution.objects.get(id=test_execution_id)
        assert execution.status == SimTestExecution.ExecutionStatus.COMPLETED
        first_completed_at = execution.completed_at
        assert first_completed_at is not None

        second_call_id = _next_page()
        execution.refresh_from_db()
        assert execution.status == SimTestExecution.ExecutionStatus.RUNNING
        assert execution.completed_at == first_completed_at
        assert execution.total_calls == 2

        # Nothing finishes the run while the new page is still in transport.
        settle_run(test_execution_id)
        execution.refresh_from_db()
        assert execution.status == SimTestExecution.ExecutionStatus.RUNNING

        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{second_call_id}/result/",
            {"status": "failed", "transcript": _transcript_payload()},
            format="json",
        )
        assert resp.status_code == 200, resp.content
        execution.refresh_from_db()
        assert execution.status == SimTestExecution.ExecutionStatus.EVALUATING
        settle_run(test_execution_id)
        execution.refresh_from_db()
        assert execution.status == SimTestExecution.ExecutionStatus.COMPLETED
        assert execution.completed_at > first_completed_at
        assert (
            execution.total_calls,
            execution.completed_calls,
            execution.failed_calls,
        ) == (2, 1, 1)

    def test_a_later_batch_revives_a_run_whose_first_page_all_failed(
        self, auth_client, text_run_test
    ):
        """A first page whose calls all failed fails the run on what it has
        seen so far; the next page puts it back in transport, and the final
        roll-up and settle count both pages."""
        from simulate.services.scoring_status import settle_run
        from simulate.tasks.alk_sim import _set_csat_state

        test_execution_id, _next_page = _start_paged_run(auth_client, text_run_test)
        first_call_id = _next_page()
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{first_call_id}/result/",
            {"status": "failed", "transcript": _transcript_payload()},
            format="json",
        )
        assert resp.status_code == 200, resp.content
        execution = SimTestExecution.objects.get(id=test_execution_id)
        assert execution.status == SimTestExecution.ExecutionStatus.FAILED
        failed_at = execution.completed_at
        assert failed_at is not None

        second_call_id = _next_page()
        execution.refresh_from_db()
        assert execution.status == SimTestExecution.ExecutionStatus.RUNNING
        assert execution.completed_at == failed_at
        assert execution.total_calls == 2

        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{second_call_id}/result/",
            {
                "status": "completed",
                "transcript": _transcript_payload(),
                "call_metadata": {
                    "harness_evaluations": [{"name": "ride_booked", "passed": True}]
                },
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content
        execution.refresh_from_db()
        assert execution.status == SimTestExecution.ExecutionStatus.EVALUATING
        _set_csat_state(CallExecution.objects.get(id=second_call_id), "completed")
        settle_run(test_execution_id)
        execution.refresh_from_db()
        assert execution.status == SimTestExecution.ExecutionStatus.COMPLETED
        assert execution.completed_at > failed_at
        assert (
            execution.total_calls,
            execution.completed_calls,
            execution.failed_calls,
        ) == (2, 1, 1)

    @pytest.mark.parametrize(
        ("status", "precreated", "expected"),
        [
            pytest.param("evaluating", False, "running", id="evaluating-reopens"),
            pytest.param("completed", True, "running", id="adopted-rows-reopen"),
            pytest.param("failed", False, "running", id="failed-reopens"),
            pytest.param("running", False, "running", id="running-stays"),
            pytest.param("cancelling", False, "cancelling", id="cancelling-stays"),
            pytest.param("cancelled", False, "cancelled", id="cancelled-stays"),
        ],
    )
    def test_a_batch_reopens_only_a_settled_or_failed_run(
        self, auth_client, text_run_test, status, precreated, expected
    ):
        """A new page reopens a run an earlier page settled or failed, whether
        it creates its rows or adopts pre-created ones; a stopped run stays
        stopped, and completed_at is left for the next settle."""
        from django.utils import timezone

        from simulate.services.alk_simulate_ingestion import (
            precreate_alk_sim_call_executions,
        )

        test_execution_id, _next_page = _start_paged_run(auth_client, text_run_test)
        if precreated:
            precreate_alk_sim_call_executions(
                SimTestExecution.objects.get(id=test_execution_id)
            )
        stamp = timezone.now()
        SimTestExecution.objects.filter(id=test_execution_id).update(
            status=status, completed_at=stamp
        )
        _next_page()
        execution = SimTestExecution.objects.get(id=test_execution_id)
        assert (execution.status, execution.completed_at) == (expected, stamp)

    def test_a_harness_receipt_with_the_switch_off_still_short_circuits(
        self, auth_client, run_test
    ):
        """With the switch off (the default), a harness receipt with no
        selected evals still takes the short circuit and never dispatches."""
        test_execution_id, call_ids = _start_and_batch(auth_client, run_test)
        assert run_test.enable_tool_evaluation is False

        with patch(
            "simulate.services.alk_simulate_ingestion._dispatch_evaluations_once"
        ) as dispatch:
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "call_metadata": {
                        "harness_evaluations": [
                            {"name": "ride_booked", "passed": False}
                        ]
                    },
                },
                format="json",
            )
        assert resp.status_code == 200, resp.content
        dispatch.assert_not_called()

        call = CallExecution.objects.get(id=call_ids[0])
        assert call.call_metadata["eval_completed"] is True

    def test_a_worker_s_own_check_is_stored_as_that_worker_s(
        self, auth_client, run_test
    ):
        """A worker's check keeps its subject on the stored result and its reason unchanged."""
        test_execution_id, call_ids = _start_and_batch(auth_client, run_test)
        with patch(
            "simulate.services.alk_simulate_ingestion._dispatch_evaluations_once"
        ):
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "call_metadata": {
                        "harness_evaluations": [
                            {"name": "ride_booked", "passed": True},
                            {
                                "name": "lookup_read_only",
                                "passed": False,
                                "reason": "it wrote an order",
                                "subject": "worker:order_lookup",
                            },
                        ]
                    },
                },
                format="json",
            )
        assert resp.status_code == 200, resp.content
        outputs = CallExecution.objects.get(id=call_ids[0]).eval_outputs or {}
        by_name = {one["name"]: one for one in outputs.values()}
        assert by_name["lookup_read_only"]["subject"] == "worker:order_lookup"
        # The reason is stored as the harness gave it; whose check it is lives in `subject` alone.
        assert by_name["lookup_read_only"]["reason"] == "it wrote an order"
        assert "subject" not in by_name["ride_booked"]

    def test_a_worker_s_check_named_like_the_task_s_is_its_own_result_and_never_localized(
        self, auth_client, run_test
    ):
        """A worker check sharing a task sub-goal's name and template is stored apart, and no localizer task is made."""
        test_execution_id, call_ids = _start_and_batch(auth_client, run_test)
        template = SimpleNamespace(id=uuid.uuid4())
        with (
            patch(
                "simulate.services.alk_simulate_ingestion._dispatch_evaluations_once"
            ),
            patch(
                "simulate.services.alk_simulate_ingestion._resolve_harness_eval_template",
                return_value=template,
            ),
            patch(
                "simulate.services.alk_simulate_ingestion._get_or_create_harness_eval_config",
                return_value=SimpleNamespace(id=uuid.uuid4(), error_localizer=True),
            ),
            patch(
                "model_hub.tasks.user_evaluation.trigger_error_localization_for_simulate"
            ) as localize,
        ):
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "call_metadata": {
                        "harness_evaluations": [
                            {"name": "read_only", "passed": True},
                            {
                                "name": "read_only",
                                "passed": False,
                                "subject": "worker:order_lookup",
                            },
                        ]
                    },
                },
                format="json",
            )
        assert resp.status_code == 200, resp.content
        outputs = CallExecution.objects.get(id=call_ids[0]).eval_outputs or {}
        assert len([one for one in outputs.values() if one["name"] == "read_only"]) == 2
        # Only the task's check makes a localizer task.
        assert localize.call_count == 1

    def test_a_harness_receipt_with_the_switch_on_dispatches_instead(
        self, auth_client, run_test
    ):
        """With the switch on, a harness receipt with no selected evals
        dispatches instead, and the selection stays `[]` rather than widening
        to `None`."""
        run_test.enable_tool_evaluation = True
        run_test.save(update_fields=["enable_tool_evaluation"])
        test_execution_id, call_ids = _start_and_batch(auth_client, run_test)

        with patch(
            "simulate.services.alk_simulate_ingestion._dispatch_evaluations_once",
            return_value=True,  # the real function answers a bool the receipt carries
        ) as dispatch:
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "call_metadata": {
                        "harness_evaluations": [
                            {"name": "ride_booked", "passed": False}
                        ]
                    },
                },
                format="json",
            )
        assert resp.status_code == 200, resp.content
        dispatch.assert_called_once()
        _, kwargs = dispatch.call_args
        assert kwargs.get("eval_config_ids") == []

    def test_a_switch_on_receipt_leaves_the_call_awaiting_its_grading_job(
        self, auth_client, run_test
    ):
        """With the switch on and no eval selected, a harness call's
        completion depends on the eval worker running its per-call job: a
        job accepted but not yet executed leaves the call `eval_started`
        without `eval_completed`."""
        run_test.enable_tool_evaluation = True
        run_test.save(update_fields=["enable_tool_evaluation"])
        test_execution_id, call_ids = _start_and_batch(auth_client, run_test)

        with patch(
            "simulate.services.test_executor._run_simulate_evaluations_task.apply_async"
        ):
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "call_metadata": {
                        "harness_evaluations": [
                            {"name": "ride_booked", "passed": False}
                        ]
                    },
                },
                format="json",
            )
        assert resp.status_code == 200, resp.content

        call = CallExecution.objects.get(id=call_ids[0])
        assert call.call_metadata["eval_started"] is True
        assert "eval_completed" not in call.call_metadata

    def test_a_fix_check_run_starts_no_grading_whatever_its_run_test_selects(
        self, auth_client, run_test
    ):
        """A fix grades its check runs only once it has a winner, so a check run's receipt
        takes the short circuit even with the tool-call judge switched on."""
        run_test.enable_tool_evaluation = True
        run_test.save(update_fields=["enable_tool_evaluation"])
        _, call_ids = _start_and_batch(auth_client, run_test)

        with (
            patch(
                "simulate.services.alk_simulate_ingestion.is_fix_check_run",
                return_value=True,
            ),
            patch(
                "simulate.services.alk_simulate_ingestion._dispatch_evaluations_once"
            ) as dispatch,
        ):
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "call_metadata": {
                        "harness_evaluations": [
                            {"name": "ride_booked", "passed": False}
                        ]
                    },
                },
                format="json",
            )
        assert resp.status_code == 200, resp.content
        dispatch.assert_not_called()
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.call_metadata["eval_completed"] is True

    @patch("model_hub.tasks.user_evaluation.trigger_error_localization_for_simulate")
    def test_a_fix_check_run_localizes_no_harness_judgement(
        self, trigger_localizer, auth_client, run_test
    ):
        EvalTemplate.objects.create(
            name="alk-platform-check",
            organization=run_test.organization,
            workspace=run_test.workspace,
            owner="user",
            eval_type="llm",
            output_type_normalized="pass_fail",
        )
        _, call_ids = _start_and_batch(auth_client, run_test)

        with patch(
            "simulate.services.alk_simulate_ingestion.is_fix_check_run",
            return_value=True,
        ):
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "call_metadata": {
                        "harness_evaluations": [
                            {
                                "name": "response_wording",
                                "kind": "eval",
                                "passed": True,
                                "platform_template": "alk-platform-check",
                            }
                        ]
                    },
                },
                format="json",
            )
        assert resp.status_code == 200, resp.content
        trigger_localizer.assert_not_called()

    @patch("model_hub.tasks.user_evaluation.trigger_error_localization_for_simulate")
    def test_platform_judgement_is_linked_to_run_eval_config_and_output(
        self, trigger_localizer, auth_client, run_test
    ):
        template = EvalTemplate.objects.create(
            name="alk-platform-check",
            organization=run_test.organization,
            workspace=run_test.workspace,
            owner="user",
            eval_type="llm",
            output_type_normalized="pass_fail",
        )
        _, call_ids = _start_and_batch(auth_client, run_test)

        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {
                "status": "completed",
                "transcript": _transcript_payload(),
                "call_metadata": {
                    "harness_evaluations": [
                        {
                            "name": "response_wording",
                            "kind": "eval",
                            "passed": True,
                            "reason": "matched the required response",
                            "platform_template": template.name,
                        }
                    ]
                },
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content

        config = SimulateEvalConfig.objects.get(
            run_test=run_test,
            eval_template=template,
            name="response_wording",
        )
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.eval_outputs[str(config.id)] == {
            "name": "response_wording",
            "output": "Passed",
            "output_type": "Pass/Fail",
            "reason": "matched the required response",
            "status": "completed",
            "source": "harness",
            "kind": "eval",
            "platform_template": template.name,
        }
        trigger_localizer.assert_called_once()
        localizer_call = trigger_localizer.call_args.kwargs
        assert localizer_call["eval_template"] == template
        assert localizer_call["call_execution"].id == call.id
        assert localizer_call["eval_config"] == config
        assert localizer_call["value"] == "Passed"
        assert localizer_call["mapping"] == {
            "transcript": (
                "user: Hi, my package is late. Can you check the status?\n"
                "assistant: Of course, let me look that up for you right away.\n"
                "user: Thank you, I appreciate it."
            )
        }
        assert localizer_call["eval_explanation"] == "matched the required response"

    def test_not_applicable_and_inconclusive_results_are_stored_as_neither_pass_nor_fail(
        self, auth_client, run_test
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)
        evaluations = [
            {
                "name": name,
                "kind": "checkpoint",
                "passed": passed,
                "result": result,
                "reason": reason,
            }
            for name, passed, result, reason in (
                ("done", True, "pass", "done"),
                (
                    "noticed",
                    None,
                    "not_applicable",
                    "Not applicable: the caller never asked to cancel.",
                ),
                (
                    "heard",
                    None,
                    "inconclusive",
                    "Inconclusive: the deciding moment cannot be heard.",
                ),
            )
        ]
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {
                "status": "completed",
                "transcript": _transcript_payload(),
                "call_metadata": {"harness_evaluations": evaluations},
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content

        outputs = CallExecution.objects.get(id=call_ids[0]).eval_outputs
        stored = sorted(
            (one["name"], one["output"], one.get("result")) for one in outputs.values()
        )
        assert stored == [
            ("done", "Passed", "pass"),
            ("heard", "Inconclusive", "inconclusive"),
            ("noticed", "Not applicable", "not_applicable"),
        ]

    def test_ingest_computes_metrics_and_duration(self, auth_client, run_test):
        _, call_ids = _start_and_batch(auth_client, run_test)
        call_id = call_ids[0]

        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_id}/result/",
            {"status": "completed", "transcript": _transcript_payload()},
            format="json",
        )
        assert resp.status_code == 200, resp.content

        call = CallExecution.objects.get(id=call_id)
        assert call.status == CallExecution.CallStatus.COMPLETED
        # Transcript persisted.
        assert CallTranscript.objects.filter(call_execution=call).count() == 3
        # Metrics recomputed server-side from the transcript.
        cmd = call.conversation_metrics_data or {}
        assert cmd.get("turn_count") == 1  # one assistant/bot turn
        assert cmd.get("message_count") == 3
        assert call.user_wpm is not None and call.user_wpm > 0
        # Duration backfilled from the last transcript offset (15000 ms).
        assert call.duration_seconds == 15

    def test_ingest_persists_stereo_recording_url_and_serializer_surfaces_it(
        self, auth_client, run_test
    ):
        """A LiveKit result PATCH carrying stereo_recording_url lands on the model
        and surfaces through CallExecutionDetailSerializer as recordings['stereo']."""
        from simulate.serializers.test_execution import (
            CallExecutionDetailSerializer,
        )

        _, call_ids = _start_and_batch(auth_client, run_test)
        call_id = call_ids[0]
        stereo_url = "https://cdn.example.com/stereo.wav"

        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_id}/result/",
            {
                "status": "completed",
                "transcript": _transcript_payload(),
                "stereo_recording_url": stereo_url,
                "provider_call_data": {"livekit": {"room": "alk-room"}},
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content

        call = CallExecution.objects.get(id=call_id)
        assert call.stereo_recording_url == stereo_url

        recordings = CallExecutionDetailSerializer(
            context={"detail_mode": True}
        ).get_recordings(call)
        assert recordings["stereo"] == stereo_url

    @pytest.mark.parametrize("direction", ["inbound", "outbound"])
    def test_ingest_twilio_result_keeps_provider_and_surfaces_call(
        self, auth_client, run_test, direction
    ):
        """A Twilio result for a call that already happened is stored under its
        own provider key, not re-keyed under livekit, and its transcript, status
        and recording read back through the detail serializer in either
        direction."""
        from simulate.serializers.test_execution import (
            CallExecutionDetailSerializer,
        )

        _, call_ids = _start_and_batch(auth_client, run_test)
        call_id = call_ids[0]
        provider_data = {"twilio": {"sid": "CA" + "0" * 32, "status": "completed"}}
        recording_url = "https://cdn.example.com/twilio-call.wav"
        transcript = _transcript_payload()

        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_id}/result/",
            {
                "status": "completed",
                "transcript": transcript,
                "recording_url": recording_url,
                "provider_call_data": provider_data,
                "call_metadata": {"call_direction": direction},
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content

        call = CallExecution.objects.get(id=call_id)
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert call.provider_call_data == provider_data

        serializer = CallExecutionDetailSerializer(context={"detail_mode": True})
        assert serializer.get_provider(call) == "twilio"
        assert serializer.get_recordings(call) == {"combined": recording_url}
        assert [
            (row["speaker_role"], row["content"])
            for row in serializer.get_transcript(call)
        ] == [(seg["speaker_role"], seg["content"]) for seg in transcript]

    def test_voice_ingest_emits_voice_call_billing_once(self, auth_client, run_test):
        """A completed voice call charges once through TestExecutor._deduct_call_cost
        (the same path native voice uses to emit the VOICE_CALL usage event); a
        re-ingest of the same result must not double-charge."""
        _, call_ids = _start_and_batch(auth_client, run_test)
        call_id = call_ids[0]
        body = {
            "status": "completed",
            "transcript": _transcript_payload(),
            "result_digest": "sha256:" + "d" * 64,
        }

        with patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct:
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call_id}/result/", body, format="json"
            )
            assert resp.status_code == 200, resp.content
            assert deduct.call_count == 1
            assert str(deduct.call_args[0][0].id) == str(call_id)

            # Re-ingest of the same terminal result must not charge again.
            resp2 = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call_id}/result/", body, format="json"
            )
            assert resp2.status_code == 200, resp2.content
            assert deduct.call_count == 1

        call = CallExecution.objects.get(id=call_id)
        assert (call.call_metadata or {}).get("cost_deducted") is True
        assert call.duration_seconds == 15

    def test_hosted_rerun_reset_clears_batch_claim_for_readoption(
        self, auth_client, run_test
    ):
        """The hosted rerun reset must clear call_metadata['alk_batch_claimed'] so
        /batch re-adopts the row. reset_to_default leaves it — which made hosted
        reruns 400 ('failed, no transcript'); the module-level reset clears it."""
        from simulate.services.alk_simulate_ingestion import (
            HOSTED_RUNNER_RESULT_SINK,
            create_alk_sim_call_execution_batch,
        )
        from simulate.views.run_test import _reset_for_hosted_rerun

        te_id, call_ids = _start_and_batch(auth_client, run_test)
        execution = SimTestExecution.objects.get(id=te_id)
        call = CallExecution.objects.get(id=call_ids[0])
        # First run finished: the row is terminal AND still claimed by /batch.
        assert (call.call_metadata or {}).get("alk_batch_claimed") is True
        call.status = CallExecution.CallStatus.COMPLETED
        call.save(update_fields=["status"])

        _reset_for_hosted_rerun(execution, call)

        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.PENDING
        assert "alk_batch_claimed" not in (call.call_metadata or {})
        assert call.call_metadata["result_sink"] == HOSTED_RUNNER_RESULT_SINK

        # /batch now re-adopts the reset row instead of raising nothing-to-create.
        batch = create_alk_sim_call_execution_batch(execution)
        assert str(call.id) in [str(cid) for cid in batch.call_execution_ids]

    def test_ingest_writes_token_usage_from_provider_data(self, auth_client, run_test):
        _, call_ids = _start_and_batch(auth_client, run_test)
        call_id = call_ids[0]

        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_id}/result/",
            {
                "status": "completed",
                "transcript": _transcript_payload(),
                "provider_call_data": {
                    "vapi": {
                        "usage": {
                            "llm": {
                                "prompt_tokens": 1200,
                                "completion_tokens": 450,
                                "total_tokens": 1650,
                            }
                        }
                    }
                },
                "costs": {"cost_cents": 16},
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content

        call = CallExecution.objects.get(id=call_id)
        cmd = call.conversation_metrics_data or {}
        assert cmd.get("input_tokens") == 1200
        assert cmd.get("output_tokens") == 450
        assert cmd.get("total_tokens") == 1650
        assert call.cost_cents == 16

    def test_retell_total_only_tokens(self, auth_client, run_test):
        _, call_ids = _start_and_batch(auth_client, run_test)
        call_id = call_ids[0]

        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_id}/result/",
            {
                "status": "completed",
                "transcript": _transcript_payload(),
                "provider_call_data": {
                    "retell": {"usage": {"llm": {"total_tokens": 1500}}}
                },
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content

        cmd = CallExecution.objects.get(id=call_id).conversation_metrics_data or {}
        assert cmd.get("total_tokens") == 1500
        assert cmd.get("input_tokens") is None

    def test_retell_result_resolves_speaker_roles_through_the_retell_maps(
        self, auth_client, run_test
    ):
        """A hosted Retell result stores provider_call_data['retell']; the transcript
        the UI renders must resolve through the Retell maps, not fall back to VAPI
        with an unknown-provider error. Direction defaults to outbound."""
        from simulate.serializers.test_execution import (
            CallExecutionDetailSerializer,
        )
        from simulate.utils.speaker_roles import SpeakerRoleResolver
        from tracer.models.observability_provider import ProviderChoices

        _, call_ids = _start_and_batch(auth_client, run_test)
        call_id = call_ids[0]
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_id}/result/",
            {
                "status": "completed",
                "transcript": _transcript_payload(),
                "provider_call_data": {"retell": {"call_id": "call_abc"}},
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content
        call = CallExecution.objects.get(id=call_id)
        assert (
            SpeakerRoleResolver.detect_provider(call.provider_call_data)
            == ProviderChoices.RETELL
        )
        with patch("simulate.utils.speaker_roles.logger") as resolver_log:
            rows = CallExecutionDetailSerializer(
                context={"detail_mode": True}
            ).get_transcript(call)
        resolver_log.error.assert_not_called()
        # Outbound: the tested agent speaks as "assistant", the simulator as "user".
        assert [row["speaker_role"] for row in rows] == ["user", "assistant", "user"]

    def test_an_actor_turn_in_a_result_keeps_who_spoke_it(self, auth_client, run_test):
        from simulate.models import CallTranscriptActor
        from simulate.serializers.test_execution import (
            CallExecutionDetailSerializer,
        )

        _, call_ids = _start_and_batch(auth_client, run_test)
        call_id = call_ids[0]
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_id}/result/",
            {
                "status": "completed",
                "transcript": [
                    *_transcript_payload()[:2],
                    {
                        "speaker_role": "actor",
                        "speaker_name": "Rowan",
                        "content": "Add a stop.",
                        "start_time_ms": 11500,
                        "end_time_ms": 11900,
                    },
                ],
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content
        call = CallExecution.objects.get(id=call_id)
        assert list(
            CallTranscriptActor.objects.filter(
                transcript__call_execution=call
            ).values_list("speaker_name", flat=True)
        ) == ["Rowan"]
        rows = CallExecutionDetailSerializer(
            context={"detail_mode": True}
        ).get_transcript(call)
        assert [(row["speaker_role"], row["speaker_name"]) for row in rows][-1] == (
            "actor",
            "Rowan",
        )

    def test_retell_inbound_result_swaps_speaker_roles(self, auth_client, run_test):
        """Same hosted Retell result, inbound direction: the simulator placed the
        call, so the raw 'assistant' turns are the simulator and 'user' turns are
        the tested agent. The Retell inbound map must do the swap."""
        from simulate.serializers.test_execution import (
            CallExecutionDetailSerializer,
        )

        _, call_ids = _start_and_batch(auth_client, run_test)
        call_id = call_ids[0]
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_id}/result/",
            {
                "status": "completed",
                "transcript": _transcript_payload(),
                "provider_call_data": {"retell": {"call_id": "call_abc"}},
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content
        call = CallExecution.objects.get(id=call_id)
        call.call_metadata = {**(call.call_metadata or {}), "call_direction": "inbound"}
        call.save(update_fields=["call_metadata"])
        with patch("simulate.utils.speaker_roles.logger") as resolver_log:
            rows = CallExecutionDetailSerializer(
                context={"detail_mode": True}
            ).get_transcript(call)
        resolver_log.error.assert_not_called()
        assert [row["speaker_role"] for row in rows] == [
            "assistant",
            "user",
            "assistant",
        ]

    def test_reingest_preserves_csat(self, auth_client, run_test):
        _, call_ids = _start_and_batch(auth_client, run_test)
        call_id = call_ids[0]
        body = {
            "status": "completed",
            "transcript": _transcript_payload(),
            "result_digest": "sha256:" + "d" * 64,
        }

        first = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_id}/result/", body, format="json"
        )
        assert first.status_code == 200

        # Simulate the async CSAT task having written a score.
        call = CallExecution.objects.get(id=call_id)
        cmd = dict(call.conversation_metrics_data or {})
        cmd["csat_score"] = 6.0
        call.conversation_metrics_data = cmd
        call.overall_score = 6.0
        call.save(update_fields=["conversation_metrics_data", "overall_score"])

        # A second idempotent ingest must not wipe csat_score.
        second = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_id}/result/", body, format="json"
        )
        assert second.status_code == 200
        cmd = CallExecution.objects.get(id=call_id).conversation_metrics_data or {}
        assert cmd.get("csat_score") == 6.0

    def test_unknown_call_returns_404(self, auth_client):
        unknown = "00000000-0000-4000-8000-0000deadbeef"
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{unknown}/result/",
            {"status": "completed"},
            format="json",
        )
        assert resp.status_code == 404
        assert resp.json()["status"] is False


# ---------------------------------------------------------------------------
# recording upload
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestRecordingUpload:
    @pytest.mark.parametrize("route", ["recording/", "recording.json"])
    def test_multipart_upload_persists_recording(self, auth_client, run_test, route):
        _, call_ids = _start_and_batch(auth_client, run_test)
        call_id = call_ids[0]

        from unittest.mock import MagicMock

        from django.core.files.uploadedfile import SimpleUploadedFile

        audio = SimpleUploadedFile(
            "combined.wav", b"RIFFfakewavdata", content_type="audio/wav"
        )

        fake_client = MagicMock()
        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=fake_client,
            ),
            patch(
                "simulate.services.alk_simulate_ingestion.get_object_url",
                return_value="https://storage.example.com/fi-content/alk-sim/recordings/x.wav",
            ),
        ):
            resp = auth_client.post(
                f"{ALK_BASE}/call-executions/{call_id}/{route}",
                {"file": audio, "filename": "combined.wav"},
                format="multipart",
            )

        assert resp.status_code == 200, resp.content
        result = resp.json()["result"]
        assert result["recording_url"].endswith(".wav")
        assert result["object_key"].startswith("alk-sim/recordings/")
        call = CallExecution.objects.get(id=call_id)
        assert call.recording_url == result["recording_url"]
        assert call.recording_available is True
        # Bytes were written to the upload bucket via the storage client.
        fake_client.put_object.assert_called_once()

    @pytest.mark.django_db(transaction=True)
    # Spellings Django routes to the recording view: it removes the mount
    # from the path exactly as given, so under "/mounted/" the route keeps
    # its own leading slash.
    @pytest.mark.parametrize(
        ("mount", "prefix"),
        [("/mounted", "/mounted"), ("/mounted/", "/mounted/")],
    )
    def test_mounted_upload_reaches_storage_without_a_tracing_body_read(
        self, auth_client, run_test, settings, monkeypatch, mount, prefix
    ):
        import asyncio
        from unittest.mock import ANY, AsyncMock

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.core.handlers.asgi import ASGIHandler
        from django.test import AsyncRequestFactory
        from opentelemetry.trace import INVALID_SPAN_CONTEXT

        from simulate.views.alk_recording_upload_asgi import RecordingBodyLimit
        from tfc.telemetry.middleware import OTelContextMiddleware

        _, call_ids = _start_and_batch(auth_client, run_test)
        route = f"{ALK_BASE}/call-executions/{call_ids[0]}/recording/"
        audio = b"RIFFsample"
        settings.INTERNAL_API_SECRET = "recording-test"
        settings.OTEL_CAPTURE_REQUEST_BODY = True
        settings.MIDDLEWARE = ["tfc.telemetry.middleware.OTelContextMiddleware"]
        request = AsyncRequestFactory(root_path=mount).post(
            prefix + route,
            {"file": SimpleUploadedFile("call.wav", audio)},
            headers={"Authorization": "Bearer recording-test"},
        )
        events = asyncio.Queue()
        events.put_nowait({"type": "http.request", "body": request.read()})
        send = AsyncMock()
        captured = []
        capture = OTelContextMiddleware._capture_request

        def observe_capture(middleware, span, incoming):
            capture(middleware, span, incoming)
            captured.append((incoming.path_info, incoming._read_started))

        monkeypatch.setattr(OTelContextMiddleware, "_capture_request", observe_capture)
        stored = []

        def put_object(*, data, length, **kwargs):
            stored.append(data.read(length))

        with (
            patch("opentelemetry.trace.get_current_span") as current_span,
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client"
            ) as get_client,
            patch(
                "simulate.services.alk_simulate_ingestion.get_object_url",
                return_value="https://storage.example.test/call.wav",
            ),
        ):
            span = current_span.return_value
            span.is_recording.return_value = True
            # The tracing SDK, when active in the worker, reads the current
            # span's context as the parent of every new span (the database
            # query spans included), so the stand-in reports no parent.
            span.get_span_context.return_value = INVALID_SPAN_CONTEXT
            get_client.return_value.put_object.side_effect = put_object
            app = RecordingBodyLimit(ASGIHandler())
            asyncio.run(app(request.scope, events.get, send))

        assert captured == [(route, False)]
        span.set_attribute.assert_any_call("http.request.headers", ANY)
        assert send.await_args_list[0].args[0]["status"] == 200
        assert stored == [audio]
        assert request.scope["root_path"] == mount
        assert request.scope["path"] == prefix + route

    def test_file_limit_still_applies_within_the_framing_allowance(
        self, auth_client, run_test, monkeypatch
    ):
        from django.core.files.uploadedfile import SimpleUploadedFile

        _, call_ids = _start_and_batch(auth_client, run_test)
        monkeypatch.setenv("ALK_MAX_RECORDING_UPLOAD_MB", "0")
        target = "simulate.views.alk_simulate_ingestion.store_alk_recording"
        with patch(target) as store:
            response = auth_client.post(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/recording/",
                {"file": SimpleUploadedFile("call.wav", b"abc")},
                format="multipart",
            )
        assert response.status_code == 400
        assert "0 MB limit" in str(response.json())
        store.assert_not_called()

    def test_hashes_in_chunks_then_stores_the_rewound_file(
        self, auth_client, run_test, monkeypatch
    ):
        import hashlib
        from unittest.mock import Mock

        from django.core.files.uploadedfile import (
            SimpleUploadedFile,
            TemporaryUploadedFile,
        )

        _, call_ids = _start_and_batch(auth_client, run_test)
        chunk_size = 1024**2
        content = b"r" * chunk_size + b"end"
        reads = []

        def read_chunk(upload, size=-1):
            assert size == chunk_size
            data = upload.file.read(size)
            reads.append((upload, len(data)))
            return data

        def put_object(*, data, length, **kwargs):
            assert data is reads[0][0]
            assert isinstance(data, TemporaryUploadedFile)
            assert length == len(content) and data.tell() == 0
            assert data.file.read(length) == content

        monkeypatch.setattr(TemporaryUploadedFile, "read", read_chunk)
        storage = Mock()
        storage.put_object.side_effect = put_object
        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.alk_simulate_ingestion.get_object_url",
                return_value="https://storage.example.test/call.wav",
            ),
        ):
            response = auth_client.post(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/recording/",
                {
                    "file": SimpleUploadedFile("call.wav", content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                },
                format="multipart",
            )

        assert response.status_code == 200, response.content
        assert [count for _, count in reads if count] == [chunk_size, 3]
        storage.put_object.assert_called_once()

    def test_recording_checksum_is_verified_and_duplicate_upload_is_idempotent(
        self, auth_client, run_test
    ):
        import hashlib
        from unittest.mock import MagicMock

        from django.core.files.uploadedfile import SimpleUploadedFile

        _, call_ids = _start_and_batch(auth_client, run_test)
        endpoint = f"{ALK_BASE}/call-executions/{call_ids[0]}/recording/"
        content = b"RIFFdurable-audio-evidence"
        digest = hashlib.sha256(content).hexdigest()
        fake_client = MagicMock()
        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=fake_client,
            ),
            patch(
                "simulate.services.alk_simulate_ingestion.get_object_url",
                return_value="https://storage.example.com/recording.wav",
            ),
        ):
            first = auth_client.post(
                endpoint,
                {
                    "file": SimpleUploadedFile("call.wav", content),
                    "filename": "call.wav",
                    "sha256": digest,
                },
                format="multipart",
            )
            retry = auth_client.post(
                endpoint,
                {
                    "file": SimpleUploadedFile("call.wav", content),
                    "filename": "call.wav",
                    "sha256": "sha256:" + digest,
                },
                format="multipart",
            )

        assert first.status_code == retry.status_code == 200
        assert first.json()["result"] == retry.json()["result"]
        fake_client.put_object.assert_called_once()
        call = CallExecution.objects.get(id=call_ids[0])
        assert (
            call.call_metadata["alk_recording_artifacts"]["combined"]["sha256"]
            == digest
        )

        stereo_content = b"RIFFdifferent-stereo-evidence"
        stereo_digest = hashlib.sha256(stereo_content).hexdigest()
        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=fake_client,
            ),
            patch(
                "simulate.services.alk_simulate_ingestion.get_object_url",
                return_value="https://storage.example.com/stereo.wav",
            ),
        ):
            stereo = auth_client.post(
                endpoint,
                {
                    "file": SimpleUploadedFile("stereo.wav", stereo_content),
                    "sha256": stereo_digest,
                    "kind": "stereo",
                },
                format="multipart",
            )
        assert stereo.status_code == 200
        call.refresh_from_db()
        assert call.stereo_recording_url == "https://storage.example.com/stereo.wav"
        assert (
            call.call_metadata["alk_recording_artifacts"]["stereo"]["sha256"]
            == stereo_digest
        )

        mismatch = auth_client.post(
            endpoint,
            {
                "file": SimpleUploadedFile("call.wav", b"different"),
                "sha256": digest,
            },
            format="multipart",
        )
        assert mismatch.status_code == 400
        assert "sha256" in str(mismatch.json()).lower()

    def test_missing_file_returns_400(self, auth_client, run_test):
        _, call_ids = _start_and_batch(auth_client, run_test)
        resp = auth_client.post(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/recording/",
            {},
            format="multipart",
        )
        assert resp.status_code == 400
        assert resp.json()["status"] is False


# ---------------------------------------------------------------------------
# Hosted runner (chat / TEXT mode)
# ---------------------------------------------------------------------------


@pytest.fixture
def text_agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="ALK Chat Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="",
        inbound=True,
        description="Chat agent under test for the hosted runner",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def text_run_test(
    db, organization, workspace, text_agent_definition, scenario, simulator_agent
):
    rt = RunTest.objects.create(
        name="ALK Chat Run Test",
        description="Chat run for the hosted runner",
        agent_definition=text_agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestTextModeIngestion:
    def test_batch_creates_text_call(self, auth_client, text_run_test, scenario):
        te_id, call_ids = _start_and_batch(auth_client, text_run_test)
        assert len(call_ids) == 1

        call = CallExecution.objects.get(id=call_ids[0])
        assert call.simulation_call_type == CallExecution.SimulationCallType.TEXT
        assert call.call_metadata["call_channel"] == "chat"
        assert call.call_metadata["external_runner"] == "alk"

    def test_text_result_ingest_writes_chat_messages(self, auth_client, text_run_test):
        from simulate.models.chat_message import ChatMessageModel

        _, call_ids = _start_and_batch(auth_client, text_run_test)
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {"status": "completed", "transcript": _transcript_payload()},
            format="json",
        )
        assert resp.status_code == 200, resp.content

        call = CallExecution.objects.get(id=call_ids[0])
        assert call.status == CallExecution.CallStatus.COMPLETED
        # Chat runs render from ChatMessage (not voice CallTranscript).
        chat_rows = ChatMessageModel.objects.filter(call_execution=call)
        assert chat_rows.count() == 3
        assert CallTranscript.objects.filter(call_execution=call).count() == 0
        # turn_count = number of ASSISTANT rows (one agent turn in the fixture).
        cmd = call.conversation_metrics_data or {}
        assert cmd.get("turn_count") == 1

    def test_text_result_ingest_keeps_the_receipt_times_on_chat_messages(
        self, auth_client, text_run_test
    ):
        from datetime import UTC, datetime, timedelta

        from simulate.models.chat_message import ChatMessageModel

        started = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        _, call_ids = _start_and_batch(auth_client, text_run_test)
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {
                "status": "completed",
                "started_at": started.isoformat(),
                "ended_at": (started + timedelta(seconds=10)).isoformat(),
                "duration_seconds": 10,
                "transcript": [
                    {"speaker_role": "user", "content": "Where is my order?"},
                    {"speaker_role": "assistant", "content": "It ships today."},
                    {"speaker_role": "user", "content": "Can I change the address?"},
                    {"speaker_role": "assistant", "content": "Yes, done."},
                ],
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content

        call = CallExecution.objects.get(id=call_ids[0])
        assert call.started_at == started
        assert call.duration_seconds == 10
        rows = list(
            ChatMessageModel.objects.filter(call_execution=call).order_by("created_at")
        )
        # The transcript carries no per-message offsets, so each message is one
        # second after the previous one, starting at the receipt's start time.
        assert [(r.role, r.messages, r.created_at) for r in rows] == [
            ("user", ["Where is my order?"], started),
            ("assistant", ["It ships today."], started + timedelta(seconds=1)),
            ("user", ["Can I change the address?"], started + timedelta(seconds=2)),
            ("assistant", ["Yes, done."], started + timedelta(seconds=3)),
        ]

        detail = auth_client.get(f"/simulate/call-executions/{call.id}/")
        assert detail.status_code == 200, detail.content
        body = detail.json()
        body = body.get("result", body)
        assert body["start_time"].startswith("2026-01-02T03:04:05")
        assert body["duration_seconds"] == 10
        assert body["duration"] == 3.0

    def test_text_result_ingest_places_chat_messages_at_their_receipt_offsets(
        self, auth_client, text_run_test
    ):
        from datetime import UTC, datetime, timedelta

        from simulate.models.chat_message import ChatMessageModel

        started = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        _, call_ids = _start_and_batch(auth_client, text_run_test)
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {
                "status": "completed",
                "started_at": started.isoformat(),
                "ended_at": (started + timedelta(seconds=15)).isoformat(),
                "transcript": _transcript_payload(),
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content

        rows = ChatMessageModel.objects.filter(call_execution_id=call_ids[0]).order_by(
            "created_at"
        )
        assert [(r.role, r.created_at) for r in rows] == [
            ("user", started),
            ("assistant", started + timedelta(seconds=6)),
            ("user", started + timedelta(seconds=12)),
        ]

    @pytest.mark.parametrize("ambient", ["other_workspace", "no_workspace"])
    def test_chat_times_are_written_back_whatever_the_workspace_context(
        self, auth_client, text_run_test, organization, user, ambient
    ):
        from datetime import UTC, datetime, timedelta

        from accounts.models.workspace import Workspace
        from simulate.models.chat_message import ChatMessageModel
        from simulate.services.alk_simulate_ingestion import (
            _store_alk_chat_messages,
        )
        from tfc.middleware.workspace_context import (
            clear_workspace_context,
            workspace_context,
        )

        started = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        _, call_ids = _start_and_batch(auth_client, text_run_test)
        CallExecution.objects.filter(id=call_ids[0]).update(
            started_at=started, ended_at=started + timedelta(seconds=15)
        )
        call = CallExecution.objects.get(id=call_ids[0])
        other = Workspace.objects.create(
            name="Another Workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )

        # Even a pre-existing row on this same call is outside the write-back.
        existing = ChatMessageModel.objects.create(
            role="user",
            session_id="existing",
            call_execution=call,
            workspace=text_run_test.workspace,
            organization=organization,
        )

        # A worker ingesting under another workspace's context, or none, must
        # still write the transcript's times onto the rows it just created.
        if ambient == "other_workspace":
            with workspace_context(other, organization=organization):
                _store_alk_chat_messages(call, _transcript_payload())
        else:
            clear_workspace_context()
            _store_alk_chat_messages(call, _transcript_payload())

        rows = ChatMessageModel.no_workspace_objects.filter(
            call_execution_id=call.id
        ).order_by("created_at")
        assert rows.get(pk=existing.pk).created_at == existing.created_at
        assert [
            (r.role, r.workspace_id, r.created_at) for r in rows.exclude(pk=existing.pk)
        ] == [
            ("user", text_run_test.workspace_id, started),
            ("assistant", text_run_test.workspace_id, started + timedelta(seconds=6)),
            ("user", text_run_test.workspace_id, started + timedelta(seconds=12)),
        ]

    def test_text_result_ingest_keeps_chat_messages_inside_the_call(
        self, auth_client, text_run_test
    ):
        from datetime import UTC, datetime, timedelta

        from simulate.models.chat_message import ChatMessageModel

        started = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        _, call_ids = _start_and_batch(auth_client, text_run_test)
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {
                "status": "completed",
                "started_at": started.isoformat(),
                "ended_at": (started + timedelta(seconds=6)).isoformat(),
                "duration_seconds": 6,
                "transcript": _transcript_payload(),
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content

        call = CallExecution.objects.get(id=call_ids[0])
        assert (call.started_at, call.ended_at, call.duration_seconds) == (
            started,
            started + timedelta(seconds=6),
            6,
        )
        rows = ChatMessageModel.objects.filter(call_execution=call).order_by(
            "created_at"
        )
        # The final turn exceeds the end. Reserve the preceding microsecond
        # for its neighbor, so readers ordering by created_at see both in order.
        assert [(r.role, r.created_at) for r in rows] == [
            ("user", started),
            ("assistant", started + timedelta(seconds=6) - timedelta.resolution),
            ("user", started + timedelta(seconds=6)),
        ]

    @pytest.mark.parametrize(
        ("offsets", "stored_us", "display_ms"),
        [
            ([10**17, 10**17], [9_999_999, 10_000_000], [10000, 10000]),
            ([1000, None, 8000], [1_000_000, 1_000_000, 8_000_000], [1000, None, 8000]),
        ],
    )
    def test_result_preserves_bounded_anchors(
        self, auth_client, text_run_test, offsets, stored_us, display_ms
    ):
        from datetime import UTC, datetime, timedelta

        from simulate.serializers.chat_message import ChatMessageSerializer

        started = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        ended = started + timedelta(seconds=10)
        _, call_ids = _start_and_batch(auth_client, text_run_test)
        response = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {
                "status": "completed",
                "started_at": started.isoformat(),
                "ended_at": ended.isoformat(),
                "duration_seconds": 7,
                "transcript": [
                    {
                        "speaker_role": "assistant" if i % 2 else "user",
                        "content": f"turn {i}",
                        **({"start_time_ms": ms} if ms is not None else {}),
                    }
                    for i, ms in enumerate(offsets)
                ],
            },
            format="json",
        )
        assert response.status_code == 200, response.content
        call = CallExecution.objects.get(pk=call_ids[0])
        assert call.duration_seconds == 7
        rows = call.chat_messages.order_by("receipt_ordinal")
        assert [r.created_at - started for r in rows] == [
            timedelta(microseconds=us) for us in stored_us
        ]
        detail = ChatMessageSerializer(rows, many=True).data
        assert [row["start_time_ms"] for row in detail] == display_ms

    @pytest.fixture
    def result_detail(self, auth_client, text_run_test):
        def submit(payload):
            _, (call_id,) = _start_and_batch(auth_client, text_run_test)
            csat = "simulate.utils.chat_simulation._calculate_csat_score"
            with patch(csat, return_value=8):
                response = auth_client.patch(
                    f"{ALK_BASE}/call-executions/{call_id}/result/",
                    {"status": "completed", **payload},
                    format="json",
                )
            assert response.status_code == 200, response.content
            response = auth_client.get(f"/simulate/v3/call-executions/{call_id}/")
            assert response.status_code == 200, response.content
            data = response.json()
            return call_id, data.get("result", data)

        return submit

    def test_direct_result_detail_timeline(self, result_detail):
        from pathlib import Path

        from simulate.selectors.agent_fix import _reply_latencies

        provider = {
            "tool_calls": [
                {"id": "after", "actor_id": "worker", "start_time_ms": 12000},
                {
                    "id": "lookup",
                    "started_at_seconds": "10.5",
                    "completed_at_seconds": 10.9,
                },
            ]
        }
        transcript = [
            {"speaker_role": "assistant", "content": "start", "start_time_ms": 0},
            {"speaker_role": "user", "content": "question", "start_time_ms": 9000},
            {
                "speaker_role": "tool_calls",
                "content": "planning",
                "start_time_ms": 10200,
            },
            {"speaker_role": "assistant", "content": "reply", "start_time_ms": 11000},
        ]
        call_id, detail = result_detail(
            {
                "started_at": "2026-01-02T03:04:05Z",
                "ended_at": "2026-01-02T03:04:15Z",
                "duration_seconds": 11,
                "call_metadata": {"harness_outcome_status": "passed"},
                "transcript": transcript,
                "provider_call_data": provider,
            }
        )
        # Normalize only generated IDs and unrelated fields. The drawer test reads
        # this same view of the response, including any competing timing aliases.
        fixture_path = Path(__file__).with_name("text_receipt_timeline.json")
        fixture = json.loads(fixture_path.read_text())["directAlk"]
        timing = {
            "start_time_ms",
            "end_time_ms",
            "start_time_seconds",
            "end_time_seconds",
            "started_at_seconds",
            "completed_at_seconds",
            "observed_start_time_ms",
        }
        nested = {"transcript", "function_calls"}
        projected = {k: detail[k] for k in fixture if k not in nested}
        projected["transcript"] = [
            {
                "id": row["messages"][0],
                **{k: row[k] for k in timing & row.keys()},
                **({"content": row["content"]} if len(row["content"]) > 1 else {}),
            }
            for row in detail["transcript"]
        ]
        projected["function_calls"] = [
            {k: row[k] for k in (timing | {"id", "kind"}) & row.keys()}
            for row in detail["function_calls"]
        ]
        assert projected == fixture
        stored = CallExecution.objects.get(pk=call_id)
        assert stored.provider_call_data["livekit"] == provider
        assert _reply_latencies([stored])[stored.pk] == 2000

    @pytest.mark.parametrize("duration", [None, 0])
    def test_direct_elapsed_span_is_not_reported_duration(
        self, result_detail, duration
    ):
        transcript = [
            {"speaker_role": "user", "content": "question", "start_time_ms": 0},
            {"speaker_role": "assistant", "content": "reply", "start_time_ms": 200},
        ]
        _, detail = result_detail(
            {
                "started_at": "2026-01-02T03:04:05Z",
                "ended_at": "2026-01-02T03:04:05.400Z",
                "call_metadata": {"harness_outcome_status": "passed"},
                "transcript": transcript,
                **({"duration_seconds": duration} if duration is not None else {}),
            }
        )
        assert detail["duration_seconds"] == 0
        # The call's window (0.4 s) when no duration was reported; an explicit
        # zero is a reported duration, so the message span (0.2 s) is kept.
        assert detail["duration"] == (0.4 if duration is None else 0.2)
        assert detail["reported_duration_ms"] == duration
        assert detail["text_timeline_source"] == "alk_result"

    def test_pending_rerun_is_not_read_as_a_direct_result(
        self, result_detail, auth_client
    ):
        from datetime import UTC, datetime

        from simulate.models.chat_message import ChatMessageModel
        from simulate.services.alk_simulate_ingestion import (
            PREALLOCATED_CALL_METADATA_KEYS,
        )
        from simulate.services.call_rerun import clear_call_for_rerun
        from simulate.utils.chat_timeline import text_timeline_source

        transcript = [
            {"speaker_role": "user", "content": "question", "start_time_ms": 0},
            {"speaker_role": "assistant", "content": "reply", "start_time_ms": 12000},
        ]
        call_id, detail = result_detail(
            {
                "started_at": "2026-01-02T03:04:05Z",
                "ended_at": "2026-01-02T03:04:15Z",
                "call_metadata": {"harness_outcome_status": "passed"},
                "transcript": transcript,
            }
        )
        assert detail["text_timeline_source"] == "alk_result"
        assert [turn["start_time_ms"] for turn in detail["transcript"]] == [0, 10000]
        call = CallExecution.objects.get(pk=call_id)
        prior_messages = [
            {
                "role": row.role,
                "messages": row.messages,
                "content": row.content,
                "session_id": row.session_id,
                "organization_id": row.organization_id,
                "workspace_id": row.workspace_id,
                "receipt_ordinal": row.receipt_ordinal,
                "created_at": row.created_at,
            }
            for row in call.chat_messages.order_by("receipt_ordinal", "pk")
        ]
        assert len(prior_messages) == 2
        clear_call_for_rerun(call, keep_metadata_keys=PREALLOCATED_CALL_METADATA_KEYS)
        call.refresh_from_db()
        # The call keeps its runner marker and clears earlier chat rows, with no
        # result, receipt or times until the new attempt reports.
        assert call.call_metadata.get("external_runner") == "alk"
        assert call.ended_at is None
        assert call.chat_messages.count() == 0
        response = auth_client.get(f"/simulate/v3/call-executions/{call_id}/")
        assert response.status_code == 200, response.content
        data = response.json()
        detail = data.get("result", data)
        assert detail["text_timeline_source"] is None
        assert detail["transcript"] == []
        # Even if stored chat rows are present while ended_at is None, the open
        # call is read as stored and not projected again over an open-ended window.
        for saved in prior_messages:
            created_at = saved.pop("created_at")
            row = ChatMessageModel.no_workspace_objects.create(
                call_execution=call, **saved
            )
            ChatMessageModel.no_workspace_objects.filter(pk=row.pk).update(
                created_at=created_at
            )
        response = auth_client.get(f"/simulate/v3/call-executions/{call_id}/")
        assert response.status_code == 200, response.content
        data = response.json()
        detail = data.get("result", data)
        assert detail["text_timeline_source"] is None
        assert [turn["start_time_ms"] for turn in detail["transcript"]] == [0, 10000]
        # An older finished result with only the runner marker is still direct.
        finished = SimpleNamespace(
            simulation_call_type="text",
            call_metadata={"external_runner": "alk"},
            ended_at=datetime(2026, 1, 2, 3, 4, 15, tzinfo=UTC),
        )
        assert text_timeline_source(finished) == "alk_result"

    def test_unavailable_receipt_duration_keeps_detail_readable(
        self, result_detail, auth_client
    ):
        metadata = {
            "harness_outcome_status": "passed",
            "hosted_harness_receipt": {"call": {"duration_ms": "unavailable"}},
        }
        call_id, detail = result_detail(
            {
                "duration_seconds": 11,
                "transcript": [{"speaker_role": "user", "content": "Still readable"}],
                "call_metadata": metadata,
            }
        )
        # A direct result uses the explicit PATCH duration, not receipt metadata.
        assert detail["reported_duration_ms"] == 11000
        # A stored hosted receipt with an invalid duration has no exact measurement.
        CallExecution.objects.filter(pk=call_id).update(call_metadata=metadata)
        response = auth_client.get(f"/simulate/v3/call-executions/{call_id}/")
        assert response.status_code == 200, response.content
        data = response.json()
        detail = data.get("result", data)
        assert detail["text_timeline_source"] == "hosted_receipt"
        assert detail["reported_duration_ms"] is None
        assert detail["duration_seconds"] == 11
        assert detail["transcript"][0]["messages"] == ["Still readable"]

    def test_text_result_ingest_folds_tool_calls_into_agent_turn(
        self, auth_client, text_run_test
    ):
        from simulate.models.chat_message import ChatMessageModel

        _, call_ids = _start_and_batch(auth_client, text_run_test)
        transcript = [
            {"speaker_role": "user", "content": "My order A1 arrived damaged."},
            {
                "speaker_role": "tool_calls",
                "content": 'lookup_order({"order_id": "A1"})',
                "tool_calls": [
                    {
                        "id": "c1",
                        "name": "lookup_order",
                        "arguments": {"order_id": "A1"},
                    }
                ],
            },
            {
                "speaker_role": "tool_call_result",
                "content": "order A1: eligible for refund",
                "tool_call_id": "c1",
            },
            {"speaker_role": "assistant", "content": "You're eligible — refund done."},
        ]
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {"status": "completed", "transcript": transcript},
            format="json",
        )
        assert resp.status_code == 200, resp.content

        call = CallExecution.objects.get(id=call_ids[0])
        rows = list(
            ChatMessageModel.objects.filter(call_execution=call).order_by("created_at")
        )
        # One exchange: 1 USER row + 1 folded ASSISTANT row (tool call + result +
        # final text). turn_count stays 1 (native exchange semantic).
        assert len(rows) == 2
        assistant = next(r for r in rows if r.role == "assistant")
        blob = json.dumps(assistant.content)
        assert "lookup_order" in blob
        assert "eligible for refund" in blob
        assert any(item.get("tool_calls") for item in assistant.content)
        assert (call.conversation_metrics_data or {}).get("turn_count") == 1


# ---------------------------------------------------------------------------
# Run routes resolve the run inside the caller's workspace
# ---------------------------------------------------------------------------


@pytest.fixture
def pending_text_call(text_run_test):
    """One unclaimed PENDING chat call on a run in the default workspace."""
    from simulate.services.alk_simulate_ingestion import (
        create_alk_sim_test_execution,
        precreate_alk_sim_call_executions,
    )

    test_execution = create_alk_sim_test_execution(text_run_test)
    (call_id,) = precreate_alk_sim_call_executions(test_execution)
    return CallExecution.objects.get(id=call_id)


@pytest.fixture
def member_elsewhere(organization, workspace):
    """A viewer in the run's workspace who is a member of a second workspace."""
    from accounts.models import Workspace
    from accounts.models.workspace import WorkspaceMembership
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="alk-two-workspaces",
    )
    elsewhere = Workspace.no_workspace_objects.create(
        name="elsewhere", organization=organization, created_by=user
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=elsewhere,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    return user, elsewhere


def _call_state(call):
    call.refresh_from_db()
    return call.status, call.call_metadata, call.eval_outputs


def _assert_run_routes_not_found(client, call):
    """Every run route answers 404 and leaves the call as it was."""
    from unittest.mock import MagicMock

    from django.core.files.uploadedfile import SimpleUploadedFile

    before = _call_state(call)
    siblings = CallExecution.objects.filter(test_execution_id=call.test_execution_id)
    calls_before = siblings.count()
    call_base = f"{ALK_BASE}/call-executions/{call.id}"
    storage = MagicMock()
    with (
        patch(
            "simulate.services.alk_simulate_ingestion.get_storage_client",
            return_value=storage,
        ),
        patch(
            "simulate.services.alk_simulate_ingestion.get_object_url",
            return_value="https://storage.example.com/recording.wav",
        ),
    ):
        responses = {
            "result": client.patch(
                f"{call_base}/result/",
                {"status": "completed", "transcript": _transcript_payload()},
                format="json",
            ),
            "batch": client.post(
                f"{ALK_BASE}/test-executions/{call.test_execution_id}/batch/",
                {},
                format="json",
            ),
            "status": client.patch(
                f"{call_base}/status/", {"status": "ongoing"}, format="json"
            ),
            "recording": client.post(
                f"{call_base}/recording/",
                {"file": SimpleUploadedFile("call.wav", b"RIFFaudio")},
                format="multipart",
            ),
        }

    for route, response in responses.items():
        assert response.status_code == 404, (route, response.content)
    assert _call_state(call) == before
    assert call.status == CallExecution.CallStatus.PENDING
    assert siblings.count() == calls_before
    storage.put_object.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestRunRoutesWorkspaceScope:
    def test_member_of_another_workspace_gets_404(
        self, organization, member_elsewhere, pending_text_call
    ):
        from accounts.tests.test_rbac_regressions import _jwt_client

        user, elsewhere = member_elsewhere
        client = _jwt_client(user, organization, elsewhere)

        _assert_run_routes_not_found(client, pending_text_call)

    def test_user_key_for_another_workspace_gets_404(
        self, organization, member_elsewhere, pending_text_call
    ):
        from rest_framework.test import APIClient

        from accounts.models import OrgApiKey
        from tfc.middleware.workspace_context import clear_workspace_context

        user, elsewhere = member_elsewhere
        key = OrgApiKey.no_workspace_objects.create(
            name="elsewhere-key",
            organization=organization,
            workspace=elsewhere,
            user=user,
            type="user",
        )
        client = APIClient()
        client.defaults.update(
            HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key
        )
        # A request starts with no workspace in context; the test's default one
        # would hide a key bound to another workspace from the key lookup.
        clear_workspace_context()

        _assert_run_routes_not_found(client, pending_text_call)

    def test_member_of_the_run_workspace_still_reaches_the_call(
        self, organization, workspace, pending_text_call
    ):
        from accounts.tests.test_rbac_regressions import _member_client

        client = _member_client(organization, workspace)

        response = client.patch(
            f"{ALK_BASE}/call-executions/{pending_text_call.id}/status/",
            {"status": "ongoing"},
            format="json",
        )

        assert response.status_code == 200, response.content
        assert response.json()["result"]["updated"] is True
        pending_text_call.refresh_from_db()
        assert pending_text_call.status == CallExecution.CallStatus.ONGOING


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestHostedTextRunChatTimeout:
    def test_chat_timeout_sweep_leaves_hosted_trials_to_their_runner(
        self, auth_client, text_run_test, scenario
    ):
        """A hosted text Run's pre-created trials are not the native chat
        timeout's to fail, however long the Run lasts: a waiting or running
        trial stays open, so one result cannot close the Run early."""
        from datetime import timedelta

        from django.utils import timezone

        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_test_execution,
            mark_alk_sim_call_ongoing,
            precreate_alk_sim_call_executions,
        )
        from simulate.services.scoring_status import TRANSPORT_RUN_STATUSES
        from simulate.tasks.chat_sim import monitor_chat_timeout_call_executions

        execution = create_alk_sim_test_execution(text_run_test)
        assert execution.picked_up_by_executor is True
        execution.execution_metadata = {
            "harness_executions": [
                {
                    "scenario_id": str(scenario.id),
                    "execution_key": f"trial-{index}",
                    "scenario_key": "late-refund",
                    "trial_index": index,
                }
                for index in range(3)
            ]
        }
        execution.save(update_fields=["execution_metadata"])
        call_ids = precreate_alk_sim_call_executions(execution)
        calls = CallExecution.objects.filter(id__in=call_ids)
        assert len(call_ids) == 3
        assert {call.simulation_call_type for call in calls} == {"text"}
        old = timezone.now() - timedelta(minutes=31)
        calls.update(created_at=old, updated_at=old)

        monitor_chat_timeout_call_executions._original_func()

        assert sorted(call.status for call in calls.all()) == ["pending"] * 3

        # A trial that has started is still the runner's, not the sweep's.
        assert mark_alk_sim_call_ongoing(CallExecution.objects.get(id=call_ids[1]))
        monitor_chat_timeout_call_executions._original_func()
        assert (
            CallExecution.objects.get(id=call_ids[1]).status
            == CallExecution.CallStatus.ONGOING
        )

        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {"status": "completed", "transcript": _transcript_payload()},
            format="json",
        )
        assert resp.status_code == 200, resp.content

        execution.refresh_from_db()
        assert execution.status in TRANSPORT_RUN_STATUSES


@pytest.mark.integration
@pytest.mark.django_db
class TestBuildRunnerJob:
    def test_builds_chat_job_for_text_run(self, text_run_test, scenario):
        from django.test import override_settings

        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_test_execution,
        )
        from simulate.services.hosted_runner import build_start_runner_job

        te = create_alk_sim_test_execution(text_run_test)

        with override_settings(
            ALK_RUNNER_DEFAULT_CHAT_TARGET="my_module:reply",
            ALK_RUNNER_API_URL="http://localhost:8000",
        ):
            job = build_start_runner_job(
                test_execution_id=str(te.id),
                run_test_id=str(text_run_test.id),
                scenario_ids=[str(scenario.id)],
                mode="chat",
            )

        assert job["schema_version"] == "futureagi.runner-job.v1"
        assert job["mode"] == "chat"
        assert job["spec"]["environment"]["adapter"] == "chat"
        # No chat-endpoint source -> the configured callable target.
        assert job["spec"]["target"]["adapter"] == "callable"
        assert job["spec"]["target"]["config"]["target"] == "my_module:reply"
        assert len(job["spec"]["scenario"]["dataset"]) == 1
        # One case keeps the kit's own minimum outer deadline.
        assert job["spec"]["execution"]["timeout"]["run_seconds"] == 300
        # Sink points at the pre-created execution + carries secret refs only.
        assert job["sink"]["test_execution_id"] == str(te.id)
        assert job["sink"]["run_test_id"] == str(text_run_test.id)
        internal_ref = job["sink"]["secret_refs"]["internal_api_secret"]
        assert internal_ref == {
            "manager": "env",
            "key": "INTERNAL_API_SECRET",
            "purpose": "internal_api_secret",
        }

    def test_chat_job_ignores_voice_credential_rows(self, text_run_test, scenario):
        from django.test import override_settings

        from simulate.models.agent_definition import ProviderCredentials
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_test_execution,
        )
        from simulate.services.hosted_runner import build_start_runner_job

        # A text agent holding a voice-provider row with an https:// URL and a
        # stored key still gets the callable target and no target secret ref.
        ProviderCredentials.objects.create(
            agent_definition=text_run_test.agent_definition,
            provider_type="livekit",
            api_key="customer-voice-value",
            server_url="https://voice.example.test",
        )
        te = create_alk_sim_test_execution(text_run_test)

        with override_settings(
            ALK_RUNNER_DEFAULT_CHAT_TARGET="my_module:reply",
            ALK_RUNNER_API_URL="http://localhost:8000",
        ):
            job = build_start_runner_job(
                test_execution_id=str(te.id),
                run_test_id=str(text_run_test.id),
                scenario_ids=[str(scenario.id)],
                mode="chat",
            )

        target = job["spec"]["target"]
        assert target["adapter"] == "callable"
        assert target["secret_refs"] == {}


# ---------------------------------------------------------------------------
# A finished call takes no further SDK results or recordings
# ---------------------------------------------------------------------------

_STORED_DIGEST = "sha256:" + "a" * 64
_OTHER_DIGEST = "sha256:" + "b" * 64
_TERMINAL_STATUSES = [
    CallExecution.CallStatus.COMPLETED,
    CallExecution.CallStatus.FAILED,
    CallExecution.CallStatus.CANCELLED,
    CallExecution.CallStatus.ANALYZING,
]


def _call_in_status(auth_client, run_test, status, digest=_STORED_DIGEST):
    """One SDK run's call put straight into ``status``, holding ``digest`` as
    its stored result digest (none when ``digest`` is None)."""
    _, call_ids = _start_and_batch(auth_client, run_test)
    call = CallExecution.objects.get(id=call_ids[0])
    metadata = dict(call.call_metadata or {})
    if digest:
        metadata["alk_result_digest"] = digest
    CallExecution.objects.filter(id=call.id).update(
        status=status, call_metadata=metadata
    )
    call.refresh_from_db()
    return call


def _forged_result(digest=None):
    """A result whose every field would change the call if it were applied."""
    body = {
        "status": "completed",
        "transcript": _transcript_payload(),
        "costs": {"cost_cents": 500},
        "recording_url": "https://sdk.example.com/forged.wav",
        "call_metadata": {"forged": True},
    }
    if digest:
        body["result_digest"] = digest
    return body


def _finished_call_snapshot(call):
    status, metadata, outputs = _call_state(call)
    return (
        status,
        metadata,
        outputs,
        call.cost_cents,
        call.recording_url,
        call.duration_seconds,
        CallTranscript.objects.filter(call_execution=call).count(),
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestFinishedCallsRefuseSdkWrites:
    @pytest.mark.parametrize("status", _TERMINAL_STATUSES)
    def test_an_sdk_result_with_a_new_digest_is_refused_and_charges_nothing(
        self, auth_client, run_test, status
    ):
        from simulate.services.alk_simulate_ingestion import (
            FINISHED_CALL_WRITE_REFUSAL,
        )

        call = _call_in_status(auth_client, run_test, status)
        before = _finished_call_snapshot(call)

        with patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct:
            response = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/result/",
                _forged_result(_OTHER_DIGEST),
                format="json",
            )

        assert response.status_code == 400, response.content
        assert response.json()["status"] is False
        assert FINISHED_CALL_WRITE_REFUSAL in json.dumps(response.json())
        deduct.assert_not_called()
        assert _finished_call_snapshot(call) == before
        assert call.status == status
        assert call.call_metadata["alk_result_digest"] == _STORED_DIGEST

    def test_a_retry_with_the_stored_digest_changes_and_charges_nothing(
        self, auth_client, run_test
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)
        endpoint = f"{ALK_BASE}/call-executions/{call_ids[0]}/result/"
        with patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct:
            first = auth_client.patch(
                endpoint,
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "result_digest": _STORED_DIGEST,
                },
                format="json",
            )
            assert first.status_code == 200, first.content
            call = CallExecution.objects.get(id=call_ids[0])
            assert call.status == CallExecution.CallStatus.COMPLETED
            before = _finished_call_snapshot(call)

            # Same digest, different body: a retry writes none of it.
            retry = auth_client.patch(
                endpoint,
                {
                    **_forged_result(_STORED_DIGEST),
                    "status": "failed",
                    "transcript": _transcript_payload()[:1],
                },
                format="json",
            )

        assert retry.status_code == 200, retry.content
        assert retry.json()["result"]["call_execution_id"] == str(call.id)
        assert retry.json()["result"]["eval_dispatched"] is False
        assert deduct.call_count == 1
        assert _finished_call_snapshot(call) == before
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert "forged" not in call.call_metadata
        assert call.call_metadata["cost_deducted"] is True

    @pytest.mark.parametrize("digest", [_OTHER_DIGEST, None])
    def test_a_finished_call_with_no_stored_digest_takes_no_result(
        self, auth_client, run_test, digest
    ):
        from simulate.services.alk_simulate_ingestion import (
            FINISHED_CALL_WRITE_REFUSAL,
        )

        call = _call_in_status(
            auth_client, run_test, CallExecution.CallStatus.COMPLETED, digest=None
        )
        before = _finished_call_snapshot(call)

        with patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct:
            response = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/result/",
                _forged_result(digest),
                format="json",
            )

        assert response.status_code == 400, response.content
        assert FINISHED_CALL_WRITE_REFUSAL in json.dumps(response.json())
        deduct.assert_not_called()
        assert _finished_call_snapshot(call) == before
        assert "alk_result_digest" not in call.call_metadata

    @pytest.mark.parametrize("status", _TERMINAL_STATUSES)
    def test_an_sdk_recording_on_a_finished_call_is_refused(
        self, auth_client, run_test, status
    ):
        from unittest.mock import MagicMock

        from django.core.files.uploadedfile import SimpleUploadedFile

        from simulate.services.alk_simulate_ingestion import (
            FINISHED_CALL_WRITE_REFUSAL,
        )

        call = _call_in_status(auth_client, run_test, status)
        before = _finished_call_snapshot(call)
        storage = MagicMock()
        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ) as get_client,
            patch(
                "simulate.services.alk_simulate_ingestion.get_object_url",
                return_value="https://storage.example.com/recording.wav",
            ),
        ):
            response = auth_client.post(
                f"{ALK_BASE}/call-executions/{call.id}/recording/",
                {"file": SimpleUploadedFile("call.wav", b"RIFFaudio")},
                format="multipart",
            )

        assert response.status_code == 400, response.content
        assert FINISHED_CALL_WRITE_REFUSAL in json.dumps(response.json())
        get_client.assert_not_called()
        storage.put_object.assert_not_called()
        assert _finished_call_snapshot(call) == before
        assert "alk_recording_artifacts" not in call.call_metadata

    def test_an_sdk_reconciling_a_lost_response_gets_its_stored_recording_back(
        self, auth_client, run_test
    ):
        # The SDK re-runs a case whose first PATCH response was lost: the same
        # recording bytes again, then the same result. Both answer as before
        # and nothing is written, though the call has finished.
        import hashlib
        from unittest.mock import MagicMock

        from django.core.files.uploadedfile import SimpleUploadedFile

        audio = b"RIFFaudio-reconcile"
        sha = hashlib.sha256(audio).hexdigest()
        call = _call_in_status(
            auth_client, run_test, CallExecution.CallStatus.COMPLETED
        )
        stored_url = "https://storage.example.com/stored.wav"
        metadata = dict(call.call_metadata or {})
        metadata["alk_recording_artifacts"] = {
            "combined": {
                "sha256": sha,
                "object_key": f"alk-sim/recordings/{call.id}/combined/{sha}.wav",
                "recording_url": stored_url,
            }
        }
        CallExecution.objects.filter(id=call.id).update(call_metadata=metadata)
        call.refresh_from_db()
        before = _finished_call_snapshot(call)

        storage = MagicMock()
        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as deduct,
        ):
            again = auth_client.post(
                f"{ALK_BASE}/call-executions/{call.id}/recording/",
                {"file": SimpleUploadedFile("call.wav", audio), "sha256": sha},
                format="multipart",
            )
            other = auth_client.post(
                f"{ALK_BASE}/call-executions/{call.id}/recording/",
                {"file": SimpleUploadedFile("call.wav", b"RIFFother")},
                format="multipart",
            )
            result = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/result/",
                _forged_result(digest=_STORED_DIGEST),
                format="json",
            )

        assert again.status_code == 200, again.content
        assert stored_url in json.dumps(again.json())
        assert other.status_code == 400, other.content
        assert result.status_code == 200, result.content
        storage.put_object.assert_not_called()
        deduct.assert_not_called()
        assert _finished_call_snapshot(call) == before

    def test_a_sealed_retry_repairs_a_run_whose_roll_up_failed(
        self, auth_client, run_test
    ):
        call = _call_in_status(
            auth_client, run_test, CallExecution.CallStatus.COMPLETED
        )
        execution = call.test_execution
        # Every call finished, the run still in transport: the first result's
        # roll-up failed after its commit.
        CallExecution.objects.filter(test_execution=execution).update(
            status=CallExecution.CallStatus.COMPLETED
        )
        SimTestExecution.objects.filter(id=execution.id).update(
            status=SimTestExecution.ExecutionStatus.RUNNING
        )

        response = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call.id}/result/",
            _forged_result(digest=_STORED_DIGEST),
            format="json",
        )

        assert response.status_code == 200, response.content
        execution.refresh_from_db()
        assert execution.status != SimTestExecution.ExecutionStatus.RUNNING

    def test_the_internal_runner_still_writes_a_finished_call(
        self, auth_client, api_client, run_test
    ):
        from unittest.mock import MagicMock

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        call = _call_in_status(
            auth_client, run_test, CallExecution.CallStatus.FAILED, digest=None
        )
        api_client.credentials(
            HTTP_AUTHORIZATION="Bearer hosted-runner-internal-secret"
        )
        storage = MagicMock()
        with (
            override_settings(INTERNAL_API_SECRET="hosted-runner-internal-secret"),
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.alk_simulate_ingestion.get_object_url",
                return_value="https://storage.example.com/recording.wav",
            ),
        ):
            result = api_client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/result/",
                {"status": "completed", "transcript": _transcript_payload()},
                format="json",
            )
            recording = api_client.post(
                f"{ALK_BASE}/call-executions/{call.id}/recording/",
                {"file": SimpleUploadedFile("call.wav", b"RIFFaudio")},
                format="multipart",
            )

        assert result.status_code == 200, result.content
        assert recording.status_code == 200, recording.content
        storage.put_object.assert_called_once()
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert call.recording_url == "https://storage.example.com/recording.wav"

    @pytest.mark.parametrize(
        "status",
        [CallExecution.CallStatus.PENDING, CallExecution.CallStatus.ONGOING],
    )
    def test_a_call_still_running_takes_its_first_result(
        self, auth_client, run_test, status
    ):
        call = _call_in_status(auth_client, run_test, status, digest=None)

        with patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct:
            response = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "result_digest": _STORED_DIGEST,
                },
                format="json",
            )

        assert response.status_code == 200, response.content
        assert deduct.call_count == 1
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert call.call_metadata["alk_result_digest"] == _STORED_DIGEST
        assert CallTranscript.objects.filter(call_execution=call).count() == 3

    def test_the_services_refuse_a_finished_call_under_the_row_lock(
        self, auth_client, run_test
    ):
        """The views read an unlocked row; the services decide again on the
        locked one, so a result that finished the call in between still wins."""
        from unittest.mock import MagicMock

        from django.core.files.base import ContentFile

        from simulate.services.alk_simulate_ingestion import (
            ALKSimulateFinishedCallError,
            ingest_alk_sim_result,
            store_alk_recording,
        )

        call = _call_in_status(auth_client, run_test, CallExecution.CallStatus.ONGOING)
        stale = CallExecution.objects.get(id=call.id)
        CallExecution.objects.filter(id=call.id).update(
            status=CallExecution.CallStatus.COMPLETED
        )
        before = _finished_call_snapshot(call)
        storage = MagicMock()

        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as deduct,
        ):
            with pytest.raises(ALKSimulateFinishedCallError):
                ingest_alk_sim_result(
                    stale,
                    run_test.organization,
                    _forged_result(_OTHER_DIGEST),
                    refuse_finished=True,
                )
            retried = ingest_alk_sim_result(
                stale,
                run_test.organization,
                _forged_result(_STORED_DIGEST),
                refuse_finished=True,
            )
            with pytest.raises(ALKSimulateFinishedCallError):
                store_alk_recording(
                    stale, ContentFile(b"RIFFaudio"), refuse_finished=True
                )

        assert retried.eval_dispatched is False
        deduct.assert_not_called()
        storage.put_object.assert_not_called()
        assert _finished_call_snapshot(call) == before


# ---------------------------------------------------------------------------
# The per-call routes reach the calls an ALK runner records
# ---------------------------------------------------------------------------

_INTERNAL_SECRET = "hosted-runner-internal-secret"
# The longest call a simulator agent can be set to run: 180 minutes.
_LONGEST_CALL_SECONDS = 10800
_LONGEST_CALL_MS = 10_800_000


def _spanning(seconds, ended_at=None):
    """A result with no duration of its own, timed to span ``seconds``."""
    from datetime import timedelta

    from django.utils import timezone

    ended_at = ended_at or timezone.now()
    return {
        "status": "completed",
        "transcript": _transcript_payload(),
        "started_at": (ended_at - timedelta(seconds=seconds)).isoformat(),
        "ended_at": ended_at.isoformat(),
    }


def _turn_ending_at(end_time_ms):
    return {
        "speaker_role": "user",
        "content": "Thank you, that is all.",
        "start_time_ms": 0,
        "end_time_ms": end_time_ms,
    }


def _platform_voice_call(run_test, scenario):
    """A voice call the platform places itself, queued and not yet started."""
    execution = SimTestExecution.objects.create(
        run_test=run_test,
        agent_definition=run_test.agent_definition,
        status=SimTestExecution.ExecutionStatus.RUNNING,
        total_scenarios=1,
        scenario_ids=[str(scenario.id)],
    )
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        phone_number="+12813716796",
        status=CallExecution.CallStatus.PENDING,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        call_metadata={"call_direction": "inbound", "row_id": None},
    )


def _org_key_client(user, organization, workspace):
    """A client signed in with an organization API key for ``workspace``."""
    from rest_framework.test import APIClient

    from accounts.models import OrgApiKey
    from tfc.middleware.workspace_context import clear_workspace_context

    key = OrgApiKey.no_workspace_objects.create(
        name="alk-runner-key",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
    )
    client = APIClient()
    client.defaults.update(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    # A request starts with no workspace in context.
    clear_workspace_context()
    return client


def _per_call_responses(client, call_id):
    """A runner's status, recording and result for one call id, in the order
    it sends them, and the answer to each."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    call_base = f"{ALK_BASE}/call-executions/{call_id}"
    return (
        client.patch(f"{call_base}/status/", {"status": "ongoing"}, format="json"),
        client.post(
            f"{call_base}/recording/",
            {"file": SimpleUploadedFile("call.wav", b"RIFFaudio")},
            format="multipart",
        ),
        client.patch(
            f"{call_base}/result/",
            {
                "status": "completed",
                "transcript": _transcript_payload(),
                "result_digest": _STORED_DIGEST,
                "duration_seconds": 1,
            },
            format="json",
        ),
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestPerCallRoutesReachRunnerCalls:
    def test_an_api_key_caller_finds_no_native_call(
        self, user, organization, workspace, run_test, scenario
    ):
        from unittest.mock import MagicMock

        call = _platform_voice_call(run_test, scenario)
        before = _finished_call_snapshot(call)
        client = _org_key_client(user, organization, workspace)
        storage = MagicMock()

        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as deduct,
        ):
            platform = _per_call_responses(client, call.id)
            missing = _per_call_responses(client, uuid.uuid4())

        for answer, missing_answer in zip(platform, missing, strict=True):
            assert answer.status_code == 404, answer.content
            assert answer.json() == missing_answer.json()
        deduct.assert_not_called()
        storage.put_object.assert_not_called()
        assert _finished_call_snapshot(call) == before
        assert call.status == CallExecution.CallStatus.PENDING
        assert "alk_recording_artifacts" not in call.call_metadata

    def test_an_api_key_caller_still_records_its_runner_s_calls(
        self, user, organization, workspace, run_test
    ):
        from unittest.mock import MagicMock

        client = _org_key_client(user, organization, workspace)
        _, call_ids = _start_and_batch(client, run_test)
        storage = MagicMock()

        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.alk_simulate_ingestion.get_object_url",
                return_value="https://storage.example.com/recording.wav",
            ),
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as deduct,
        ):
            status, recording, result = _per_call_responses(client, call_ids[0])

        assert status.status_code == 200, status.content
        assert status.json()["result"]["updated"] is True
        assert recording.status_code == 200, recording.content
        assert result.status_code == 200, result.content
        assert deduct.call_count == 1
        storage.put_object.assert_called_once()
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert call.recording_url == "https://storage.example.com/recording.wav"
        # Billed to the transcript's end, longer than the reported second.
        assert call.duration_seconds == 15

    def test_an_api_key_caller_finds_no_call_the_platform_reruns(
        self, user, organization, workspace, run_test
    ):
        from unittest.mock import MagicMock

        from simulate.services.call_rerun import clear_call_for_rerun
        from simulate.views.run_test import _create_rerun_call_execution

        client = _org_key_client(user, organization, workspace)
        _, call_ids = _start_and_batch(client, run_test)
        with patch("simulate.services.test_executor.TestExecutor._deduct_call_cost"):
            first = client.patch(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "result_digest": _STORED_DIGEST,
                },
                format="json",
            )
        assert first.status_code == 200, first.content
        call = CallExecution.objects.get(id=call_ids[0])
        # A native rerun keeps the call's metadata and queues the call for the
        # platform to place, as the rerun view does.
        clear_call_for_rerun(call, clear_metadata=False)
        _create_rerun_call_execution(call)
        assert call.call_metadata["external_runner"] == "alk"
        before = _finished_call_snapshot(call)
        assert call.status == CallExecution.CallStatus.PENDING
        storage = MagicMock()

        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as deduct,
        ):
            answers = _per_call_responses(client, call.id)

        for answer in answers:
            assert answer.status_code == 404, answer.content
        deduct.assert_not_called()
        storage.put_object.assert_not_called()
        assert _finished_call_snapshot(call) == before

    def test_a_hosted_runner_call_answers_only_the_internal_runner(
        self, user, organization, workspace, api_client, run_test, scenario
    ):
        from unittest.mock import MagicMock

        from django.test import override_settings

        from simulate.views.run_test import RunTestExecutionView

        view = RunTestExecutionView()
        with (
            patch.object(view, "_hosted_runner_mode", return_value="voice_webrtc"),
            patch(
                "simulate.temporal.client.start_simulation_runner_workflow",
                return_value="sim-runner-workflow",
            ),
        ):
            started = view._execute_with_hosted_runner(
                run_test=run_test,
                scenario_ids=[str(scenario.id)],
                simulator_id=None,
            )
        assert started["success"] is True, started
        execution = SimTestExecution.objects.get(id=started["execution_id"])
        assert execution.execution_metadata["result_sink"] == "hosted_runner"
        call = execution.calls.get()
        assert call.call_metadata["external_runner"] == "alk"
        before = _finished_call_snapshot(call)
        client = _org_key_client(user, organization, workspace)
        storage = MagicMock()

        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as deduct,
        ):
            answers = _per_call_responses(client, call.id)

        for answer in answers:
            assert answer.status_code == 404, answer.content
        deduct.assert_not_called()
        storage.put_object.assert_not_called()
        assert _finished_call_snapshot(call) == before

        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_INTERNAL_SECRET}")
        with (
            override_settings(INTERNAL_API_SECRET=_INTERNAL_SECRET),
            patch("simulate.services.test_executor.TestExecutor._deduct_call_cost"),
        ):
            result = api_client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "duration_seconds": 15,
                },
                format="json",
            )

        assert result.status_code == 200, result.content
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert call.duration_seconds == 15

    def test_a_result_leaves_the_runner_mark_as_it_is(self, auth_client, run_test):
        _, call_ids = _start_and_batch(auth_client, run_test)
        endpoint = f"{ALK_BASE}/call-executions/{call_ids[0]}/result/"

        with patch("simulate.services.test_executor.TestExecutor._deduct_call_cost"):
            response = auth_client.patch(
                endpoint,
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "result_digest": _STORED_DIGEST,
                    "call_metadata": {"external_runner": "platform", "label": "kept"},
                },
                format="json",
            )
            retry = auth_client.patch(
                endpoint,
                {"status": "completed", "result_digest": _STORED_DIGEST},
                format="json",
            )

        assert response.status_code == 200, response.content
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.call_metadata["external_runner"] == "alk"
        assert call.call_metadata["label"] == "kept"
        # The call keeps its mark, so its runner still reaches it.
        assert retry.status_code == 200, retry.content

    def test_the_internal_runner_still_reaches_a_native_call(
        self, api_client, run_test, scenario
    ):
        from datetime import timedelta

        call = _platform_voice_call(run_test, scenario)
        ongoing_at = _internal_ping(api_client, call)

        with (
            patch("simulate.services.test_executor.TestExecutor._deduct_call_cost"),
            # The call ran a minute after the ping, longer than its duration.
            patch(
                "simulate.services.alk_simulate_ingestion._billing_now",
                return_value=ongoing_at + timedelta(seconds=60),
            ),
        ):
            result = _internal_result(
                api_client,
                call,
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "duration_seconds": 15,
                },
            )

        assert result.status_code == 200, result.content
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert call.duration_seconds == 15

    def test_a_duration_longer_than_the_longest_call_is_refused(
        self, auth_client, run_test
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        endpoint = f"{ALK_BASE}/call-executions/{call.id}/result/"
        before = _finished_call_snapshot(call)

        with patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct:
            over = auth_client.patch(
                endpoint,
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "duration_seconds": _LONGEST_CALL_SECONDS + 1,
                },
                format="json",
            )
            assert over.status_code == 400, over.content
            deduct.assert_not_called()
            assert _finished_call_snapshot(call) == before

            at_limit = auth_client.patch(
                endpoint,
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "duration_seconds": _LONGEST_CALL_SECONDS,
                },
                format="json",
            )

        assert at_limit.status_code == 200, at_limit.content
        call.refresh_from_db()
        assert call.duration_seconds == _LONGEST_CALL_SECONDS

    def test_a_time_span_longer_than_the_longest_call_is_refused(
        self, auth_client, run_test
    ):
        from django.utils import timezone

        _, call_ids = _start_and_batch(auth_client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        endpoint = f"{ALK_BASE}/call-executions/{call.id}/result/"
        ended_at = timezone.now()
        before = _finished_call_snapshot(call)

        with patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct:
            over = auth_client.patch(
                endpoint, _spanning(_LONGEST_CALL_SECONDS + 1, ended_at), format="json"
            )
            assert over.status_code == 400, over.content
            deduct.assert_not_called()
            assert _finished_call_snapshot(call) == before
            assert call.started_at is None

            at_limit = auth_client.patch(
                endpoint, _spanning(_LONGEST_CALL_SECONDS, ended_at), format="json"
            )

        assert at_limit.status_code == 200, at_limit.content
        call.refresh_from_db()
        assert call.duration_seconds == _LONGEST_CALL_SECONDS

    @pytest.mark.parametrize(
        ("ends_early_by", "duration_seconds"),
        [
            # By whole seconds, with no duration of its own.
            (30.0, None),
            # By less than a second, which whole seconds would round to zero.
            (0.5, None),
            # With a duration of its own, which would otherwise be used as is.
            (30.0, 60),
        ],
    )
    def test_an_end_before_the_start_is_refused(
        self, auth_client, run_test, ends_early_by, duration_seconds
    ):
        from datetime import timedelta

        from django.utils import timezone

        _, call_ids = _start_and_batch(auth_client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        before = _finished_call_snapshot(call)
        started_at = timezone.now()
        body = {
            "status": "completed",
            "transcript": _transcript_payload(),
            "started_at": started_at.isoformat(),
            "ended_at": (started_at - timedelta(seconds=ends_early_by)).isoformat(),
        }
        if duration_seconds is not None:
            body["duration_seconds"] = duration_seconds

        with patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct:
            response = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/result/", body, format="json"
            )

        assert response.status_code == 400, response.content
        deduct.assert_not_called()
        assert _finished_call_snapshot(call) == before
        assert call.started_at is None
        assert call.ended_at is None

    def test_a_transcript_longer_than_the_longest_call_is_refused(
        self, auth_client, run_test
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        endpoint = f"{ALK_BASE}/call-executions/{call.id}/result/"

        before = _finished_call_snapshot(call)

        with patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct:
            # With no duration and no start or end time, the transcript gives
            # the call's duration, and it has the same limit.
            late_turn = auth_client.patch(
                endpoint,
                {
                    "status": "completed",
                    "transcript": [_turn_ending_at(_LONGEST_CALL_MS + 1000)],
                },
                format="json",
            )
            assert late_turn.status_code == 400, late_turn.content
            deduct.assert_not_called()
            assert _finished_call_snapshot(call) == before

            # The same for a transcript the call already holds.
            CallTranscript.objects.create(
                call_execution=call,
                speaker_role=CallTranscript.SpeakerRole.USER,
                content="Hello, I need help with my order.",
                start_time_ms=0,
                end_time_ms=_LONGEST_CALL_MS + 1000,
            )
            before = _finished_call_snapshot(call)
            from_transcript = auth_client.patch(
                endpoint, {"status": "completed"}, format="json"
            )
            assert from_transcript.status_code == 400, from_transcript.content
            deduct.assert_not_called()
            assert _finished_call_snapshot(call) == before

            CallTranscript.objects.filter(call_execution=call).delete()
            at_limit = auth_client.patch(
                endpoint,
                {
                    "status": "completed",
                    "transcript": [_turn_ending_at(_LONGEST_CALL_MS)],
                },
                format="json",
            )

        assert at_limit.status_code == 200, at_limit.content
        call.refresh_from_db()
        assert call.duration_seconds == _LONGEST_CALL_SECONDS
        assert deduct.call_count == 1

    def test_a_retry_of_a_held_result_is_answered_whatever_its_duration(
        self, auth_client, run_test
    ):
        # A result the call already holds may carry a duration recorded before
        # the limit applied; repeating it writes and charges nothing.
        call = _call_in_status(
            auth_client, run_test, CallExecution.CallStatus.COMPLETED
        )
        CallExecution.objects.filter(id=call.id).update(
            duration_seconds=_LONGEST_CALL_SECONDS + 600
        )
        before = _finished_call_snapshot(call)

        with patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct:
            retry = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/result/",
                {
                    "status": "completed",
                    "result_digest": _STORED_DIGEST,
                    "duration_seconds": _LONGEST_CALL_SECONDS + 600,
                },
                format="json",
            )

        assert retry.status_code == 200, retry.content
        assert retry.json()["result"]["eval_dispatched"] is False
        deduct.assert_not_called()
        assert _finished_call_snapshot(call) == before


# ---------------------------------------------------------------------------
# The billed voice duration: the longest of what the result, its times and its
# transcript show; the internal runner's held to the time since its ping
# ---------------------------------------------------------------------------

_DEDUCT = "simulate.services.test_executor.TestExecutor._deduct_call_cost"
_THIRTY_MINUTES = 1800


def _internal_ping(api_client, call):
    """The hosted runner's case-started ping; returns the stamp it left."""
    from django.test import override_settings
    from django.utils.dateparse import parse_datetime

    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_INTERNAL_SECRET}")
    with override_settings(INTERNAL_API_SECRET=_INTERNAL_SECRET):
        status = api_client.patch(
            f"{ALK_BASE}/call-executions/{call.id}/status/",
            {"status": "ongoing"},
            format="json",
        )
    assert status.status_code == 200, status.content
    assert status.json()["result"]["updated"] is True
    call.refresh_from_db()
    return parse_datetime(call.call_metadata["alk_ongoing_at"])


def _internal_result(api_client, call, body):
    from django.test import override_settings

    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_INTERNAL_SECRET}")
    with override_settings(INTERNAL_API_SECRET=_INTERNAL_SECRET):
        return api_client.patch(
            f"{ALK_BASE}/call-executions/{call.id}/result/", body, format="json"
        )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestBilledVoiceDuration:
    def test_an_sdk_run_reported_after_the_call_bills_its_whole_length(
        self, auth_client, run_test
    ):
        # The SDK runs the call first, then starts the execution, claims and
        # reports it moments apart; the server clock saw none of the call.
        _, call_ids = _start_and_batch(auth_client, run_test)
        endpoint = f"{ALK_BASE}/call-executions/{call_ids[0]}/result/"
        body = {
            "status": "completed",
            "duration_seconds": _THIRTY_MINUTES,
            **_spanning(_THIRTY_MINUTES),
            "transcript": [_turn_ending_at(_THIRTY_MINUTES * 1000)],
            "result_digest": "sha256:" + "e" * 64,
        }

        with patch(_DEDUCT) as deduct:
            first = auth_client.patch(endpoint, body, format="json")
            retry = auth_client.patch(endpoint, body, format="json")

        assert first.status_code == 200, first.content
        assert retry.status_code == 200, retry.content
        assert deduct.call_count == 1
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.duration_seconds == _THIRTY_MINUTES
        assert "alk_reported_duration_seconds" not in call.call_metadata

    @pytest.mark.parametrize("reported", [0, None])
    def test_a_transcript_longer_than_the_reported_duration_is_billed(
        self, auth_client, run_test, reported
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)
        body = {
            "status": "completed",
            "transcript": [_turn_ending_at(_THIRTY_MINUTES * 1000)],
        }
        if reported is not None:
            body["duration_seconds"] = reported

        with patch(_DEDUCT) as deduct:
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
                body,
                format="json",
            )

        assert resp.status_code == 200, resp.content
        assert deduct.call_count == 1
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.duration_seconds == _THIRTY_MINUTES
        if reported is None:
            assert "alk_reported_duration_seconds" not in call.call_metadata
        else:
            assert call.call_metadata["alk_reported_duration_seconds"] == reported

    @pytest.mark.parametrize(
        ("reported", "gap", "accepted"),
        [(1, _THIRTY_MINUTES - 1, False), (1800, 6, False), (1800, 5, True)],
    )
    def test_an_sdk_duration_must_match_its_start_and_end_times(
        self, auth_client, run_test, reported, gap, accepted
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        before = _finished_call_snapshot(call)

        with patch(_DEDUCT) as deduct:
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/result/",
                {
                    "status": "completed",
                    "duration_seconds": reported,
                    **_spanning(reported + gap),
                    "transcript": _transcript_payload(),
                    "result_digest": "sha256:" + "f" * 64,
                },
                format="json",
            )

        if not accepted:
            assert resp.status_code == 400, resp.content
            deduct.assert_not_called()
            assert _finished_call_snapshot(call) == before
            assert "alk_result_digest" not in call.call_metadata
            return
        assert resp.status_code == 200, resp.content
        assert deduct.call_count == 1
        call.refresh_from_db()
        assert call.duration_seconds == reported + gap

    def test_an_internal_duration_off_its_times_bills_the_times(
        self, api_client, run_test, scenario
    ):
        execution = _hosted_runner_execution(run_test, scenario)
        call = CallExecution.objects.get(test_execution=execution)

        with patch(_DEDUCT) as deduct:
            resp = _internal_result(
                api_client,
                call,
                {
                    "status": "completed",
                    "duration_seconds": 1,
                    **_spanning(_THIRTY_MINUTES),
                    "transcript": _transcript_payload(),
                },
            )

        assert resp.status_code == 200, resp.content
        assert deduct.call_count == 1
        call.refresh_from_db()
        assert call.duration_seconds == _THIRTY_MINUTES
        assert call.call_metadata["alk_reported_duration_seconds"] == 1

    def test_a_transcript_with_no_times_keeps_the_reported_duration(
        self, auth_client, run_test
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)
        untimed = [
            {**turn, "start_time_ms": 0, "end_time_ms": 0}
            for turn in _transcript_payload()
        ]

        with patch(_DEDUCT) as deduct:
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
                {"status": "completed", "duration_seconds": 60, "transcript": untimed},
                format="json",
            )

        assert resp.status_code == 200, resp.content
        assert deduct.call_count == 1
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.duration_seconds == 60

    def test_an_unanswered_call_bills_nothing(self, auth_client, run_test):
        _, call_ids = _start_and_batch(auth_client, run_test)

        with patch(_DEDUCT) as deduct:
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
                {"status": "failed", "ended_reason": "no-answer"},
                format="json",
            )

        assert resp.status_code == 200, resp.content
        deduct.assert_not_called()
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.duration_seconds is None
        assert "alk_reported_duration_seconds" not in call.call_metadata

    @pytest.mark.parametrize(
        ("elapsed", "reported", "billed"),
        [
            # Held to the time since the ping, with a few seconds' leeway.
            (60, _THIRTY_MINUTES, 65),
            # Never past the longest call, however long since the ping.
            (5 * 3600, 20_000, _LONGEST_CALL_SECONDS),
            # Within the time since the ping, taken as reported.
            (_THIRTY_MINUTES, _THIRTY_MINUTES, _THIRTY_MINUTES),
        ],
    )
    def test_the_internal_runner_s_duration_is_held_to_the_time_since_its_ping(
        self, api_client, run_test, scenario, elapsed, reported, billed
    ):
        from datetime import timedelta

        execution = _hosted_runner_execution(run_test, scenario)
        call = CallExecution.objects.get(test_execution=execution)
        ongoing_at = _internal_ping(api_client, call)

        with (
            patch(_DEDUCT) as deduct,
            patch(
                "simulate.services.alk_simulate_ingestion._billing_now",
                return_value=ongoing_at + timedelta(seconds=elapsed),
            ),
        ):
            resp = _internal_result(
                api_client,
                call,
                {
                    "status": "completed",
                    "duration_seconds": reported,
                    "transcript": _transcript_payload(),
                },
            )

        assert resp.status_code == 200, resp.content
        assert deduct.call_count == 1
        call.refresh_from_db()
        assert call.duration_seconds == billed
        if billed != reported:
            assert call.call_metadata["alk_reported_duration_seconds"] == reported

    def test_a_caller_cannot_set_the_billing_bounds(
        self, auth_client, run_test, simulator_agent
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)

        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {
                "status": "completed",
                "transcript": _transcript_payload(),
                "duration_seconds": 15,
                "call_metadata": {
                    "alk_ongoing_at": "2000-01-01T00:00:00+00:00",
                    "alk_reported_duration_seconds": 1,
                    "max_call_duration_in_minutes": 999,
                    "kept": True,
                },
            },
            format="json",
        )

        assert resp.status_code == 200, resp.content
        metadata = CallExecution.objects.get(id=call_ids[0]).call_metadata
        assert metadata["kept"] is True
        assert "alk_ongoing_at" not in metadata
        assert "alk_reported_duration_seconds" not in metadata
        assert (
            metadata["max_call_duration_in_minutes"]
            == simulator_agent.max_call_duration_in_minutes
        )

    def test_the_ping_stamps_a_voice_call_once(self, auth_client, run_test):
        _, call_ids = _start_and_batch(auth_client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        status_url = f"{ALK_BASE}/call-executions/{call.id}/status/"

        first = auth_client.patch(status_url, {"status": "ongoing"}, format="json")
        assert first.json()["result"]["updated"] is True
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.ONGOING
        stamp = call.call_metadata["alk_ongoing_at"]

        # Back to PENDING without a rerun: the first stamp stays.
        CallExecution.objects.filter(id=call.id).update(
            status=CallExecution.CallStatus.PENDING
        )
        again = auth_client.patch(status_url, {"status": "ongoing"}, format="json")
        assert again.json()["result"]["updated"] is True
        call.refresh_from_db()
        assert call.call_metadata["alk_ongoing_at"] == stamp

        # A late ping on a finished call changes nothing.
        CallExecution.objects.filter(id=call.id).update(
            status=CallExecution.CallStatus.COMPLETED
        )
        late = auth_client.patch(status_url, {"status": "ongoing"}, format="json")
        assert late.status_code == 200, late.content
        assert late.json()["result"]["updated"] is False
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert call.call_metadata["alk_ongoing_at"] == stamp

    def test_an_internal_repatch_after_billing_keeps_the_billed_duration(
        self, api_client, run_test, scenario
    ):
        execution = _hosted_runner_execution(run_test, scenario)
        call = CallExecution.objects.get(test_execution=execution)

        with patch(_DEDUCT) as deduct:
            first = _internal_result(
                api_client,
                call,
                {
                    "status": "completed",
                    "duration_seconds": 15,
                    "transcript": _transcript_payload(),
                },
            )
            second = _internal_result(
                api_client,
                call,
                {"status": "completed", "duration_seconds": _THIRTY_MINUTES},
            )

        assert first.status_code == 200, first.content
        assert second.status_code == 200, second.content
        assert deduct.call_count == 1
        call.refresh_from_db()
        assert call.duration_seconds == 15
        assert call.call_metadata["cost_deducted"] is True

    def test_a_rerun_drops_the_billing_bounds(self, auth_client, run_test):
        from simulate.services.call_rerun import closed_attempt_metadata
        from simulate.views.run_test import _reset_for_hosted_rerun

        te_id, call_ids = _start_and_batch(auth_client, run_test)
        execution = SimTestExecution.objects.get(id=te_id)
        call = CallExecution.objects.get(id=call_ids[0])
        bounds = {
            "alk_ongoing_at": "2026-01-01T00:00:00+00:00",
            "alk_reported_duration_seconds": 1,
        }
        CallExecution.objects.filter(id=call.id).update(
            status=CallExecution.CallStatus.COMPLETED,
            call_metadata={**call.call_metadata, **bounds},
        )
        call.refresh_from_db()

        kept = closed_attempt_metadata(
            call.call_metadata,
            call_id=call.id,
            snapshot_id=uuid.uuid4(),
            ending=None,
            clear_metadata=False,
        )
        assert not set(bounds) & set(kept)

        _reset_for_hosted_rerun(execution, call)
        call.refresh_from_db()
        assert not set(bounds) & set(call.call_metadata)

    def test_an_internal_transcript_past_the_longest_call_is_clamped(
        self, api_client, run_test, scenario
    ):
        execution = _hosted_runner_execution(run_test, scenario)
        call = CallExecution.objects.get(test_execution=execution)

        with patch(_DEDUCT) as deduct:
            resp = _internal_result(
                api_client,
                call,
                {
                    "status": "completed",
                    "transcript": [_turn_ending_at(_LONGEST_CALL_MS * 2)],
                },
            )

        assert resp.status_code == 200, resp.content
        assert deduct.call_count == 1
        call.refresh_from_db()
        assert call.duration_seconds == _LONGEST_CALL_SECONDS

    def test_a_repatch_without_a_duration_keeps_the_stored_one(
        self, api_client, run_test, scenario
    ):
        execution = _hosted_runner_execution(run_test, scenario)
        call = CallExecution.objects.get(test_execution=execution)
        # Not charged yet: the first result's charge did not go through.
        CallExecution.objects.filter(id=call.id).update(
            duration_seconds=_THIRTY_MINUTES
        )

        with patch(_DEDUCT) as deduct:
            resp = _internal_result(
                api_client,
                call,
                {"status": "completed", "transcript": _transcript_payload()},
            )

        assert resp.status_code == 200, resp.content
        assert deduct.call_count == 1
        call.refresh_from_db()
        assert call.duration_seconds == _THIRTY_MINUTES

    def test_a_text_call_is_left_as_it_was(self, auth_client, text_run_test):
        _, call_ids = _start_and_batch(auth_client, text_run_test)
        call_base = f"{ALK_BASE}/call-executions/{call_ids[0]}"

        with patch(_DEDUCT):
            ping = auth_client.patch(
                f"{call_base}/status/", {"status": "ongoing"}, format="json"
            )
            resp = auth_client.patch(
                f"{call_base}/result/",
                {
                    "status": "completed",
                    "duration_seconds": 1,
                    **_spanning(_THIRTY_MINUTES),
                    "transcript": [
                        {"speaker_role": "user", "content": "Where is my order?"},
                        {"speaker_role": "assistant", "content": "It ships today."},
                    ],
                },
                format="json",
            )

        assert ping.json()["result"]["updated"] is True
        assert resp.status_code == 200, resp.content
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.duration_seconds == 1
        assert "alk_ongoing_at" not in call.call_metadata
        assert "alk_reported_duration_seconds" not in call.call_metadata


# ---------------------------------------------------------------------------
# Only an SDK caller's own executions take its batches, and the platform's
# hosted harness calls answer only the internal runner
# ---------------------------------------------------------------------------


def _hosted_runner_execution(run_test, scenario):
    """An execution the platform's hosted runner starts, with its call
    pre-created."""
    from simulate.views.run_test import RunTestExecutionView

    view = RunTestExecutionView()
    with (
        patch.object(view, "_hosted_runner_mode", return_value="voice_webrtc"),
        patch(
            "simulate.temporal.client.start_simulation_runner_workflow",
            return_value="sim-runner-workflow",
        ),
    ):
        started = view._execute_with_hosted_runner(
            run_test=run_test,
            scenario_ids=[str(scenario.id)],
            simulator_id=None,
        )
    assert started["success"] is True, started
    return SimTestExecution.objects.get(id=started["execution_id"])


def _hosted_harness_run(user, workspace, settings):
    """A run of a saved hosted-harness environment, its calls pre-created and
    not yet started."""
    from simulate.models import HostedHarnessJob
    from simulate.services.hosted_harness import (
        create_hosted_job,
        create_selected_harness_run,
        provision_scenarios,
        register_attempt,
    )
    from simulate.tests.test_harness_provider import _v1_payload

    base_url = "https://harness.example.test"
    settings.HARNESS_PUBLIC_BASE_URL = base_url
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=1),
        idempotency_key="sink-environment",
        workspace=workspace,
    )
    authoring = register_attempt(environment.id, endpoint_base_url=base_url).attempt
    provision_scenarios(
        authoring,
        {
            "operation": "provision",
            "name": "Sink suite",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "scenario-a",
                    "name": "scenario-a",
                    "role": "customer",
                    "situation": "scenario-a situation",
                    "outcome": "scenario-a outcome",
                    "persona": {"name": "scenario-a"},
                }
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "authoring_object_key": "harness/environments/authored.tar.gz",
    }
    environment.payload = payload
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=["scenario-a"],
        trials=1,
        idempotency_key="sink-run",
    )
    return SimTestExecution.no_workspace_objects.get(id=run.test_execution_id)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestBatchesAndHarnessCallsReachTheirOwner:
    def test_a_hosted_harness_call_answers_only_the_internal_runner(
        self, user, organization, workspace, api_client, settings
    ):
        from unittest.mock import MagicMock

        from django.test import override_settings

        execution = _hosted_harness_run(user, workspace, settings)
        assert execution.execution_metadata["result_sink"] == "hosted_harness"
        call = CallExecution.no_workspace_objects.get(test_execution=execution)
        assert call.call_metadata["external_runner"] == "alk"
        before = _finished_call_snapshot(call)
        client = _org_key_client(user, organization, workspace)
        storage = MagicMock()

        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as deduct,
        ):
            answers = _per_call_responses(client, call.id)
            batch = client.post(
                f"{ALK_BASE}/test-executions/{execution.id}/batch/", {}, format="json"
            )

        for answer in (*answers, batch):
            assert answer.status_code == 404, answer.content
        deduct.assert_not_called()
        storage.put_object.assert_not_called()
        assert _finished_call_snapshot(call) == before

        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_INTERNAL_SECRET}")
        with override_settings(INTERNAL_API_SECRET=_INTERNAL_SECRET):
            status = api_client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/status/",
                {"status": "ongoing"},
                format="json",
            )

        assert status.status_code == 200, status.content
        assert status.json()["result"]["updated"] is True

    def test_a_customer_run_harness_execution_still_records_its_results(
        self, user, organization, workspace, run_test
    ):
        from simulate.services.hosted_harness import create_hosted_job
        from simulate.tests.test_harness_provider import _v1_payload

        # The organization's own harness job, which its runner names at start.
        job, _ = create_hosted_job(
            user.organization,
            _v1_payload(scenario_count=1),
            idempotency_key="customer-run-harness",
            workspace=workspace,
        )
        client = _org_key_client(user, organization, workspace)
        start = client.post(
            f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
            {"harness_job_id": str(job.id)},
            format="json",
        )
        assert start.status_code == 200, start.content
        execution_id = start.json()["result"]["test_execution_id"]
        execution = SimTestExecution.objects.get(id=execution_id)
        assert execution.execution_metadata["result_sink"] == "sdk"
        assert execution.execution_metadata["harness_job_id"] == str(job.id)

        batch = client.post(
            f"{ALK_BASE}/test-executions/{execution_id}/batch/", {}, format="json"
        )
        assert batch.status_code == 200, batch.content
        call_id = batch.json()["result"]["call_execution_ids"][0]
        with patch("simulate.services.test_executor.TestExecutor._deduct_call_cost"):
            result = client.patch(
                f"{ALK_BASE}/call-executions/{call_id}/result/",
                {"status": "completed", "transcript": _transcript_payload()},
                format="json",
            )

        assert result.status_code == 200, result.content
        call = CallExecution.objects.get(id=call_id)
        assert call.status == CallExecution.CallStatus.COMPLETED

    def test_an_api_key_batch_on_a_native_execution_is_refused(
        self, user, organization, workspace, run_test, scenario
    ):
        execution = SimTestExecution.objects.create(
            run_test=run_test,
            agent_definition=run_test.agent_definition,
            status=SimTestExecution.ExecutionStatus.RUNNING,
            total_scenarios=1,
            scenario_ids=[str(scenario.id)],
        )
        client = _org_key_client(user, organization, workspace)

        batch = client.post(
            f"{ALK_BASE}/test-executions/{execution.id}/batch/", {}, format="json"
        )

        assert batch.status_code == 404, batch.content
        assert not CallExecution.objects.filter(test_execution=execution).exists()
        execution.refresh_from_db()
        assert execution.status == SimTestExecution.ExecutionStatus.RUNNING

    def test_an_api_key_batch_on_a_hosted_runner_execution_is_refused(
        self, user, organization, workspace, run_test, scenario
    ):
        execution = _hosted_runner_execution(run_test, scenario)
        assert execution.execution_metadata["result_sink"] == "hosted_runner"
        client = _org_key_client(user, organization, workspace)

        batch = client.post(
            f"{ALK_BASE}/test-executions/{execution.id}/batch/", {}, format="json"
        )

        assert batch.status_code == 404, batch.content
        call = CallExecution.objects.get(test_execution=execution)
        assert call.call_metadata["alk_batch_claimed"] is False

    def test_a_legacy_sdk_execution_takes_its_next_page(
        self, user, organization, workspace, run_test
    ):
        client = _org_key_client(user, organization, workspace)
        execution_id, next_page = _start_paged_run(client, run_test)
        first_call_id = next_page()
        # As an SDK run started before executions recorded who records their
        # results: no sink, and its first page already allocated.
        execution = SimTestExecution.objects.get(id=execution_id)
        metadata = dict(execution.execution_metadata)
        metadata.pop("result_sink")
        SimTestExecution.objects.filter(id=execution_id).update(
            execution_metadata=metadata
        )

        second_call_id = next_page()

        assert second_call_id != first_call_id
        calls = CallExecution.objects.filter(test_execution_id=execution_id)
        assert calls.count() == 2

    def test_a_legacy_zero_call_sdk_execution_takes_its_first_page(
        self, user, organization, workspace, run_test, scenario
    ):
        client = _org_key_client(user, organization, workspace)
        execution_id, next_page = _start_paged_run(client, run_test)
        # An SDK run started before executions recorded result_sink and before
        # its first /batch page has zero calls and picked_up_by_executor=True.
        execution = SimTestExecution.objects.get(id=execution_id)
        metadata = dict(execution.execution_metadata)
        metadata.pop("result_sink")
        SimTestExecution.objects.filter(id=execution_id).update(
            execution_metadata=metadata
        )
        assert not CallExecution.objects.filter(test_execution_id=execution_id).exists()

        first_call_id = next_page()

        assert first_call_id
        assert CallExecution.objects.filter(test_execution_id=execution_id).count() == 1

        # Negative controls: a native PENDING execution (picked_up_by_executor=False)
        # and an execution with hosted-harness metadata keys are still refused.
        native_pending = SimTestExecution.objects.create(
            run_test=run_test,
            agent_definition=run_test.agent_definition,
            status=SimTestExecution.ExecutionStatus.PENDING,
            picked_up_by_executor=False,
            total_scenarios=1,
            scenario_ids=[str(scenario.id)],
        )
        harness_shaped = SimTestExecution.objects.create(
            run_test=run_test,
            agent_definition=run_test.agent_definition,
            status=SimTestExecution.ExecutionStatus.PENDING,
            picked_up_by_executor=True,
            total_scenarios=1,
            scenario_ids=[str(scenario.id)],
            execution_metadata={"environment_job_id": str(uuid.uuid4())},
        )
        for other in (native_pending, harness_shaped):
            refused = client.post(
                f"{ALK_BASE}/test-executions/{other.id}/batch/", {}, format="json"
            )
            assert refused.status_code == 404, refused.content
            assert not CallExecution.objects.filter(test_execution=other).exists()

    def test_a_call_with_external_runner_and_platform_sink_is_refused(
        self, user, organization, workspace, run_test
    ):
        """A call that still carries external_runner='alk' alongside a call-level
        platform result_sink is refused by sdk_writable_calls even without a
        CreateCallExecution row."""
        from unittest.mock import MagicMock

        from simulate.services.alk_simulate_ingestion import (
            HOSTED_RUNNER_RESULT_SINK,
            with_result_sink,
        )

        client = _org_key_client(user, organization, workspace)
        _, call_ids = _start_and_batch(client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        assert call.call_metadata.get("external_runner") == "alk"
        call.call_metadata = with_result_sink(
            dict(call.call_metadata), HOSTED_RUNNER_RESULT_SINK
        )
        call.save(update_fields=["call_metadata", "updated_at"])
        assert call.call_metadata["external_runner"] == "alk"
        assert call.call_metadata["result_sink"] == HOSTED_RUNNER_RESULT_SINK
        before = _finished_call_snapshot(call)
        storage = MagicMock()

        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as deduct,
        ):
            answers = _per_call_responses(client, call.id)

        for answer in answers:
            assert answer.status_code == 404, answer.content
        deduct.assert_not_called()
        storage.put_object.assert_not_called()
        assert _finished_call_snapshot(call) == before

    def test_the_internal_runner_s_duration_is_held_to_the_longest_call(
        self, api_client, run_test, scenario
    ):
        from django.test import override_settings

        execution = _hosted_runner_execution(run_test, scenario)
        call = CallExecution.objects.get(test_execution=execution)
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_INTERNAL_SECRET}")

        with (
            override_settings(INTERNAL_API_SECRET=_INTERNAL_SECRET),
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as deduct,
        ):
            result = api_client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "duration_seconds": _LONGEST_CALL_SECONDS + 1,
                },
                format="json",
            )

        assert result.status_code == 200, result.content
        assert deduct.call_count == 1
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert call.duration_seconds == _LONGEST_CALL_SECONDS
        assert (
            call.call_metadata["alk_reported_duration_seconds"]
            == _LONGEST_CALL_SECONDS + 1
        )

    @pytest.mark.parametrize("route", ["result", "recording", "status"])
    def test_a_hand_over_as_the_row_is_locked_is_seen_by_the_write(
        self, user, organization, workspace, run_test, route
    ):
        """The view reads the call unlocked. The call is queued for the platform
        to place just as the write takes its row lock; the write, which checks
        the call with the row locked, leaves it as it is."""
        from unittest.mock import MagicMock

        from django.core.files.uploadedfile import SimpleUploadedFile

        from simulate.models.run_test import CreateCallExecution

        client = _org_key_client(user, organization, workspace)
        _, call_ids = _start_and_batch(client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        before = _finished_call_snapshot(call)
        lock_calls = CallExecution.objects.select_for_update
        queued = []

        def _queue_then_lock(*args, **kwargs):
            locking = lock_calls(*args, **kwargs)
            get_locked = locking.get

            def _get(*get_args, **get_kwargs):
                queued.append(call.id)
                CreateCallExecution.objects.get_or_create(
                    call_execution_id=call.id,
                    defaults={
                        "phone_number_id": "",
                        "to_number": "",
                        "system_prompt": "",
                        "metadata": {},
                        "voice_settings": {},
                    },
                )
                return get_locked(*get_args, **get_kwargs)

            locking.get = _get
            return locking

        call_base = f"{ALK_BASE}/call-executions/{call.id}"
        storage = MagicMock()
        with (
            patch.object(
                CallExecution.objects,
                "select_for_update",
                side_effect=_queue_then_lock,
            ),
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.test_executor.TestExecutor._deduct_call_cost"
            ) as deduct,
        ):
            if route == "result":
                response = client.patch(
                    f"{call_base}/result/",
                    {"status": "completed", "transcript": _transcript_payload()},
                    format="json",
                )
            elif route == "recording":
                response = client.post(
                    f"{call_base}/recording/",
                    {"file": SimpleUploadedFile("call.wav", b"RIFFaudio")},
                    format="multipart",
                )
            else:
                response = client.patch(
                    f"{call_base}/status/", {"status": "ongoing"}, format="json"
                )

        # The call was handed over as its row was locked. The refusal rolls the
        # write's transaction back, so the hand-over row itself only survives
        # where the ongoing ping answers without raising.
        assert call.id in queued
        if route == "status":
            assert response.status_code == 200, response.content
            assert response.json()["result"]["updated"] is False
        else:
            assert response.status_code == 404, response.content
        deduct.assert_not_called()
        storage.put_object.assert_not_called()
        assert _finished_call_snapshot(call) == before
        assert call.status == CallExecution.CallStatus.PENDING

    def test_a_build_s_executions_record_that_the_hosted_harness_records_them(
        self, user, organization, workspace, settings
    ):
        from simulate.models import HostedHarnessJob
        from simulate.services.hosted_harness import (
            begin_scenarios,
            create_hosted_job,
            provision_scenarios,
            register_attempt,
        )
        from simulate.tests.test_harness_provider import _v1_payload

        def _persona(key):
            return {
                "scenario_key": key,
                "name": key,
                "role": "customer",
                "situation": f"{key} situation",
                "outcome": f"{key} outcome",
                "persona": {"name": key},
            }

        settings.HARNESS_PUBLIC_BASE_URL = "https://harness.example.test"
        build, _ = create_hosted_job(
            user.organization,
            _v1_payload(scenario_count=1),
            idempotency_key="sink-build",
            workspace=workspace,
        )
        attempt = register_attempt(
            build.id, endpoint_base_url="https://harness.example.test"
        ).attempt
        provisioned = provision_scenarios(
            attempt,
            {
                "operation": "provision",
                "name": "Sink build suite",
                "modality": "text",
                "personas": [_persona("scenario-a")],
            },
        )
        # A separate begin request sees the job that provision just saved.
        attempt.job.refresh_from_db()
        begin_scenarios(
            attempt,
            {
                "run_test_id": provisioned["result"]["run_test_id"],
                "scenario_keys": ["scenario-a"],
            },
        )
        build.refresh_from_db()
        execution = SimTestExecution.no_workspace_objects.get(
            id=build.test_execution_id
        )
        assert execution.execution_metadata["result_sink"] == "hosted_harness"

        # An added scenario extends that execution; started as an execution
        # that does not say who records its results, the extension records it.
        metadata = dict(execution.execution_metadata)
        metadata.pop("result_sink")
        SimTestExecution.no_workspace_objects.filter(id=execution.id).update(
            execution_metadata=metadata
        )
        HostedHarnessJob.no_workspace_objects.filter(id=build.id).update(
            scenario_count=2
        )
        attempt.job.refresh_from_db()
        provision_scenarios(
            attempt,
            {
                "operation": "provision",
                "name": "Sink build suite",
                "modality": "text",
                "personas": [_persona("scenario-a"), _persona("scenario-b")],
            },
        )
        begin_scenarios(
            attempt,
            {
                "run_test_id": str(build.run_test_id),
                "scenario_keys": ["scenario-a", "scenario-b"],
            },
        )

        execution.refresh_from_db()
        assert execution.execution_metadata["result_sink"] == "hosted_harness"
        calls = list(
            CallExecution.no_workspace_objects.filter(test_execution=execution)
        )
        assert len(calls) == 2
        client = _org_key_client(user, organization, workspace)
        for call in calls:
            before = _finished_call_snapshot(call)
            for answer in _per_call_responses(client, call.id):
                assert answer.status_code == 404, answer.content
            assert _finished_call_snapshot(call) == before
        batch = client.post(
            f"{ALK_BASE}/test-executions/{execution.id}/batch/", {}, format="json"
        )
        assert batch.status_code == 404, batch.content


def _completed_sdk_calls(client, run_test):
    """An SDK run of two calls, both finished with results of their own."""
    execution_id, next_page = _start_paged_run(client, run_test)
    call_ids = [next_page(), next_page()]
    with patch("simulate.services.test_executor.TestExecutor._deduct_call_cost"):
        for index, call_id in enumerate(call_ids):
            response = client.patch(
                f"{ALK_BASE}/call-executions/{call_id}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "result_digest": _HELD_DIGESTS[index],
                },
                format="json",
            )
            assert response.status_code == 200, response.content
    execution = SimTestExecution.objects.get(id=execution_id)
    return execution, [CallExecution.objects.get(id=cid) for cid in call_ids]


_HELD_DIGESTS = ("sha256:" + "c" * 64, "sha256:" + "e" * 64)


def _hosted_rerun(execution, calls):
    """Rerun ``calls`` of ``execution`` on the hosted runner, as the rerun
    views do; returns the runner dispatch's arguments."""
    from simulate.views.run_test import _dispatch_hosted_rerun, _reset_for_hosted_rerun

    for call in calls:
        _reset_for_hosted_rerun(execution, call)
    with patch(
        "simulate.temporal.client.start_simulation_runner_workflow",
        return_value="sim-runner-rerun",
    ) as dispatch:
        _dispatch_hosted_rerun(execution, [str(call.id) for call in calls])
    return dispatch.call_args.kwargs


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestHostedRerunHandsOverOnlyItsCalls:
    def test_a_partial_hosted_rerun_hands_over_only_the_chosen_call(
        self, user, organization, workspace, run_test
    ):
        client = _org_key_client(user, organization, workspace)
        execution, (rerun_call, kept_call) = _completed_sdk_calls(client, run_test)

        dispatched = _hosted_rerun(execution, [rerun_call])

        assert dispatched["call_execution_ids"] == [str(rerun_call.id)]
        execution.refresh_from_db()
        assert execution.execution_metadata["result_sink"] == "sdk"
        rerun_call.refresh_from_db()
        assert rerun_call.status == CallExecution.CallStatus.PENDING
        assert rerun_call.call_metadata["result_sink"] == "hosted_runner"
        kept_call.refresh_from_db()
        assert "result_sink" not in kept_call.call_metadata
        kept_before = _finished_call_snapshot(kept_call)
        rerun_before = _finished_call_snapshot(rerun_call)

        with patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct:
            replay = client.patch(
                f"{ALK_BASE}/call-executions/{kept_call.id}/result/",
                {"status": "completed", "result_digest": _HELD_DIGESTS[1]},
                format="json",
            )
            rerun_answers = _per_call_responses(client, rerun_call.id)
            batch = client.post(
                f"{ALK_BASE}/test-executions/{execution.id}/batch/", {}, format="json"
            )

        assert replay.status_code == 200, replay.content
        for answer in rerun_answers:
            assert answer.status_code == 404, answer.content
        # The execution is still the SDK's, but its rerun call is not for it
        # to claim.
        assert batch.status_code == 400, batch.content
        deduct.assert_not_called()
        assert _finished_call_snapshot(kept_call) == kept_before
        assert _finished_call_snapshot(rerun_call) == rerun_before
        assert "alk_batch_claimed" not in rerun_call.call_metadata

    def test_a_full_hosted_rerun_hands_over_every_call(
        self, user, organization, workspace, run_test
    ):
        client = _org_key_client(user, organization, workspace)
        execution, calls = _completed_sdk_calls(client, run_test)

        dispatched = _hosted_rerun(execution, calls)

        assert dispatched["call_execution_ids"] == [str(call.id) for call in calls]
        execution.refresh_from_db()
        assert execution.execution_metadata["result_sink"] == "sdk"
        for call in calls:
            call.refresh_from_db()
            assert call.status == CallExecution.CallStatus.PENDING
            assert call.call_metadata["result_sink"] == "hosted_runner"
            for answer in _per_call_responses(client, call.id):
                assert answer.status_code == 404, answer.content
        batch = client.post(
            f"{ALK_BASE}/test-executions/{execution.id}/batch/", {}, format="json"
        )
        assert batch.status_code == 400, batch.content

    def test_the_hand_over_takes_the_execution_lock_before_it_resets_the_call(
        self, user, organization, workspace, run_test
    ):
        """/batch allocation locks the execution's row first. The hand-over takes
        that lock before it writes the call, so no batch sees the call reset and
        still claimable."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from simulate.views.run_test import _reset_for_hosted_rerun

        client = _org_key_client(user, organization, workspace)
        execution, (call, _) = _completed_sdk_calls(client, run_test)

        with CaptureQueriesContext(connection) as captured:
            _reset_for_hosted_rerun(execution, call)

        statements = [query["sql"] for query in captured.captured_queries]
        execution_lock = next(
            index
            for index, sql in enumerate(statements)
            if '"simulate_test_execution"' in sql and "FOR UPDATE" in sql
        )
        call_locks = [
            index
            for index, sql in enumerate(statements)
            if '"simulate_call_execution"' in sql and "FOR UPDATE" in sql
        ]
        call_writes = [
            index
            for index, sql in enumerate(statements)
            if sql.startswith('UPDATE "simulate_call_execution"')
        ]
        assert call_locks
        assert call_writes
        assert execution_lock < min(call_locks) < min(call_writes)
        call.refresh_from_db()
        assert call.call_metadata["result_sink"] == "hosted_runner"

    def _attach_scenario_dataset(self, scenario, organization, workspace):
        from model_hub.models.choices import DatasetSourceChoices, SourceChoices
        from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

        dataset = Dataset.no_workspace_objects.create(
            name=f"rerun-dataset-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        columns = {
            name: Column.objects.create(
                dataset=dataset,
                name=name,
                data_type="persona" if name == "persona" else "text",
                source=SourceChoices.OTHERS.value,
            )
            for name in ("persona", "situation", "outcome")
        }

        def _add_row(order: int):
            row = Row.objects.create(dataset=dataset, order=order)
            for name, value in (
                ("persona", str({"name": f"Caller {order}"})),
                ("situation", f"Situation {order}"),
                ("outcome", f"Outcome {order}"),
            ):
                Cell.objects.create(
                    dataset=dataset, column=columns[name], row=row, value=value
                )
            return row

        first_row = _add_row(0)
        scenario.dataset = dataset
        scenario.save(update_fields=["dataset"])
        return first_row, _add_row

    def test_internal_batch_on_sdk_execution_claims_only_handed_over_rows(
        self, api_client, user, organization, workspace, run_test, scenario
    ):
        from django.test import override_settings

        _, add_row = self._attach_scenario_dataset(scenario, organization, workspace)
        client = _org_key_client(user, organization, workspace)
        execution_id, call_ids = _start_and_batch(client, run_test)
        assert len(call_ids) == 1
        execution = SimTestExecution.objects.get(id=execution_id)
        assert execution.execution_metadata["result_sink"] == "sdk"

        call_0 = CallExecution.objects.get(id=call_ids[0])
        # An API-key /batch leaves the call-level result sink unset.
        assert "result_sink" not in (call_0.call_metadata or {})
        with patch("simulate.services.test_executor.TestExecutor._deduct_call_cost"):
            finished = client.patch(
                f"{ALK_BASE}/call-executions/{call_0.id}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "result_digest": _HELD_DIGESTS[0],
                    "persona": {"name": "Caller 0"},
                    "scenario": "Situation 0",
                    "ideal_outcome": "Outcome 0",
                },
                format="json",
            )
        assert finished.status_code == 200, finished.content

        # Add a brand-new dataset row and an unstamped unclaimed PENDING row
        # before the hosted rerun of call_0.
        added_row = add_row(1)
        unstamped_row = add_row(2)
        unstamped_call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            phone_number="",
            status=CallExecution.CallStatus.PENDING,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            row_id=str(unstamped_row.id),
            call_metadata={"external_runner": "alk", "alk_batch_claimed": False},
        )

        _hosted_rerun(execution, [call_0])

        batch_url = f"{ALK_BASE}/test-executions/{execution.id}/batch/"
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_INTERNAL_SECRET}")
        with override_settings(INTERNAL_API_SECRET=_INTERNAL_SECRET):
            batch = api_client.post(batch_url, {}, format="json")
            second = api_client.post(batch_url, {}, format="json")

        assert batch.status_code == 200, batch.content
        assert batch.json()["result"]["call_execution_ids"] == [str(call_0.id)]
        assert batch.json()["result"]["has_more"] is False
        assert second.status_code == 400, second.content
        assert not CallExecution.objects.filter(
            test_execution=execution, row_id=str(added_row.id)
        ).exists()

        unstamped_call.refresh_from_db()
        assert unstamped_call.call_metadata["alk_batch_claimed"] is False
        assert "result_sink" not in unstamped_call.call_metadata

        call_0.refresh_from_db()
        assert call_0.call_metadata["result_sink"] == "hosted_runner"
        assert call_0.call_metadata["alk_batch_claimed"] is True
        for answer in _per_call_responses(client, call_0.id):
            assert answer.status_code == 404, answer.content

        # The org API key can still batch its own remaining rows without
        # stamping a call-level sink.
        key_batch = client.post(batch_url, {}, format="json")
        assert key_batch.status_code == 200, key_batch.content
        key_ids = key_batch.json()["result"]["call_execution_ids"]
        assert str(call_0.id) not in key_ids
        assert str(unstamped_call.id) in key_ids
        added_call = CallExecution.objects.get(
            test_execution=execution, row_id=str(added_row.id)
        )
        assert str(added_call.id) in key_ids
        for call_id in key_ids:
            row_call = CallExecution.objects.get(id=call_id)
            assert "result_sink" not in (row_call.call_metadata or {})

    @pytest.mark.parametrize("kind", ["native", "pre_deploy"])
    def test_internal_batch_stamps_added_dataset_row_on_unstamped_execution(
        self, api_client, user, organization, workspace, run_test, scenario, kind
    ):
        from django.test import override_settings

        from simulate.models.run_test import CreateCallExecution

        first_row, add_row = self._attach_scenario_dataset(
            scenario, organization, workspace
        )
        execution = SimTestExecution.objects.create(
            run_test=run_test,
            agent_definition=run_test.agent_definition,
            simulator_agent=run_test.simulator_agent,
            status=SimTestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            scenario_ids=[str(scenario.id)],
            execution_metadata={},
        )
        call_0 = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            phone_number="",
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            row_id=str(first_row.id),
            call_metadata=(
                {"external_runner": "alk", "alk_batch_claimed": True}
                if kind == "pre_deploy"
                else {}
            ),
        )
        if kind == "native":
            CreateCallExecution.objects.create(
                call_execution=call_0,
                phone_number_id="",
                to_number="",
                system_prompt="",
                metadata={},
                voice_settings={},
            )

        # Add a new dataset row and an unstamped unclaimed PENDING row before
        # the hosted rerun.
        added_row = add_row(1)
        pending_row = add_row(2)
        pending_call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            phone_number="",
            status=CallExecution.CallStatus.PENDING,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            row_id=str(pending_row.id),
            call_metadata={"external_runner": "alk", "alk_batch_claimed": False},
        )

        _hosted_rerun(execution, [call_0])

        batch_url = f"{ALK_BASE}/test-executions/{execution.id}/batch/"
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {_INTERNAL_SECRET}")
        with override_settings(INTERNAL_API_SECRET=_INTERNAL_SECRET):
            batch = api_client.post(batch_url, {}, format="json")

        assert batch.status_code == 200, batch.content
        added_call = CallExecution.objects.get(
            test_execution=execution, row_id=str(added_row.id)
        )
        pending_call.refresh_from_db()
        call_0.refresh_from_db()
        returned_ids = set(batch.json()["result"]["call_execution_ids"])
        expected_ids = {
            str(call_0.id),
            str(added_call.id),
            str(pending_call.id),
        }
        assert returned_ids == expected_ids

        client = _org_key_client(user, organization, workspace)
        with patch(
            "simulate.services.test_executor.TestExecutor._deduct_call_cost"
        ) as deduct:
            for call in (call_0, added_call, pending_call):
                assert call.call_metadata["result_sink"] == "hosted_runner"
                assert call.call_metadata["alk_batch_claimed"] is True
                before = _finished_call_snapshot(call)
                for answer in _per_call_responses(client, call.id):
                    assert answer.status_code == 404, answer.content
                assert _finished_call_snapshot(call) == before
        deduct.assert_not_called()

    def test_sealed_retry_runs_execution_rollup_after_releasing_call_lock(
        self, user, organization, workspace, run_test
    ):
        from contextlib import contextmanager

        from django.db import transaction

        from simulate.services import alk_simulate_ingestion as ingestion

        client = _org_key_client(user, organization, workspace)
        execution_id, call_ids = _start_and_batch(client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        with patch("simulate.services.test_executor.TestExecutor._deduct_call_cost"):
            finished = client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/result/",
                {
                    "status": "completed",
                    "transcript": _transcript_payload(),
                    "result_digest": _HELD_DIGESTS[0],
                },
                format="json",
            )
        assert finished.status_code == 200, finished.content

        # Simulate a run still in transport whose initial roll-up failed.
        SimTestExecution.objects.filter(id=execution_id).update(
            status=SimTestExecution.ExecutionStatus.RUNNING
        )
        call.refresh_from_db()

        real_atomic = transaction.atomic
        real_rollup = ingestion._roll_up_external_execution
        atomic_depth = 0
        rollup_depths: list[int] = []

        @contextmanager
        def tracked_atomic(*args, **kwargs):
            nonlocal atomic_depth
            with real_atomic(*args, **kwargs):
                atomic_depth += 1
                try:
                    yield
                finally:
                    atomic_depth -= 1

        def tracked_rollup(target_execution_id):
            rollup_depths.append(atomic_depth)
            return real_rollup(target_execution_id)

        with (
            patch.object(ingestion.transaction, "atomic", side_effect=tracked_atomic),
            patch.object(
                ingestion,
                "_roll_up_external_execution",
                side_effect=tracked_rollup,
            ),
        ):
            outcome = ingestion.ingest_alk_sim_result(
                call,
                organization,
                {"status": "completed", "result_digest": _HELD_DIGESTS[0]},
                refuse_finished=True,
                sdk_caller=True,
            )

        assert outcome.call_execution_id == str(call.id)
        assert outcome.status == "ingested"
        assert outcome.eval_dispatched is False
        assert rollup_depths == [0]
        execution = SimTestExecution.objects.get(id=execution_id)
        assert execution.status == SimTestExecution.ExecutionStatus.EVALUATING

    @pytest.mark.parametrize("is_hosted", [True, False], ids=["hosted", "native"])
    def test_call_rerun_view_does_not_issue_unlocked_save_after_reset(
        self,
        auth_client,
        monkeypatch,
        user,
        organization,
        workspace,
        run_test,
        is_hosted,
    ):
        from simulate.models.run_test import CreateCallExecution
        from simulate.views import run_test as run_test_views

        client = _org_key_client(user, organization, workspace)
        execution, (call, _) = _completed_sdk_calls(client, run_test)
        SimTestExecution.objects.filter(id=execution.id).update(
            status=SimTestExecution.ExecutionStatus.COMPLETED
        )

        in_reset = False
        unlocked_saves = 0
        real_save = CallExecution.save

        def tracked_save(instance, *args, **kwargs):
            nonlocal unlocked_saves
            if not in_reset:
                unlocked_saves += 1
            return real_save(instance, *args, **kwargs)

        monkeypatch.setattr(CallExecution, "save", tracked_save)
        monkeypatch.setattr(
            run_test_views,
            "_hosted_execution_eligible",
            lambda *_args, **_kwargs: is_hosted,
        )
        monkeypatch.setattr(
            run_test_views,
            "_voice_sim_gate_response",
            lambda *_args, **_kwargs: None,
        )

        if is_hosted:
            real_reset = run_test_views._reset_for_hosted_rerun

            def tracked_reset(te, ce):
                nonlocal in_reset
                in_reset = True
                try:
                    return real_reset(te, ce)
                finally:
                    in_reset = False

            monkeypatch.setattr(
                run_test_views,
                "_reset_for_hosted_rerun",
                tracked_reset,
            )
            monkeypatch.setattr(
                run_test_views,
                "_dispatch_hosted_rerun",
                lambda *_args, **_kwargs: "sim-runner-rerun",
            )
        else:
            rerun_view_cls = run_test_views.CallExecutionRerunView
            real_clear = rerun_view_cls._clear_call_execution_data

            def tracked_clear(view_self, ce):
                nonlocal in_reset
                in_reset = True
                try:
                    return real_clear(view_self, ce)
                finally:
                    in_reset = False

            monkeypatch.setattr(
                rerun_view_cls,
                "_clear_call_execution_data",
                tracked_clear,
            )
            monkeypatch.setattr(
                "simulate.temporal.client.rerun_call_executions",
                lambda *_args, **_kwargs: {
                    "workflow_id": "wf-native-rerun",
                    "merged": False,
                },
            )

        response = auth_client.post(
            f"/simulate/test-executions/{execution.id}/rerun-calls/",
            {
                "rerun_type": "call_and_eval",
                "call_execution_ids": [str(call.id)],
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        assert unlocked_saves == 0
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.PENDING
        if is_hosted:
            assert call.call_metadata["result_sink"] == "hosted_runner"
        else:
            assert CreateCallExecution.objects.filter(call_execution=call).exists()


@pytest.mark.integration
@pytest.mark.django_db
class TestBuildVoiceRunnerJob:
    """#149 — the voice branch maps a platform VOICE run test to a voice job
    (VoiceRunConfig shape) with the transport derived from provider + phone."""

    @pytest.fixture(autouse=True)
    def _system_livekit(self, settings):
        # Every non-webrtc voice job runs the simulator on the platform (system)
        # LiveKit, so the build requires LIVEKIT_URL. CI leaves it unset
        # (settings default ""), so provide it here for the whole class.
        settings.LIVEKIT_URL = "wss://sim.livekit.test"

    def _voice_agent(
        self,
        organization,
        workspace,
        *,
        provider=None,
        phone="",
        inbound=True,
        assistant_id="",
        server_url="",
        agent_name="",
    ):
        agent = AgentDefinition.objects.create(
            agent_name="Voice Target",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number=phone,
            inbound=inbound,
            description="Voice agent under test",
            provider=provider,
            assistant_id=assistant_id,
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        if provider in {"vapi", "retell", "livekit"}:
            from simulate.models.agent_definition import ProviderCredentials

            ProviderCredentials.objects.create(
                agent_definition=agent,
                provider_type=provider,
                api_key="secret-key-value",
                api_secret="secret-secret-value" if provider == "livekit" else "",
                assistant_id=assistant_id,
                server_url=server_url,
                agent_name=agent_name,
            )
        return agent

    def _run_test(self, organization, workspace, agent, simulator_agent, scenario):
        rt = RunTest.objects.create(
            name="Voice Run",
            description="voice",
            agent_definition=agent,
            simulator_agent=simulator_agent,
            organization=organization,
            workspace=workspace,
        )
        rt.scenarios.add(scenario)
        return rt

    def _scenario(self, organization, workspace, agent, simulator_agent):
        return Scenarios.objects.create(
            name="Voice Scenario",
            description="A late delivery.",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=organization,
            workspace=workspace,
            agent_definition=agent,
            simulator_agent=simulator_agent,
            status=StatusType.COMPLETED.value,
        )

    def _build(self, organization, workspace, simulator_agent, agent):
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_test_execution,
        )
        from simulate.services.hosted_runner import (
            build_start_runner_job,
            resolve_runner_mode,
        )

        scenario = self._scenario(organization, workspace, agent, simulator_agent)
        rt = self._run_test(organization, workspace, agent, simulator_agent, scenario)
        te = create_alk_sim_test_execution(rt)
        mode = resolve_runner_mode(agent)
        job = build_start_runner_job(
            test_execution_id=str(te.id),
            run_test_id=str(rt.id),
            scenario_ids=[str(scenario.id)],
            mode=mode,
        )
        return job, mode

    def _build_multi(self, organization, workspace, simulator_agent, agent, n):
        """Like ``_build`` but attaches ``n`` scenarios with no dataset rows,
        so the builder derives one persona per scenario (mirrors ``_build``'s
        single-scenario attach)."""
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_test_execution,
        )
        from simulate.services.hosted_runner import (
            build_start_runner_job,
            resolve_runner_mode,
        )

        scenarios = [
            self._scenario(organization, workspace, agent, simulator_agent)
            for _ in range(n)
        ]
        rt = RunTest.objects.create(
            name="Voice Run",
            description="voice",
            agent_definition=agent,
            simulator_agent=simulator_agent,
            organization=organization,
            workspace=workspace,
        )
        rt.scenarios.add(*scenarios)
        te = create_alk_sim_test_execution(rt)
        mode = resolve_runner_mode(agent)
        job = build_start_runner_job(
            test_execution_id=str(te.id),
            run_test_id=str(rt.id),
            scenario_ids=[str(s.id) for s in scenarios],
            mode=mode,
        )
        return job, mode

    def test_resolve_runner_mode(self, organization, workspace):
        from simulate.services.hosted_runner import resolve_runner_mode

        web = self._voice_agent(organization, workspace, provider="vapi", phone="")
        phoned = self._voice_agent(
            organization, workspace, provider="vapi", phone="+15551234567"
        )
        assert resolve_runner_mode(web) == "voice_webrtc"
        assert resolve_runner_mode(phoned) == "voice_sip"

    def test_builds_vapi_websocket_job(self, organization, workspace, simulator_agent):
        agent = self._voice_agent(
            organization, workspace, provider="vapi", phone="", assistant_id="asst_123"
        )
        job, mode = self._build(organization, workspace, simulator_agent, agent)
        assert mode == "voice_webrtc"
        assert job["mode"] == "voice_webrtc"
        assert "spec" not in job
        adef = job["voice"]["agent_definition"]
        assert adef["transport"]["kind"] == "vapi_websocket"
        assert adef["target"] == {
            "provider": "vapi",
            "assistant_id": "asst_123",
            "api_key_env": "VAPI_API_KEY",
        }
        assert job["voice"]["params"]["record_audio"] is True
        # Provider secret resolves from ProviderCredentials, LiveKit from env.
        keys = {r["key"]: r for r in job["metadata"]["secret_env"]}
        assert keys["VAPI_API_KEY"]["manager"] == "provider_credentials"
        assert keys["LIVEKIT_API_KEY"]["manager"] == "env"
        assert job["metadata"]["run_id"] == job["sink"]["test_execution_id"]

    def test_builds_retell_webcall_job(self, organization, workspace, simulator_agent):
        agent = self._voice_agent(
            organization,
            workspace,
            provider="retell",
            phone="",
            assistant_id="agent_xyz",
        )
        job, mode = self._build(organization, workspace, simulator_agent, agent)
        adef = job["voice"]["agent_definition"]
        assert mode == "voice_webrtc"
        assert adef["transport"]["kind"] == "retell_webcall"
        assert adef["target"]["provider"] == "retell"
        assert adef["target"]["agent_id"] == "agent_xyz"
        assert adef["target"]["api_key_env"] == "RETELL_API_KEY"

    def test_builds_webrtc_job_uses_customer_livekit(
        self, organization, workspace, simulator_agent
    ):
        agent = self._voice_agent(
            organization,
            workspace,
            provider="livekit",
            phone="",
            server_url="wss://customer.livekit.cloud",
            agent_name="target-worker",
        )
        job, mode = self._build(organization, workspace, simulator_agent, agent)
        adef = job["voice"]["agent_definition"]
        assert mode == "voice_webrtc"
        assert adef["transport"] == {"kind": "webrtc"}
        assert adef["agent_name"] == "target-worker"
        rt = job["voice"]["livekit_runtime"]
        assert rt["url"] == "wss://customer.livekit.cloud"
        keys = {r["key"]: r for r in job["metadata"]["secret_env"]}
        assert keys["LIVEKIT_API_KEY"]["manager"] == "provider_credentials"
        assert keys["LIVEKIT_API_SECRET"]["field"] == "api_secret"

    def test_dataset_rows_expand_to_one_voice_case_each(
        self, organization, workspace, simulator_agent
    ):
        from model_hub.models.choices import DatasetSourceChoices, SourceChoices
        from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_call_execution_batch,
            create_alk_sim_test_execution,
            precreate_alk_sim_call_executions,
        )
        from simulate.services.hosted_runner import build_start_runner_job

        agent = self._voice_agent(
            organization, workspace, provider="vapi", assistant_id="asst_123"
        )
        dataset = Dataset.no_workspace_objects.create(
            name="ten hosted cases",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        columns = {
            name: Column.objects.create(
                dataset=dataset,
                name=name,
                data_type="persona" if name == "persona" else "text",
                source=SourceChoices.OTHERS.value,
            )
            for name in ("persona", "situation", "outcome", "branch_category")
        }
        for index in range(10):
            row = Row.objects.create(dataset=dataset, order=index)
            row_values = {
                "persona": str({"name": f"Customer {index}", "age_group": "25-35"}),
                "situation": f"Situation {index}",
                "outcome": f"Outcome {index}",
                "branch_category": f"Branch {index}",
            }
            for name, value in row_values.items():
                Cell.objects.create(
                    dataset=dataset, column=columns[name], row=row, value=value
                )

        scenario = self._scenario(organization, workspace, agent, simulator_agent)
        scenario.dataset = dataset
        scenario.save(update_fields=["dataset"])
        run_test = self._run_test(
            organization, workspace, agent, simulator_agent, scenario
        )
        execution = create_alk_sim_test_execution(run_test)
        precreated_ids = precreate_alk_sim_call_executions(execution)
        batch = create_alk_sim_call_execution_batch(execution)

        assert len(precreated_ids) == 10
        assert batch.call_execution_ids == precreated_ids
        assert execution.calls.count() == 10
        assert (
            execution.calls.filter(status=CallExecution.CallStatus.PENDING).count()
            == 10
        )

        job = build_start_runner_job(
            test_execution_id=str(execution.id),
            run_test_id=str(run_test.id),
            scenario_ids=[str(scenario.id)],
            mode="voice_webrtc",
        )

        cases = job["voice"]["scenario"]["dataset"]
        assert len(cases) == 10
        assert [case["persona"]["name"] for case in cases] == [
            f"Customer {index}" for index in range(10)
        ]
        assert cases[4]["situation"] == "Situation 4"
        assert cases[4]["outcome"] == "Outcome 4"
        assert cases[4]["persona"]["branch_category"] == "Branch 4"
        # max_seconds now derives from the simulator's call-duration ceiling
        # (>=120s), not the old flat 120s that cut real calls at ~2 minutes.
        params = job["voice"]["params"]
        assert params["max_seconds"] >= 120.0
        # D15: the child's own deadline (no parent cap to fit under anymore)
        # — the parent's timeout is derived FROM this, not compared against it.
        from simulate.services.hosted_runner import child_run_seconds

        deadline = (
            params["max_seconds"]
            + params["connect_timeout"]
            + params["readiness_timeout"]
            + params["cleanup_timeout"]
            + 60.0
        )
        assert child_run_seconds(params) == int(deadline)

    def test_rerun_scopes_job_to_selected_calls(
        self, organization, workspace, simulator_agent
    ):
        """A scoped rerun (call_execution_ids) builds ONLY those calls' cases, in
        canonical (scenario, row) order regardless of request order — so the
        SDK's positional case→row mapping still lines up with exactly the rows
        that ALK /batch re-adopts. An id outside the execution is rejected."""
        import uuid as _uuid

        from model_hub.models.choices import DatasetSourceChoices, SourceChoices
        from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_call_execution_batch,
            create_alk_sim_test_execution,
            precreate_alk_sim_call_executions,
        )
        from simulate.services.hosted_runner import (
            HostedRunnerBuildError,
            build_start_runner_job,
        )

        agent = self._voice_agent(
            organization, workspace, provider="vapi", assistant_id="asst_123"
        )
        dataset = Dataset.no_workspace_objects.create(
            name="four hosted cases",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        columns = {
            name: Column.objects.create(
                dataset=dataset,
                name=name,
                data_type="persona" if name == "persona" else "text",
                source=SourceChoices.OTHERS.value,
            )
            for name in ("persona", "situation", "outcome")
        }
        for index in range(4):
            row = Row.objects.create(dataset=dataset, order=index)
            for name, value in {
                "persona": str({"name": f"Customer {index}"}),
                "situation": f"Situation {index}",
                "outcome": f"Outcome {index}",
            }.items():
                Cell.objects.create(
                    dataset=dataset, column=columns[name], row=row, value=value
                )

        scenario = self._scenario(organization, workspace, agent, simulator_agent)
        scenario.dataset = dataset
        scenario.save(update_fields=["dataset"])
        run_test = self._run_test(
            organization, workspace, agent, simulator_agent, scenario
        )
        execution = create_alk_sim_test_execution(run_test)
        precreated_ids = precreate_alk_sim_call_executions(execution)
        create_alk_sim_call_execution_batch(execution)
        assert len(precreated_ids) == 4

        # Select rows 3 and 1 (out of 0..3), given out of order on purpose.
        selected = [precreated_ids[3], precreated_ids[1]]
        job = build_start_runner_job(
            test_execution_id=str(execution.id),
            run_test_id=str(run_test.id),
            scenario_ids=[str(scenario.id)],
            mode="voice_webrtc",
            call_execution_ids=selected,
        )
        cases = job["voice"]["scenario"]["dataset"]
        # Exactly the two selected cases, in canonical row order (1 then 3).
        assert [c["persona"]["name"] for c in cases] == ["Customer 1", "Customer 3"]

        # An id outside the execution is rejected (guards the positional map).
        with pytest.raises(HostedRunnerBuildError):
            build_start_runner_job(
                test_execution_id=str(execution.id),
                run_test_id=str(run_test.id),
                scenario_ids=[str(scenario.id)],
                mode="voice_webrtc",
                call_execution_ids=[str(_uuid.uuid4())],
            )

    def test_builds_sip_outbound_job(self, organization, workspace, simulator_agent):
        from django.test import override_settings

        agent = self._voice_agent(
            organization,
            workspace,
            provider="livekit",
            phone="+15551230000",
            inbound=True,
        )
        with override_settings(
            LIVEKIT_OUTBOUND_TRUNK_ID="ST_trunk", PSTN_CALLER_NUMBER="+15550009999"
        ):
            job, mode = self._build(organization, workspace, simulator_agent, agent)
        assert mode == "voice_sip"
        t = job["voice"]["agent_definition"]["transport"]
        assert t["kind"] == "sip_outbound"
        assert t["sip_trunk_id"] == "ST_trunk"
        assert t["sip_number"] == "+15550009999"
        assert t["sip_call_to"] == "+15551230000"
        # Unset TELEPHONY_PROVIDER keeps the default carrier.
        assert job["metadata"]["telephony_provider"] == "twilio"

    def test_sip_outbound_telnyx_uses_only_carrier_scoped_settings(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        agent = self._voice_agent(
            organization,
            workspace,
            provider="livekit",
            phone="+15551230000",
            inbound=True,
        )
        with override_settings(
            TELEPHONY_PROVIDER=" Telnyx ",
            LIVEKIT_OUTBOUND_TRUNK_ID="ST_twilio",
            PSTN_CALLER_NUMBER="+15550009999",
            LIVEKIT_OUTBOUND_TRUNK_ID_TELNYX="ST_telnyx",
            PSTN_CALLER_NUMBER_TELNYX="+15550008888",
        ):
            job, mode = self._build(organization, workspace, simulator_agent, agent)
        assert mode == "voice_sip"
        t = job["voice"]["agent_definition"]["transport"]
        assert t["sip_trunk_id"] == "ST_telnyx"
        assert t["sip_number"] == "+15550008888"
        assert job["metadata"]["telephony_provider"] == "telnyx"

    def test_sip_outbound_telnyx_never_falls_back_to_default_carrier(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._voice_agent(
            organization,
            workspace,
            provider="livekit",
            phone="+15551230000",
            inbound=True,
        )
        with (
            override_settings(
                TELEPHONY_PROVIDER="telnyx",
                LIVEKIT_OUTBOUND_TRUNK_ID="ST_twilio",
                PSTN_CALLER_NUMBER="+15550009999",
                LIVEKIT_OUTBOUND_TRUNK_ID_TELNYX="",
                PSTN_CALLER_NUMBER_TELNYX="",
            ),
            pytest.raises(
                HostedRunnerBuildError, match="LIVEKIT_OUTBOUND_TRUNK_ID_TELNYX"
            ),
        ):
            self._build(organization, workspace, simulator_agent, agent)

    def test_unknown_telephony_provider_fails_phone_builds_only(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        from simulate.services.hosted_runner import HostedRunnerBuildError

        phone_agent = self._voice_agent(
            organization,
            workspace,
            provider="livekit",
            phone="+15551230000",
            inbound=True,
        )
        web_agent = self._voice_agent(
            organization, workspace, provider="vapi", phone="", assistant_id="asst_123"
        )
        with override_settings(
            TELEPHONY_PROVIDER="bogus",
            LIVEKIT_OUTBOUND_TRUNK_ID="ST_trunk",
            PSTN_CALLER_NUMBER="+15550009999",
        ):
            with pytest.raises(
                HostedRunnerBuildError, match="unsupported telephony provider"
            ):
                self._build(organization, workspace, simulator_agent, phone_agent)
            job, mode = self._build(organization, workspace, simulator_agent, web_agent)
        assert mode == "voice_webrtc"
        assert "telephony_provider" not in job["metadata"]

    @pytest.mark.parametrize(
        "bad_phone",
        ["not-e164", "+447911123456", "+18765551234", "+19005551234"],
        ids=["invalid_e164", "unsupported_country", "blocked_1876", "blocked_1900"],
    )
    def test_sip_outbound_refuses_invalid_or_disallowed_contact_number(
        self, organization, workspace, simulator_agent, bad_phone
    ):
        from django.test import override_settings

        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._voice_agent(
            organization,
            workspace,
            provider="livekit",
            phone=bad_phone,
            inbound=True,
        )
        with (
            override_settings(
                LIVEKIT_OUTBOUND_TRUNK_ID="ST_trunk",
                PSTN_CALLER_NUMBER="+15550009999",
                PLATFORM_DIAL_ALLOWED_PREFIXES=["+1"],
                PLATFORM_DIAL_BLOCKED_PREFIXES=["+1876", "+1900"],
            ),
            pytest.raises(HostedRunnerBuildError),
        ):
            self._build(organization, workspace, simulator_agent, agent)

    def test_builds_sip_inbound_job_no_did_at_build(
        self, organization, workspace, simulator_agent
    ):
        # Outbound agent (inbound=False) dials the simulator DID -> sip_inbound;
        # the DID/dispatch rule are leased by the runner activity, not here.
        agent = self._voice_agent(
            organization,
            workspace,
            provider="vapi",
            phone="+15551230000",
            inbound=False,
        )
        job, mode = self._build(organization, workspace, simulator_agent, agent)
        assert mode == "voice_sip"
        t = job["voice"]["agent_definition"]["transport"]
        assert t["kind"] == "sip_inbound"
        assert "dispatch_rule_name" not in t
        assert t["inbound_call_originator"] == "vapi"
        assert job["voice"]["agent_definition"]["provider_evidence"] == {
            "provider": "vapi",
            "call_id_source": "originator_response",
            "poll_interval_seconds": 3,
            "poll_deadline_seconds": 45,
        }

    def test_builds_retell_sip_inbound_job(
        self, organization, workspace, simulator_agent
    ):
        agent = self._voice_agent(
            organization,
            workspace,
            provider="retell",
            phone="+14155550123",
            inbound=False,
            assistant_id="agent_xyz",
        )
        job, mode = self._build(organization, workspace, simulator_agent, agent)
        assert mode == "voice_sip"
        t = job["voice"]["agent_definition"]["transport"]
        assert t["kind"] == "sip_inbound"
        assert t["inbound_call_originator"] == "retell"
        assert t["originator_agent_id"] == "agent_xyz"
        assert t["originator_from_number"] == "+14155550123"
        assert job["voice"]["agent_definition"]["provider_evidence"] == {
            "provider": "retell",
            "call_id_source": "originator_response",
            "poll_interval_seconds": 3,
            "poll_deadline_seconds": 45,
        }
        secret_env = job["metadata"]["secret_env"]
        assert any(
            ref["key"] == "RETELL_API_KEY" and ref["manager"] == "provider_credentials"
            for ref in secret_env
        )

    def test_retell_sip_inbound_missing_agent_id_raises(
        self, organization, workspace, simulator_agent
    ):
        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._voice_agent(
            organization,
            workspace,
            provider="retell",
            phone="+14155550123",
            inbound=False,
            assistant_id="",
        )
        with pytest.raises(HostedRunnerBuildError) as excinfo:
            self._build(organization, workspace, simulator_agent, agent)
        assert (
            str(excinfo.value) == "voice runner job missing retell originator_agent_id"
        )

    def test_retell_sip_inbound_missing_number_raises(self, organization, workspace):
        # An empty contact_number resolves mode to voice_webrtc, not sip_inbound
        # (§7 D7), so the validator can't be reached through build_start_runner_job
        # with a blank number — exercise it directly the way _build_voice_job does.
        from simulate.models.agent_definition import ProviderCredentials
        from simulate.services.hosted_runner import (
            HostedRunnerBuildError,
            _voice_agent_definition,
        )

        agent = self._voice_agent(
            organization,
            workspace,
            provider="retell",
            phone="",
            inbound=False,
            assistant_id="agent_xyz",
        )
        credentials = ProviderCredentials.objects.get(agent_definition=agent)
        with pytest.raises(HostedRunnerBuildError) as excinfo:
            _voice_agent_definition(agent, "retell", "sip_inbound", credentials)
        assert (
            str(excinfo.value)
            == "voice runner job missing retell originator_from_number"
        )

    def test_retell_sip_inbound_malformed_number_raises(
        self, organization, workspace, simulator_agent
    ):
        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._voice_agent(
            organization,
            workspace,
            provider="retell",
            phone="4155550123",
            inbound=False,
            assistant_id="agent_xyz",
        )
        with pytest.raises(HostedRunnerBuildError) as excinfo:
            self._build(organization, workspace, simulator_agent, agent)
        assert (
            str(excinfo.value)
            == "voice runner job invalid retell originator_from_number"
        )

    @pytest.mark.parametrize(
        "number,valid",
        [
            ("+1234567", True),
            ("+123456", False),
            ("+01234567", False),
            ("4155550123", False),
            ("+14155550123\n", False),
        ],
    )
    def test_retell_originator_from_number_e164_boundaries(
        self, organization, workspace, simulator_agent, number, valid
    ):
        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._voice_agent(
            organization,
            workspace,
            provider="retell",
            phone=number,
            inbound=False,
            assistant_id="agent_xyz",
        )
        if valid:
            job, mode = self._build(organization, workspace, simulator_agent, agent)
            assert (
                job["voice"]["agent_definition"]["transport"]["originator_from_number"]
                == number
            )
        else:
            with pytest.raises(HostedRunnerBuildError):
                self._build(organization, workspace, simulator_agent, agent)

    @pytest.mark.parametrize(
        "draft", [True, False], ids=["active-not-latest", "credential-provider"]
    )
    def test_records_dispatched_voice_target(
        self, organization, workspace, simulator_agent, draft
    ):
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_call_execution_batch,
            create_alk_sim_test_execution,
            precreate_alk_sim_call_executions,
        )
        from simulate.services.call_provider import (
            call_agent_provider,
            call_agent_provider_expression,
            execution_agent_provider,
        )
        from simulate.services.hosted_runner import build_start_runner_job

        provider = "vapi" if draft else "retell"
        agent = self._voice_agent(
            organization, workspace, provider=provider, assistant_id="target"
        )
        active = agent.create_version("active", "published", status="active")
        if draft:
            agent.provider = "retell"
            agent.save(update_fields=["provider"])
            agent.create_version("draft", "later", status="draft")
        else:
            active.configuration_snapshot.pop("provider", None)
            active.save(update_fields=["configuration_snapshot"])
        scenario = self._scenario(organization, workspace, agent, simulator_agent)
        rt = self._run_test(organization, workspace, agent, simulator_agent, scenario)
        te = create_alk_sim_test_execution(rt)
        # Hosted RunTest creation only carries an explicit run pin, unlike SDK creation.
        te.agent_version = None
        te.save(update_fields=["agent_version"])
        ids = precreate_alk_sim_call_executions(te)
        job = build_start_runner_job(
            test_execution_id=str(te.id),
            run_test_id=str(rt.id),
            scenario_ids=[str(scenario.id)],
            mode="voice_webrtc",
        )
        assert job["metadata"]["provider"] == provider
        assert create_alk_sim_call_execution_batch(te).call_execution_ids == ids
        call = te.calls.get()
        assert call.agent_version_id == active.id
        assert call_agent_provider(call) == provider
        assert (
            te.calls.annotate(result_provider=call_agent_provider_expression())
            .get()
            .result_provider
            == provider
        )
        assert execution_agent_provider(te) == provider

    def test_pinned_version_snapshot_wins_over_definition_in_full_build(
        self, organization, workspace, simulator_agent
    ):
        """Pins the run to an OLDER version and cuts a NEWER one afterward
        (mirrors an edit reaching the definition columns after a version was
        already pinned), so ``_agent_field``'s own versionless fallback to
        ``latest_version`` cannot coincidentally match the pin — with only
        one version ever created, that fallback would still find the right
        snapshot even if ``agent_version`` were dropped somewhere on the path
        from ``build_start_runner_job`` through to ``_voice_agent_definition``,
        masking a real wiring break.

        Credentials are created once with ``assistant_id=""`` and never
        resynced, so ``credentials.assistant_id`` stays falsy throughout and
        cannot mask either version's own ``assistant_id``."""
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_test_execution,
        )
        from simulate.services.hosted_runner import (
            build_start_runner_job,
            resolve_runner_mode,
        )

        # Outbound target (inbound=False) -> sip_inbound transport, so Retell's
        # originator_from_number / originator_agent_id fields are populated.
        agent = self._voice_agent(
            organization,
            workspace,
            provider="retell",
            phone="+15559999999",
            inbound=False,
            assistant_id="",
        )
        agent.assistant_id = "snap_agent"
        agent.agent_name = "Snap Name"
        agent.description = "snap prompt"
        agent.save(update_fields=["assistant_id", "agent_name", "description"])
        version_pinned = agent.create_version(
            description="pinned version", commit_message="v1", status="active"
        )

        # A later edit reaches the definition columns directly (today's edit
        # endpoints do exactly this) and a new version is cut from it, so
        # latest_version now differs from the pin.
        agent.contact_number = "+15550000001"
        agent.assistant_id = "def_agent"
        agent.agent_name = "Def Name"
        agent.description = "def prompt"
        agent.save(
            update_fields=[
                "contact_number",
                "assistant_id",
                "agent_name",
                "description",
            ]
        )
        agent.create_version(
            description="later edit", commit_message="v2", status="active"
        )
        assert agent.latest_version.id != version_pinned.id

        scenario = self._scenario(organization, workspace, agent, simulator_agent)
        rt = self._run_test(organization, workspace, agent, simulator_agent, scenario)
        rt.agent_version = version_pinned
        rt.save(update_fields=["agent_version"])

        te = create_alk_sim_test_execution(rt)
        assert te.agent_version_id == version_pinned.id  # pin carried to the execution

        mode = resolve_runner_mode(agent, version_pinned)
        assert mode == "voice_sip"
        job = build_start_runner_job(
            test_execution_id=str(te.id),
            run_test_id=str(rt.id),
            scenario_ids=[str(scenario.id)],
            mode=mode,
        )
        transport = job["voice"]["agent_definition"]["transport"]
        assert transport["originator_from_number"] == "+15559999999"
        assert transport["originator_agent_id"] == "snap_agent"
        assert job["voice"]["agent_definition"]["name"] == "Snap Name"
        assert job["voice"]["agent_definition"]["system_prompt"] == "snap prompt"

    def test_pinned_version_snapshot_clears_phone_and_falls_back_to_webrtc(
        self, organization, workspace, simulator_agent
    ):
        """Same two-version wiring as the previous test, but for the
        mode/transport gate rather than the originator fields: the pinned
        version's snapshot silencing contact_number must win over a stale
        phone column, dropping the run to voice_webrtc/retell_webcall with no
        DID lease and no originator."""
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_test_execution,
        )
        from simulate.services.hosted_runner import (
            build_start_runner_job,
            resolve_runner_mode,
        )

        agent = self._voice_agent(
            organization,
            workspace,
            provider="retell",
            phone="+15551234567",
            assistant_id="agent_xyz",
        )
        version = agent.create_version(
            description="pinned for hosted run",
            commit_message="clear phone",
            status="active",
        )
        version.configuration_snapshot = {
            **version.configuration_snapshot,
            "contact_number": "",
        }
        version.save(update_fields=["configuration_snapshot"])

        scenario = self._scenario(organization, workspace, agent, simulator_agent)
        rt = self._run_test(organization, workspace, agent, simulator_agent, scenario)
        rt.agent_version = version
        rt.save(update_fields=["agent_version"])

        te = create_alk_sim_test_execution(rt)
        mode = resolve_runner_mode(agent, version)
        assert mode == "voice_webrtc"
        job = build_start_runner_job(
            test_execution_id=str(te.id),
            run_test_id=str(rt.id),
            scenario_ids=[str(scenario.id)],
            mode=mode,
        )
        transport = job["voice"]["agent_definition"]["transport"]
        assert transport["kind"] == "retell_webcall"
        assert "inbound_call_originator" not in transport

    def _retell_originator_agent(self, organization, workspace):
        return self._voice_agent(
            organization,
            workspace,
            provider="retell",
            phone="+14155550123",
            inbound=False,
            assistant_id="agent_xyz",
        )

    def test_multi_scenario_sip_inbound_originator_refused_without_reuse(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=False):
            with pytest.raises(HostedRunnerBuildError) as excinfo:
                self._build_multi(organization, workspace, simulator_agent, agent, 3)
        message = str(excinfo.value)
        assert "3 scenario rows" in message
        assert "select a single scenario row" in message
        assert "HOSTED_RUNNER_LEASED_ROOM_REUSE" in message

    def test_multi_scenario_sip_inbound_originator_builds_with_reuse_on(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=True):
            job, mode = self._build_multi(
                organization, workspace, simulator_agent, agent, 3
            )
        assert mode == "voice_sip"
        params = job["voice"]["params"]
        assert params["max_concurrency"] == 1
        # The budget follows the rows: each call keeps the full ceiling and the
        # cleanup carries the other calls plus one drain allowance per call.
        assert params["max_seconds"] == 30 * 60.0
        fixed_overhead = params["connect_timeout"] + params["readiness_timeout"] + 60.0
        leased_overhead = fixed_overhead + params["connect_timeout"]
        assert params["cleanup_timeout"] == (
            2 * params["max_seconds"] + 3 * leased_overhead - fixed_overhead + 30.0
        )

    def test_switch_off_ignores_env_true(
        self, organization, workspace, simulator_agent, monkeypatch
    ):
        from django.test import override_settings

        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._retell_originator_agent(organization, workspace)
        monkeypatch.setenv("HOSTED_RUNNER_LEASED_ROOM_REUSE", "true")
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=False):
            with pytest.raises(HostedRunnerBuildError):
                self._build_multi(organization, workspace, simulator_agent, agent, 3)

    def test_single_scenario_sip_inbound_originator_builds_with_reuse_off(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=False):
            job, mode = self._build(organization, workspace, simulator_agent, agent)
        assert mode == "voice_sip"

    def test_multi_scenario_sip_inbound_no_originator_builds_with_reuse_off(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        agent = self._voice_agent(
            organization,
            workspace,
            provider="livekit",
            phone="+15551230000",
            inbound=False,
        )
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=False):
            job, mode = self._build_multi(
                organization, workspace, simulator_agent, agent, 3
            )
        assert mode == "voice_sip"
        transport = job["voice"]["agent_definition"]["transport"]
        assert transport["kind"] == "sip_inbound"
        assert "inbound_call_originator" not in transport

    def test_multi_scenario_sip_outbound_builds_with_reuse_off(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        agent = self._voice_agent(
            organization,
            workspace,
            provider="livekit",
            phone="+15551230000",
            inbound=True,
        )
        with override_settings(
            HOSTED_RUNNER_LEASED_ROOM_REUSE=False,
            LIVEKIT_OUTBOUND_TRUNK_ID="ST_trunk",
            PSTN_CALLER_NUMBER="+15550009999",
        ):
            job, mode = self._build_multi(
                organization, workspace, simulator_agent, agent, 3
            )
        assert mode == "voice_sip"
        assert job["voice"]["agent_definition"]["transport"]["kind"] == "sip_outbound"

    def test_multi_scenario_web_transport_builds_with_reuse_off(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        agent = self._voice_agent(
            organization, workspace, provider="vapi", phone="", assistant_id="asst_123"
        )
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=False):
            job, mode = self._build_multi(
                organization, workspace, simulator_agent, agent, 3
            )
        assert mode == "voice_webrtc"

    def test_leased_room_budget_default_ceiling_n3(
        self, organization, workspace, simulator_agent
    ):
        # D15: max_seconds is the call ceiling, full stop — no per-case
        # shrink for however many rows are leased into one room.
        from django.test import override_settings

        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=True):
            job, _ = self._build_multi(
                organization, workspace, simulator_agent, agent, 3
            )
        assert job["voice"]["params"]["max_seconds"] == 1800.0

    def test_leased_room_budget_two_minute_ceiling_n3(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        simulator_agent.max_call_duration_in_minutes = 2
        simulator_agent.save(update_fields=["max_call_duration_in_minutes"])
        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=True):
            job, _ = self._build_multi(
                organization, workspace, simulator_agent, agent, 3
            )
        assert job["voice"]["params"]["max_seconds"] == 120.0

    def test_leased_room_budget_two_minute_ceiling_n6_builds(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        simulator_agent.max_call_duration_in_minutes = 2
        simulator_agent.save(update_fields=["max_call_duration_in_minutes"])
        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=True):
            job, _ = self._build_multi(
                organization, workspace, simulator_agent, agent, 6
            )
        assert job["voice"]["params"]["max_seconds"] == 120.0

    def test_leased_room_budget_two_minute_ceiling_n10_builds(
        self, organization, workspace, simulator_agent
    ):
        # D15: a row count that used to be refused now simply builds — the
        # child owns however long its own budget needs to be.
        from django.test import override_settings

        simulator_agent.max_call_duration_in_minutes = 2
        simulator_agent.save(update_fields=["max_call_duration_in_minutes"])
        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=True):
            job, _ = self._build_multi(
                organization, workspace, simulator_agent, agent, 10
            )
        assert job["voice"]["params"]["max_seconds"] == 120.0

    def test_leased_room_reuse_defaults_off(
        self, organization, workspace, simulator_agent
    ):
        # Issue 3: the committed default is off, so a multi-row originator run
        # is refused without any override until the reuse-capable kit is on.
        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._retell_originator_agent(organization, workspace)
        with pytest.raises(HostedRunnerBuildError) as excinfo:
            self._build_multi(organization, workspace, simulator_agent, agent, 3)
        assert "HOSTED_RUNNER_LEASED_ROOM_REUSE" in str(excinfo.value)

    def test_leased_room_admission_refuses_excess_rows(
        self, organization, workspace, simulator_agent
    ):
        # Issue 2: even with reuse on, a leased-number run over the case cap is
        # refused before any number is leased.
        from django.test import override_settings

        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(
            HOSTED_RUNNER_LEASED_ROOM_REUSE=True,
            HOSTED_RUNNER_LEASED_ROOM_MAX_CASES=2,
        ):
            with pytest.raises(HostedRunnerBuildError) as excinfo:
                self._build_multi(organization, workspace, simulator_agent, agent, 3)
        assert "capped at 2" in str(excinfo.value)

    def test_leased_room_admission_refuses_excess_wallclock(
        self, organization, workspace, simulator_agent
    ):
        # Issue 2: a run within the case cap but over the wall-clock cap is
        # still refused before the lease.
        from django.test import override_settings

        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(
            HOSTED_RUNNER_LEASED_ROOM_REUSE=True,
            HOSTED_RUNNER_LEASED_ROOM_MAX_CASES=0,
            HOSTED_RUNNER_LEASED_ROOM_MAX_WALLCLOCK_SECONDS=60,
        ):
            with pytest.raises(HostedRunnerBuildError) as excinfo:
                self._build_multi(organization, workspace, simulator_agent, agent, 3)
        assert "cap" in str(excinfo.value)

    def test_leased_room_admission_disabled_with_zero_caps(
        self, organization, workspace, simulator_agent
    ):
        # Issue 2 + re-review: admission now has a global layer as well as the
        # leased one, so fully disabling it means zeroing both. With all four
        # caps at 0 a large run builds.
        from django.test import override_settings

        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(
            HOSTED_RUNNER_LEASED_ROOM_REUSE=True,
            HOSTED_RUNNER_MAX_CASES=0,
            HOSTED_RUNNER_MAX_WALLCLOCK_SECONDS=0,
            HOSTED_RUNNER_LEASED_ROOM_MAX_CASES=0,
            HOSTED_RUNNER_LEASED_ROOM_MAX_WALLCLOCK_SECONDS=0,
        ):
            job, mode = self._build_multi(
                organization, workspace, simulator_agent, agent, 40
            )
        assert mode == "voice_sip"

    def test_sip_outbound_admission_refuses_excess_wallclock(
        self, organization, workspace, simulator_agent
    ):
        # Re-review: the wall-clock bound must cover every hosted voice job, not
        # only the leased-DID path. sip_outbound is forced serial, so an
        # oversized dataset reserves a runner child slot without bound; refuse
        # it before the workflow is dispatched.
        from django.test import override_settings

        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._voice_agent(
            organization,
            workspace,
            provider="livekit",
            phone="+15551230000",
            inbound=True,
        )
        with override_settings(
            LIVEKIT_OUTBOUND_TRUNK_ID="ST_trunk",
            PSTN_CALLER_NUMBER="+15550009999",
            HOSTED_RUNNER_MAX_WALLCLOCK_SECONDS=600,
        ):
            with pytest.raises(HostedRunnerBuildError) as excinfo:
                self._build_multi(organization, workspace, simulator_agent, agent, 3)
        message = str(excinfo.value)
        assert "cap" in message
        assert "HOSTED_RUNNER_MAX_WALLCLOCK_SECONDS" in message

    def test_sip_outbound_admission_refuses_excess_rows(
        self, organization, workspace, simulator_agent
    ):
        # The global case cap also protects the non-leased telephony path.
        from django.test import override_settings

        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._voice_agent(
            organization,
            workspace,
            provider="livekit",
            phone="+15551230000",
            inbound=True,
        )
        with override_settings(
            LIVEKIT_OUTBOUND_TRUNK_ID="ST_trunk",
            PSTN_CALLER_NUMBER="+15550009999",
            HOSTED_RUNNER_MAX_CASES=2,
        ):
            with pytest.raises(HostedRunnerBuildError) as excinfo:
                self._build_multi(organization, workspace, simulator_agent, agent, 3)
        assert "capped at 2" in str(excinfo.value)

    def test_web_transport_admission_refuses_excess_wallclock(
        self, organization, workspace, simulator_agent
    ):
        # The global wall-clock bound covers non-telephony webrtc too, not only
        # the telephony paths — a serial or low-concurrency web run has the same
        # unbounded child-slot problem. The cap is set below the minimum
        # per-case budget so the refusal holds regardless of the fixture's call
        # ceiling or the credentials' default concurrency.
        from django.test import override_settings

        from simulate.services.hosted_runner import HostedRunnerBuildError

        agent = self._voice_agent(
            organization,
            workspace,
            provider="vapi",
            phone="",
            assistant_id="asst_123",
        )
        with override_settings(HOSTED_RUNNER_MAX_WALLCLOCK_SECONDS=100):
            with pytest.raises(HostedRunnerBuildError) as excinfo:
                self._build_multi(organization, workspace, simulator_agent, agent, 3)
        assert "HOSTED_RUNNER_MAX_WALLCLOCK_SECONDS" in str(excinfo.value)

    def test_admission_env_int_is_lenient(self, monkeypatch):
        # Issue B: a bad HOSTED_RUNNER_*_MAX_* override must fall back to the
        # default rather than crash settings import with a ValueError.
        from tfc.settings.settings import _admission_env_int

        for bad in ("not-an-int", "", "  ", "12.5"):
            monkeypatch.setenv("FI_TEST_ADMISSION_INT", bad)
            assert _admission_env_int("FI_TEST_ADMISSION_INT", 25) == 25
        monkeypatch.delenv("FI_TEST_ADMISSION_INT", raising=False)
        assert _admission_env_int("FI_TEST_ADMISSION_INT", 25) == 25
        monkeypatch.setenv("FI_TEST_ADMISSION_INT", "50")
        assert _admission_env_int("FI_TEST_ADMISSION_INT", 25) == 50

    def _assert_leased_deadline_identity(self, job, case_count):
        """D15: pin ``cleanup_timeout`` and the derived child deadline from
        the budget constants (not by echoing the function's own output), so a
        regression that reverts to the old per-case shrink is caught here
        even though every other assertion in this class only pins
        ``max_seconds``."""
        from simulate.services.hosted_runner import child_run_seconds

        connect_timeout = 60.0
        readiness_timeout = 120.0
        base_cleanup = 30.0
        fixed_overhead = connect_timeout + readiness_timeout + 60.0
        leased_overhead = fixed_overhead + connect_timeout

        params = job["voice"]["params"]
        max_seconds = params["max_seconds"]
        cleanup_timeout = (
            (case_count - 1) * max_seconds
            + case_count * leased_overhead
            - fixed_overhead
            + base_cleanup
        )
        assert params["cleanup_timeout"] == cleanup_timeout
        run_seconds = child_run_seconds(params)
        expected = case_count * (max_seconds + leased_overhead) + base_cleanup
        assert run_seconds == expected

    def test_leased_room_budget_fits_every_case_n3(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=True):
            job, _ = self._build_multi(
                organization, workspace, simulator_agent, agent, 3
            )
        self._assert_leased_deadline_identity(job, 3)

    def test_leased_room_budget_fits_every_case_n5(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=True):
            job, _ = self._build_multi(
                organization, workspace, simulator_agent, agent, 5
            )
        self._assert_leased_deadline_identity(job, 5)

    def test_leased_room_budget_fits_every_case_n2(
        self, organization, workspace, simulator_agent
    ):
        # N=2 used to disagree with the N>=3 formula only because the old
        # max_cleanup clamp bound differently at low case counts; with the
        # clamp gone, the same identity now covers every N >= 2 uniformly.
        from django.test import override_settings

        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=True):
            job, _ = self._build_multi(
                organization, workspace, simulator_agent, agent, 2
            )
        assert job["voice"]["params"]["max_seconds"] == 1800.0
        self._assert_leased_deadline_identity(job, 2)

    def test_single_scenario_leased_budget_untouched_at_defaults(
        self, organization, workspace, simulator_agent
    ):
        # The single-case drain allowance lives in cleanup_timeout, not
        # max_seconds — unaffected by D15 either way.
        from django.test import override_settings

        from simulate.services.hosted_runner import child_run_seconds

        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=False):
            job, _ = self._build(organization, workspace, simulator_agent, agent)
        params = job["voice"]["params"]
        leased_overhead = 300.0

        assert params["max_seconds"] == 1800.0
        assert params["cleanup_timeout"] == 90.0
        run_seconds = child_run_seconds(params)
        need = params["max_seconds"] + leased_overhead + 30
        assert need == 2130.0
        assert run_seconds == 2130.0
        assert run_seconds == need

    def test_single_scenario_leased_budget_at_55_minute_ceiling(
        self, organization, workspace, simulator_agent
    ):
        # D15: the single-case clamp that used to cap max_seconds at 3180s is
        # gone — the full 55-minute ceiling (3300s) now passes through.
        from django.test import override_settings

        from simulate.services.hosted_runner import child_run_seconds

        simulator_agent.max_call_duration_in_minutes = 55
        simulator_agent.save(update_fields=["max_call_duration_in_minutes"])
        agent = self._retell_originator_agent(organization, workspace)
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=False):
            job, _ = self._build(organization, workspace, simulator_agent, agent)
        params = job["voice"]["params"]
        leased_overhead = 300.0

        assert params["max_seconds"] == 3300.0
        assert params["cleanup_timeout"] == 90.0
        run_seconds = child_run_seconds(params)
        need = params["max_seconds"] + leased_overhead + 30
        assert need == 3630.0
        assert run_seconds == 3630.0
        assert run_seconds == need

    def test_sip_outbound_multi_scenario_budget_untouched_n7(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        agent = self._voice_agent(
            organization,
            workspace,
            provider="livekit",
            phone="+15551230000",
            inbound=True,
        )
        with override_settings(
            HOSTED_RUNNER_LEASED_ROOM_REUSE=True,
            LIVEKIT_OUTBOUND_TRUNK_ID="ST_trunk",
            PSTN_CALLER_NUMBER="+15550009999",
        ):
            job, _ = self._build_multi(
                organization, workspace, simulator_agent, agent, 7
            )
        assert job["voice"]["agent_definition"]["transport"]["kind"] == "sip_outbound"
        # sip_outbound is untouched by D12 — today's value, unshortened.
        assert job["voice"]["params"]["max_seconds"] == 1800.0

    def test_no_originator_sip_inbound_budget_untouched_n7(
        self, organization, workspace, simulator_agent
    ):
        from django.test import override_settings

        agent = self._voice_agent(
            organization,
            workspace,
            provider="livekit",
            phone="+15551230000",
            inbound=False,
        )
        with override_settings(HOSTED_RUNNER_LEASED_ROOM_REUSE=True):
            job, _ = self._build_multi(
                organization, workspace, simulator_agent, agent, 7
            )
        transport = job["voice"]["agent_definition"]["transport"]
        assert transport["kind"] == "sip_inbound"
        assert "inbound_call_originator" not in transport
        # No-originator sip_inbound is untouched by D12 — today's value.
        assert job["voice"]["params"]["max_seconds"] == 1800.0


class TestHostedRunnerActivityHelpers:
    def test_default_voice_simulator_uses_openai(self, monkeypatch, settings):
        from simulate.services.hosted_runner import _voice_simulator_config

        settings.SIMULATOR_LLM_PROVIDER = ""
        settings.SIMULATOR_LLM_MODEL = ""
        monkeypatch.delenv("SIMULATOR_LLM_PROVIDER", raising=False)
        monkeypatch.delenv("SIMULATOR_LLM_MODEL", raising=False)

        simulator = _voice_simulator_config()

        assert simulator["llm"] == {
            "provider": "openai",
            "model": "gpt-4.1",
        }

    def test_voice_simulator_uses_single_dataset_language(self, settings):
        from simulate.services.hosted_runner import _voice_simulator_config

        settings.SIMULATOR_STT_LANGUAGE = ""
        settings.SIMULATOR_TTS_PROVIDER = ""
        settings.SIMULATOR_TTS_MODEL = ""

        simulator = _voice_simulator_config([{"persona": {"language": "arabic"}}])

        assert simulator["stt"]["language"] == "ar"
        # TTS is routed by language: a non-English persona uses the multilingual
        # streaming Gemini voice (Deepgram Aura-2 is English-only), so it's spoken
        # natively rather than as English gibberish.
        assert simulator["tts"]["provider"] == "gemini"
        assert simulator["tts"]["model"] == "gemini-3.1-flash-tts-preview"

        english = _voice_simulator_config([{"persona": {"language": "english"}}])
        assert english["tts"]["provider"] == "deepgram"

    def test_voice_conversation_direction_follows_agent_call_direction(self):
        from simulate.services.hosted_runner import _voice_params

        # Inbound target receives the call → the simulator (caller) opens
        # (simulator_first), matching native ee/voice first_message_mode.
        assert (
            _voice_params("webrtc", inbound=True)["conversation_direction"]
            == "simulator_first"
        )
        # Outbound target places the call → the target opens (agent_first).
        assert (
            _voice_params("webrtc", inbound=False)["conversation_direction"]
            == "agent_first"
        )
        # Retell has no per-call first-message control → pinned to simulator_first
        # in both directions (its outbound/target-opens case is unsupported).
        assert (
            _voice_params("retell_webcall", inbound=True)["conversation_direction"]
            == "simulator_first"
        )
        assert (
            _voice_params("retell_webcall", inbound=False)["conversation_direction"]
            == "simulator_first"
        )

    @pytest.mark.parametrize("case_count", [1, 3, 5, 20, 40])
    @pytest.mark.parametrize("max_call_minutes", [30, 2, 55])
    def test_leased_budget_never_shrinks_or_refuses(self, case_count, max_call_minutes):
        # D15: the builder no longer clamps against a parent cap or refuses a
        # row count — max_seconds always equals the call ceiling, and
        # cleanup_timeout/run_seconds follow the child's own deadline
        # identity, however large. 55 min is where the deleted max_seconds
        # clamp used to bind (3240s), so this sweep now catches that
        # regression without a DB-backed test.
        from simulate.services.hosted_runner import _voice_params, child_run_seconds

        params = _voice_params(
            "sip_inbound",
            inbound=False,
            case_count=case_count,
            max_concurrency=5,
            max_call_minutes=max_call_minutes,
            leased_room=True,
        )
        ceiling = float(max(120, max_call_minutes * 60))
        assert params["max_seconds"] == ceiling

        connect_timeout = 60.0
        readiness_timeout = 120.0
        base_cleanup = 30.0
        fixed_overhead = connect_timeout + readiness_timeout + 60.0
        leased_overhead = fixed_overhead + connect_timeout
        if case_count > 1:
            expected_cleanup = (
                (case_count - 1) * ceiling
                + case_count * leased_overhead
                - fixed_overhead
                + base_cleanup
            )
        else:
            # N = 1 form: the single-case drain allowance, no accumulation.
            expected_cleanup = base_cleanup + connect_timeout
        assert params["cleanup_timeout"] == expected_cleanup

        run_seconds = child_run_seconds(params)
        assert run_seconds == case_count * (ceiling + leased_overhead) + base_cleanup

    def test_child_run_seconds_rounds_a_fractional_sum_up(self):
        # A fractional term (cleanup_timeout=30.5) must round the parent's
        # derived deadline UP, never down — truncation could leave the
        # child's own budget a fraction of a second longer than what the
        # parent is willing to wait for it.
        from simulate.services.hosted_runner import child_run_seconds

        params = {
            "max_seconds": 1800.0,
            "connect_timeout": 60.0,
            "readiness_timeout": 120.0,
            "cleanup_timeout": 30.5,
        }
        # kit sum = 1800 + 60 + 120 + 30.5 + 60 = 2070.5
        assert child_run_seconds(params) == 2071

    def test_non_leased_web_budget_unclamped_n1_n2_matched_n7_grows(self):
        # N=1/N=2 never hit HEAD's cap, so both fields are byte-identical to
        # before; N=7 only changes cleanup_timeout — HEAD clamped it to 1470
        # (0.9 * the old 65-minute constant, minus overhead), the unclamped
        # identity now gives 2100. max_seconds is unaffected at every N since
        # a single case never needed the deleted clamp either.
        from simulate.services.hosted_runner import _voice_params

        for case_count, expected_cleanup in ((1, 30.0), (2, 30.0), (7, 2100.0)):
            params = _voice_params(
                "webrtc",
                inbound=True,
                case_count=case_count,
                max_concurrency=5,
                max_call_minutes=30,
                leased_room=False,
            )
            assert params["max_seconds"] == 1800.0
            assert params["cleanup_timeout"] == expected_cleanup

    def test_no_originator_sip_inbound_budget_unclamped_n1_matched_n7_grows(self):
        # Telephony without a leased room serialises every case
        # (effective_concurrency pinned to 1), so N=7's unclamped
        # cleanup_timeout (12450) grows far past HEAD's capped 1470 — the
        # child now gets the whole real drain instead of a truncated one.
        from simulate.services.hosted_runner import _voice_params

        for case_count, expected_cleanup in ((1, 30.0), (7, 12450.0)):
            params = _voice_params(
                "sip_inbound",
                inbound=False,
                case_count=case_count,
                max_concurrency=5,
                max_call_minutes=30,
                leased_room=False,
            )
            assert params["max_seconds"] == 1800.0
            assert params["cleanup_timeout"] == expected_cleanup

    def test_resolve_agent_inbound_prefers_version_snapshot(self):
        """Once the pinned version has a snapshot dict, it alone decides
        inbound/outbound — same whole-dict precedence as ``_agent_field``. A
        key it lacks means "unset" (defaults to inbound=True); the
        ``AgentDefinition.inbound`` column is NOT consulted in that case, only
        when the agent has no version at all (no snapshot dict). This stops a
        later definition-level toggle from reaching back and flipping the call
        direction of an older pinned version that predates it."""
        from types import SimpleNamespace

        from simulate.services.hosted_runner import _resolve_agent_inbound

        agent_def_outbound = SimpleNamespace(inbound=False)
        agent_def_inbound = SimpleNamespace(inbound=True)

        # Snapshot True overrides a stale outbound column (the bug we hit).
        version = SimpleNamespace(configuration_snapshot={"inbound": True})
        assert _resolve_agent_inbound(version, agent_def_outbound) is True

        # String "false" must not be truthy (bool("false") is True).
        version = SimpleNamespace(configuration_snapshot={"inbound": "false"})
        assert _resolve_agent_inbound(version, agent_def_inbound) is False
        version = SimpleNamespace(configuration_snapshot={"inbound": "true"})
        assert _resolve_agent_inbound(version, agent_def_outbound) is True

        # Snapshot missing the key → default inbound=True; the column is NOT
        # consulted (a versioned run must not see a later column edit).
        version = SimpleNamespace(configuration_snapshot={})
        assert _resolve_agent_inbound(version, agent_def_outbound) is True
        assert _resolve_agent_inbound(version, agent_def_inbound) is True

        # No version at all → column fallback (default inbound when absent).
        assert _resolve_agent_inbound(None, agent_def_outbound) is False
        assert _resolve_agent_inbound(None, SimpleNamespace()) is True

    """The DID pool is touched only for sip_inbound (mirrors _needs_phone)."""

    def test_inject_did_slot_pins_pool_trunk_only_for_non_default_carrier(self):
        from simulate.temporal.activities.hosted_runner import _inject_did_slot

        def _job():
            return {
                "voice": {
                    "agent_definition": {"transport": {"kind": "sip_inbound"}},
                    "params": {},
                },
                "metadata": {},
            }

        slot = {
            "did": "+15557654321",
            "dispatch_rule_name": "rule-1",
            "slot_id": "s1",
            "pool_trunk_id": " ST_pool ",
        }
        telnyx = _job()
        _inject_did_slot(telnyx, {**slot, "provider": "telnyx"})
        t = telnyx["voice"]["agent_definition"]["transport"]
        assert t["sip_inbound_trunk_id"] == "ST_pool"
        assert t["dispatch_rule_name"] == "rule-1"
        # The DID still goes to metadata only, never voice.params.
        assert telnyx["metadata"]["leased_did"] == "+15557654321"
        assert "inbound_did" not in telnyx["voice"]["params"]

        # The default carrier's lease also reports its pool trunk; its job
        # stays exactly as before.
        default = _job()
        _inject_did_slot(default, slot)
        assert (
            "sip_inbound_trunk_id"
            not in default["voice"]["agent_definition"]["transport"]
        )

        # sip_outbound never takes a leased trunk.
        outbound = {
            "voice": {"agent_definition": {"transport": {"kind": "sip_outbound"}}},
            "metadata": {},
        }
        _inject_did_slot(outbound, {**slot, "provider": "telnyx"})
        assert (
            "sip_inbound_trunk_id"
            not in outbound["voice"]["agent_definition"]["transport"]
        )

    def test_job_telephony_provider_defaults_and_refuses_unknown(self):
        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities.hosted_runner import (
            _job_telephony_provider,
        )

        assert _job_telephony_provider({}) == "twilio"
        assert _job_telephony_provider({"metadata": None}) == "twilio"
        assert _job_telephony_provider({"metadata": {"telephony_provider": ""}}) == (
            "twilio"
        )
        assert (
            _job_telephony_provider({"metadata": {"telephony_provider": " TELNYX "}})
            == "telnyx"
        )
        with pytest.raises(ApplicationError) as excinfo:
            _job_telephony_provider({"metadata": {"telephony_provider": "--store"}})
        assert excinfo.value.type == "unsupported_telephony_provider"
        assert excinfo.value.non_retryable is True

    def test_inject_did_slot_only_for_sip_inbound(self):
        from simulate.temporal.activities.hosted_runner import (
            _child_environment,
            _inject_did_slot,
        )

        slot = {
            "did": "+15557654321",
            "dispatch_rule_name": "rule-1",
            "room_name": "sim-slot-01",
            "slot_id": "s1",
        }
        inbound = {
            "voice": {
                "agent_definition": {"transport": {"kind": "sip_inbound"}},
                "livekit_runtime": {"room_name": "hosted-{test_case_id}"},
                "params": {},
                "scenario": {"dataset": [{"persona": {"name": "Caller"}}]},
            },
            "metadata": {},
        }
        _inject_did_slot(inbound, slot)
        t = inbound["voice"]["agent_definition"]["transport"]
        assert t["dispatch_rule_name"] == "rule-1"
        assert inbound["metadata"]["leased_did"] == "+15557654321"
        # Never in voice.params — the SDK splats params as kwargs and has no
        # inbound_did parameter, so a stray key there raises TypeError.
        assert "inbound_did" not in inbound["voice"]["params"]
        assert _child_environment(inbound)["LIVEKIT_INBOUND_DID"] == "+15557654321"
        assert inbound["voice"]["livekit_runtime"] == {
            "room_name": "sim-slot-01",
            "room_name_verbatim": True,
        }

        outbound = {
            "voice": {
                "agent_definition": {
                    "transport": {"kind": "sip_outbound", "sip_call_to": "+1"}
                }
            }
        }
        _inject_did_slot(outbound, slot)
        # sip_outbound dials the target directly; never consumes a leased DID.
        assert (
            "dispatch_rule_name"
            not in (outbound["voice"]["agent_definition"]["transport"])
        )

    def test_inject_did_slot_pins_multi_row_originator_job(self):
        # The multi-scenario reuse population (an originator job): pinned
        # identically to the single-row case.
        from simulate.temporal.activities.hosted_runner import _inject_did_slot

        slot = {
            "did": "+15557654321",
            "dispatch_rule_name": "rule-1",
            "room_name": "sim-slot-01",
            "slot_id": "s1",
        }
        job = {
            "voice": {
                "agent_definition": {
                    "transport": {
                        "kind": "sip_inbound",
                        "inbound_call_originator": "retell",
                    }
                },
                "livekit_runtime": {"room_name": "hosted-{test_case_id}"},
                "params": {},
                "scenario": {
                    "dataset": [
                        {"persona": {"name": "A"}},
                        {"persona": {"name": "B"}},
                        {"persona": {"name": "C"}},
                    ]
                },
            },
            "metadata": {},
        }
        _inject_did_slot(job, slot)
        assert job["voice"]["livekit_runtime"] == {
            "room_name": "sim-slot-01",
            "room_name_verbatim": True,
        }

    def test_inject_did_slot_leaves_multi_row_no_originator_job_templated(self):
        # A multi-row job without an originator is not the reuse population —
        # the guard and D12 budget do not cover it, so it keeps the templated
        # runtime exactly as today.
        from simulate.temporal.activities.hosted_runner import _inject_did_slot

        slot = {
            "did": "+15557654321",
            "dispatch_rule_name": "rule-1",
            "room_name": "sim-slot-01",
            "slot_id": "s1",
        }
        job = {
            "voice": {
                "agent_definition": {"transport": {"kind": "sip_inbound"}},
                "livekit_runtime": {"room_name": "hosted-{test_case_id}"},
                "params": {},
                "scenario": {
                    "dataset": [
                        {"persona": {"name": "A"}},
                        {"persona": {"name": "B"}},
                        {"persona": {"name": "C"}},
                    ]
                },
            },
            "metadata": {},
        }
        _inject_did_slot(job, slot)
        assert job["voice"]["livekit_runtime"] == {"room_name": "hosted-{test_case_id}"}

    def test_inject_did_slot_pins_single_row_no_originator_job(self):
        # Today's behaviour: a single-row job is pinned even without an
        # originator.
        from simulate.temporal.activities.hosted_runner import _inject_did_slot

        slot = {
            "did": "+15557654321",
            "dispatch_rule_name": "rule-1",
            "room_name": "sim-slot-01",
            "slot_id": "s1",
        }
        job = {
            "voice": {
                "agent_definition": {"transport": {"kind": "sip_inbound"}},
                "livekit_runtime": {"room_name": "hosted-{test_case_id}"},
                "params": {},
                "scenario": {"dataset": [{"persona": {"name": "A"}}]},
            },
            "metadata": {},
        }
        _inject_did_slot(job, slot)
        assert job["voice"]["livekit_runtime"] == {
            "room_name": "sim-slot-01",
            "room_name_verbatim": True,
        }

    def test_inject_did_slot_treats_whitespace_number_as_absent(self):
        # Pin _inject_did_slot's OWN .strip() independently of the
        # guard's — a whitespace-only did in the leased slot must never reach
        # metadata.leased_did, even though the guard downstream would also
        # strip it if it somehow did.
        from simulate.temporal.activities.hosted_runner import _inject_did_slot

        job = {
            "voice": {
                "agent_definition": {"transport": {"kind": "sip_inbound"}},
                "params": {},
            },
            "metadata": {},
        }
        _inject_did_slot(job, {"slot_id": "s1", "dispatch_rule_name": "r1", "did": " "})

        assert "leased_did" not in job.get("metadata", {})

    def test_inject_did_slot_treats_whitespace_room_name_as_absent(self):
        # A whitespace-only room_name must not be pinned — the templated
        # runtime is left untouched exactly as when room_name is absent.
        from simulate.temporal.activities.hosted_runner import _inject_did_slot

        job = {
            "voice": {
                "agent_definition": {"transport": {"kind": "sip_inbound"}},
                "livekit_runtime": {"room_name": "hosted-{test_case_id}"},
                "params": {},
                "scenario": {"dataset": [{"persona": {"name": "A"}}]},
            },
            "metadata": {},
        }
        _inject_did_slot(
            job,
            {"slot_id": "s1", "dispatch_rule_name": "r1", "room_name": "   "},
        )

        assert job["voice"]["livekit_runtime"] == {"room_name": "hosted-{test_case_id}"}

    def test_inject_did_slot_strips_pinned_room_name(self):
        # The pinned value itself must be stripped, not just checked for
        # blankness — an unstripped pin will not match the pool rule's
        # destination downstream.
        from simulate.temporal.activities.hosted_runner import _inject_did_slot

        job = {
            "voice": {
                "agent_definition": {"transport": {"kind": "sip_inbound"}},
                "livekit_runtime": {"room_name": "hosted-{test_case_id}"},
                "params": {},
                "scenario": {"dataset": [{"persona": {"name": "A"}}]},
            },
            "metadata": {},
        }
        slot = {
            "slot_id": "s1",
            "dispatch_rule_name": "r1",
            "room_name": "  sim-slot-01 ",
        }
        _inject_did_slot(job, slot)

        assert job["voice"]["livekit_runtime"] == {
            "room_name": "sim-slot-01",
            "room_name_verbatim": True,
        }

    def test_inject_did_slot_tolerates_explicit_null_transport(self):
        # An explicit "transport": null must not raise AttributeError — the
        # helper returns without pinning or raising, matching the activity's
        # own "or {}" guard.
        from simulate.temporal.activities.hosted_runner import _inject_did_slot

        job = {
            "voice": {
                "agent_definition": {"transport": None},
                "params": {},
            },
            "metadata": {},
        }
        _inject_did_slot(
            job, {"slot_id": "s1", "dispatch_rule_name": "r1", "did": "+15557654321"}
        )

        assert "leased_did" not in job.get("metadata", {})
        assert "livekit_runtime" not in job["voice"]

    def test_inject_did_slot_tolerates_explicit_null_scenario(self):
        # C5a: an explicit "scenario": null must not raise — the room-name
        # sizing check falls back to an empty dataset instead.
        from simulate.temporal.activities.hosted_runner import _inject_did_slot

        job = {
            "voice": {
                "agent_definition": {"transport": {"kind": "sip_inbound"}},
                "params": {},
                "scenario": None,
            },
            "metadata": {},
        }
        _inject_did_slot(job, {"slot_id": "s1", "room_name": "sim-slot-01"})

        # No dataset to size against, so the single-row room pin never fires.
        assert "livekit_runtime" not in job["voice"]

    def test_inject_did_slot_tolerates_explicit_null_dataset(self):
        # C5a: an explicit "dataset": null (scenario present) must not raise.
        from simulate.temporal.activities.hosted_runner import _inject_did_slot

        job = {
            "voice": {
                "agent_definition": {"transport": {"kind": "sip_inbound"}},
                "params": {},
                "scenario": {"dataset": None},
            },
            "metadata": {},
        }
        _inject_did_slot(job, {"slot_id": "s1", "room_name": "sim-slot-01"})

        assert "livekit_runtime" not in job["voice"]

    def test_inject_did_slot_tolerates_explicit_null_metadata(self):
        # C5a: an explicit "metadata": null must not raise — setdefault only
        # fires when the key is absent, not when it is present but None.
        from simulate.temporal.activities.hosted_runner import _inject_did_slot

        job = {
            "voice": {
                "agent_definition": {"transport": {"kind": "sip_inbound"}},
                "params": {},
            },
            "metadata": None,
        }
        _inject_did_slot(job, {"slot_id": "s1", "did": "+15557654321"})

        assert job["metadata"]["leased_did"] == "+15557654321"

    def test_inject_did_slot_strips_pinned_did(self):
        # The stored DID must be the stripped value, not just checked for
        # blankness — the same fix already applied to room_name — or a
        # padded number reaches LIVEKIT_INBOUND_DID and metadata.leased_did
        # verbatim.
        from simulate.temporal.activities.hosted_runner import _inject_did_slot

        job = {
            "voice": {
                "agent_definition": {"transport": {"kind": "sip_inbound"}},
                "params": {},
            },
            "metadata": {},
        }
        _inject_did_slot(
            job,
            {"slot_id": "s1", "dispatch_rule_name": "r1", "did": " +15557654321 "},
        )

        assert job["metadata"]["leased_did"] == "+15557654321"

    def test_acquire_did_slot_none_without_script(self, monkeypatch):
        import asyncio

        from simulate.temporal.activities.hosted_runner import _acquire_did_slot

        monkeypatch.delenv("ALK_SIM_SLOT_LEASE_SCRIPT", raising=False)
        assert asyncio.run(_acquire_did_slot("job-1", 900)) is None

    def test_build_runner_job_fills_run_seconds_for_voice(self, monkeypatch):
        # D15: BuildRunnerJobOutput.run_seconds comes from the job's own
        # voice.params via child_run_seconds, not a shared parent cap.
        # No DB touch: build_start_runner_job and close_old_connections are
        # both stubbed, so _run_db's executor thread issues no query.
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import BuildRunnerJobInput

        fake_job = {
            "job_id": "job-1",
            "mode": "voice_webrtc",
            "metadata": {"run_id": "run-1"},
            "voice": {
                "params": {
                    "max_seconds": 1800.0,
                    "connect_timeout": 60.0,
                    "readiness_timeout": 120.0,
                    "cleanup_timeout": 90.0,
                }
            },
        }
        monkeypatch.setattr(hr, "close_old_connections", lambda: None)
        monkeypatch.setattr(
            "simulate.services.hosted_runner.build_start_runner_job",
            lambda **kwargs: fake_job,
        )

        inp = BuildRunnerJobInput(
            test_execution_id="te-1",
            run_test_id="rt-1",
            scenario_ids=["s-1"],
            mode="voice_webrtc",
        )
        out = asyncio.run(hr.build_runner_job(inp))

        assert out.run_seconds == 2130  # 1800 + 60 + 120 + 90 + 60

    def test_build_runner_job_run_seconds_for_chat_uses_its_own_constant(
        self, monkeypatch
    ):
        # Chat carries no voice params, so it can't derive a child deadline
        # (D15 rule 7) — it falls back to the chat runner's own fixed budget.
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.constants import HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS
        from simulate.temporal.types.hosted_runner import BuildRunnerJobInput

        fake_job = {
            "job_id": "job-2",
            "mode": "chat",
            "metadata": {"run_id": "run-2"},
            "spec": {},
        }
        monkeypatch.setattr(hr, "close_old_connections", lambda: None)
        monkeypatch.setattr(
            "simulate.services.hosted_runner.build_start_runner_job",
            lambda **kwargs: fake_job,
        )

        inp = BuildRunnerJobInput(
            test_execution_id="te-2",
            run_test_id="rt-2",
            scenario_ids=["s-2"],
            mode="chat",
        )
        out = asyncio.run(hr.build_runner_job(inp))

        assert out.run_seconds == HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS

    def test_chat_mode_constant_matches_the_service_module_literal(self):
        # The workflow sandbox can't import the Django-backed services
        # module, so the "chat" literal is duplicated there on purpose
        # (constants.py:81-83) — pin the two copies together so they can't
        # drift apart silently.
        from simulate.services.hosted_runner import _CHAT_MODE
        from simulate.temporal.constants import HOSTED_RUNNER_CHAT_MODE

        assert HOSTED_RUNNER_CHAT_MODE == _CHAT_MODE

    def test_build_runner_job_voice_params_none_does_not_crash(self, monkeypatch):
        # child_run_seconds indexes into params via .get(); an explicit
        # "params": null on a voice job must fall back to {} (the kit's own
        # floor) instead of raising AttributeError/TypeError.
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import BuildRunnerJobInput

        fake_job = {
            "job_id": "job-3",
            "mode": "voice_webrtc",
            "metadata": {"run_id": "run-3"},
            "voice": {"params": None},
        }
        monkeypatch.setattr(hr, "close_old_connections", lambda: None)
        monkeypatch.setattr(
            "simulate.services.hosted_runner.build_start_runner_job",
            lambda **kwargs: fake_job,
        )

        inp = BuildRunnerJobInput(
            test_execution_id="te-3",
            run_test_id="rt-3",
            scenario_ids=["s-3"],
            mode="voice_webrtc",
        )
        out = asyncio.run(hr.build_runner_job(inp))

        # 300 is child_run_seconds' own floor for an empty params dict.
        assert out.run_seconds == 300

    def test_run_seconds_decodes_to_none_without_the_field(self):
        # Pins the absent default: a payload recorded before this field
        # existed must still decode, yielding None rather than raising
        # TypeError — the loud-failure guard lives at the workflow/activity
        # call sites, not in the dataclass shape.
        from simulate.temporal.types.hosted_runner import (
            BuildRunnerJobOutput,
            RunHostedJobInput,
        )

        build_out = BuildRunnerJobOutput(
            job_id="j1", run_id="r1", mode="voice_sip", job_json="{}"
        )
        run_in = RunHostedJobInput(
            job_id="j1", run_id="r1", mode="voice_sip", job_json="{}"
        )
        assert build_out.run_seconds is None
        assert run_in.run_seconds is None

    def test_workflow_command_sequence_is_independent_of_run_seconds(self):
        # C9/D15: an older worker's replayed history already has
        # run_hosted_sdk_job scheduled next, so nothing between the build
        # and run activity calls may raise or branch which command gets
        # emitted on run_seconds — only the timeout value may vary.
        import ast
        import pathlib

        import simulate.temporal.workflows.simulation_runner_workflow as wf

        wf_path = pathlib.Path(wf.__file__)
        tree = ast.parse(wf_path.read_text(), filename=str(wf_path))

        def activity_name(node):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute_activity"
                and node.args
                and isinstance(node.args[0], ast.Constant)
            ):
                return node.args[0].value
            return None

        run_method = next(
            (
                n
                for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "run"
            ),
            None,
        )
        assert run_method is not None, "SimulationRunnerWorkflow.run not found"

        try_node = next(n for n in ast.walk(run_method) if isinstance(n, ast.Try))
        body = try_node.body

        def index_containing(name):
            for i, stmt in enumerate(body):
                if any(activity_name(n) == name for n in ast.walk(stmt)):
                    return i
            return None

        build_idx = index_containing("build_runner_job")
        run_idx = index_containing("run_hosted_sdk_job")
        finalize_idx = index_containing("finalize_hosted_execution")
        assert build_idx is not None, "build_runner_job call not found"
        assert run_idx is not None, "run_hosted_sdk_job call not found"
        assert finalize_idx is not None, "finalize_hosted_execution call not found"
        assert build_idx < run_idx < finalize_idx, (
            "run() must call build, then run, then finalize in that order"
        )

        calls_before_finalize = [
            name
            for i, stmt in enumerate(body)
            if i < finalize_idx
            for name in (activity_name(n) for n in ast.walk(stmt))
            if name is not None
        ]
        assert calls_before_finalize[0] == "build_runner_job", (
            "build_runner_job must run first"
        )
        assert "run_hosted_sdk_job" in calls_before_finalize, (
            "run_hosted_sdk_job must execute before finalize"
        )
        assert set(calls_before_finalize) <= {
            "build_runner_job",
            "acquire_hosted_runner_slot",
            "run_hosted_sdk_job",
        }, f"unexpected activity before finalize: {calls_before_finalize}"

        def references_run_seconds(test):
            return any(
                (isinstance(n, ast.Attribute) and n.attr == "run_seconds")
                or (isinstance(n, ast.Name) and n.id == "run_seconds")
                for n in ast.walk(test)
            )

        between = body[build_idx + 1 : run_idx]

        raises = [
            n for stmt in between for n in ast.walk(stmt) if isinstance(n, ast.Raise)
        ]
        assert raises == [], (
            "no Raise may sit between build_runner_job and run_hosted_sdk_job"
        )

        run_seconds_ifs = [
            n
            for stmt in between
            for n in ast.walk(stmt)
            if isinstance(n, ast.If) and references_run_seconds(n.test)
        ]
        assert len(run_seconds_ifs) == 1, (
            "the only If testing run_seconds between build and run must be "
            "the timeout assignment's own branch"
        )

    def test_workflow_timeout_derives_from_run_seconds_not_a_shared_cap(self):
        # AST check (C9/D15): this is the ONLY guard on the rule, so it must
        # pin the expression actually feeding run_hosted_sdk_job's own
        # timeout keyword byte-for-byte — an expression that merely
        # *contains* the derivation lets a literal cap or a unit swap slip
        # through with the suite green.
        import ast
        import pathlib

        import simulate
        import simulate.temporal.workflows.simulation_runner_workflow as wf

        wf_path = pathlib.Path(wf.__file__)
        tree = ast.parse(wf_path.read_text(), filename=str(wf_path))

        def is_target_call(node):
            return (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute_activity"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "run_hosted_sdk_job"
            )

        call = owner = None
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(func):
                if is_target_call(node):
                    call, owner = node, func
                    break
            if call is not None:
                break
        assert call is not None, "run_hosted_sdk_job execute_activity call not found"

        timeout_kw = next(
            kw for kw in call.keywords if kw.arg == "start_to_close_timeout"
        )
        expr = timeout_kw.value
        assert isinstance(expr, ast.Name), (
            "start_to_close_timeout must be fed by a local, not inlined"
        )
        timeout_name = expr.id

        def is_build_call(node):
            return (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute_activity"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "build_runner_job"
            )

        # Bind the build result's own local name rather than hardcoding
        # "job", so a rename can't silently blind the checks below.
        build_assign = next(
            n
            for n in ast.walk(owner)
            if isinstance(n, ast.Assign)
            and any(is_build_call(x) for x in ast.walk(n.value))
        )
        assert len(build_assign.targets) == 1 and isinstance(
            build_assign.targets[0], ast.Name
        ), "build_runner_job result must be assigned to a single local"
        job_name = build_assign.targets[0].id

        # Locate the specific `if job.mode == HOSTED_RUNNER_CHAT_MODE` (or
        # `!=`) node, rather than trusting which physical branch reads
        # "if" vs "else" — the comparison operator says which arm is chat.
        def is_chat_mode_test(test):
            return (
                isinstance(test, ast.Compare)
                and isinstance(test.left, ast.Attribute)
                and test.left.attr == "mode"
                and isinstance(test.left.value, ast.Name)
                and test.left.value.id == job_name
                and len(test.ops) == 1
                and isinstance(test.ops[0], (ast.Eq, ast.NotEq))
                and len(test.comparators) == 1
                and isinstance(test.comparators[0], ast.Name)
                and test.comparators[0].id == "HOSTED_RUNNER_CHAT_MODE"
            )

        if_node = next(
            (
                n
                for n in ast.walk(owner)
                if isinstance(n, ast.If) and is_chat_mode_test(n.test)
            ),
            None,
        )
        assert if_node is not None, "no job.mode/HOSTED_RUNNER_CHAT_MODE if"

        is_eq = isinstance(if_node.test.ops[0], ast.Eq)
        chat_arm = if_node.body if is_eq else if_node.orelse
        other_top = if_node.orelse if is_eq else if_node.body
        assert chat_arm and other_top, "both if/else arms must be present"

        # The non-chat arm is a single nested If (an elif in source form):
        # a positive-budget branch and a placeholder branch, never a flat
        # unconditional assignment.
        assert len(other_top) == 1 and isinstance(other_top[0], ast.If), (
            "the non-chat arm must be a single nested If on run_seconds"
        )
        inner_if = other_top[0]

        def assigns_to(stmts, name):
            return [
                stmt.value
                for stmt in stmts
                if isinstance(stmt, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == name for t in stmt.targets)
            ]

        chat_assigns = assigns_to(chat_arm, timeout_name)
        positive_assigns = assigns_to(inner_if.body, timeout_name)
        placeholder_assigns = assigns_to(inner_if.orelse, timeout_name)
        assert len(chat_assigns) == 1, (
            f"chat arm must assign {timeout_name} exactly once"
        )
        assert len(positive_assigns) == 1, (
            f"the positive-budget branch must assign {timeout_name} once"
        )
        assert len(placeholder_assigns) == 1, (
            f"the placeholder branch must assign {timeout_name} exactly once"
        )

        def normalized_dump(node):
            # ast.dump ignores position info by default; re-parsing an
            # unparse of `node` gives a detached copy so renaming the job
            # local for comparison can't mutate the tree under test.
            copy = ast.parse(ast.unparse(node), mode="eval").body
            for n in ast.walk(copy):
                if isinstance(n, ast.Name) and n.id == job_name:
                    n.id = "job"
            return ast.dump(copy)

        def expr_dump(src):
            return ast.dump(ast.parse(src, mode="eval").body)

        expected_chat = expr_dump(
            "timedelta(seconds=HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS)"
        )
        expected_voice = expr_dump(
            "timedelta(seconds=job.run_seconds + HOSTED_RUNNER_PARENT_SLACK_SECONDS)"
        )

        # Pins which arm runs, not just what each arm computes: the two
        # assertions above alone let a flipped comparison operator (or `<`
        # for `>`) send every voice run down the placeholder branch while
        # leaving both arm expressions untouched and the suite green.
        expected_predicate = expr_dump(
            "isinstance(job.run_seconds, (int, float)) and job.run_seconds > 0"
        )
        assert normalized_dump(inner_if.test) == expected_predicate, (
            "the elif predicate must be exactly isinstance(run_seconds, "
            "(int, float)) and run_seconds > 0"
        )

        assert normalized_dump(chat_assigns[0]) == expected_chat, (
            "chat arm must be exactly timedelta(seconds="
            "HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS)"
        )
        assert normalized_dump(positive_assigns[0]) == expected_voice, (
            "positive-budget branch must be exactly timedelta(seconds="
            "run_seconds + HOSTED_RUNNER_PARENT_SLACK_SECONDS), not merely "
            "contain that sum"
        )
        assert normalized_dump(placeholder_assigns[0]) == expected_chat, (
            "placeholder branch must reuse the chat expression exactly, "
            "not a different constant"
        )

        # Exactly these three assignments to the name exist anywhere in the
        # function — catches a correct set of branches silently overwritten
        # by a later, unconditional reassignment of the same local.
        all_assigns = [
            stmt
            for stmt in ast.walk(owner)
            if isinstance(stmt, ast.Assign)
            and any(
                isinstance(t, ast.Name) and t.id == timeout_name for t in stmt.targets
            )
        ]
        assert len(all_assigns) == 3, (
            f"{timeout_name} must be assigned exactly once per branch and nowhere else"
        )

        def names_and_attrs(t):
            names = {n.id for n in ast.walk(t) if isinstance(n, ast.Name)}
            attrs = {n.attr for n in ast.walk(t) if isinstance(n, ast.Attribute)}
            return names | attrs

        simulate_root = pathlib.Path(simulate.__file__).parent
        offenders = [
            str(path)
            for path in simulate_root.rglob("*.py")
            if "HOSTED_RUNNER_MAX_DURATION_SECONDS"
            in names_and_attrs(ast.parse(path.read_text(), filename=str(path)))
        ]
        assert offenders == []

        # Two more keywords a mutant could drop silently: no run_seconds
        # means the activity always refuses a voice run; no heartbeat_timeout
        # means Temporal loses its only liveness signal on the long-lived
        # child. Neither is touched by the checks above.
        input_call = call.args[1]
        assert (
            isinstance(input_call, ast.Call)
            and isinstance(input_call.func, ast.Name)
            and input_call.func.id == "RunHostedJobInput"
        ), "run_hosted_sdk_job's 2nd arg must build RunHostedJobInput"

        run_seconds_kw = next(
            kw for kw in input_call.keywords if kw.arg == "run_seconds"
        )
        expected_run_seconds = expr_dump("job.run_seconds")
        assert normalized_dump(run_seconds_kw.value) == expected_run_seconds, (
            "run_seconds must be job.run_seconds verbatim"
        )

        heartbeat_kw = next(kw for kw in call.keywords if kw.arg == "heartbeat_timeout")
        expected_heartbeat = expr_dump("timedelta(seconds=60)")
        assert normalized_dump(heartbeat_kw.value) == expected_heartbeat, (
            "heartbeat_timeout must be exactly timedelta(seconds=60)"
        )

    def test_child_environment_maps_internal_sink_secret(self, monkeypatch):
        from simulate.authentication import (
            EXECUTION_SUBMIT_TOKEN_PREFIX,
            verify_execution_submit_token,
        )
        from simulate.temporal.activities.hosted_runner import _child_environment

        exec_id = uuid.uuid4()
        org_id = uuid.uuid4()
        monkeypatch.setenv("INTERNAL_API_SECRET", "shared-service-secret")
        job = {
            "organization_id": str(org_id),
            "sink": {
                "test_execution_id": str(exec_id),
                "secret_refs": {
                    "internal_api_secret": {
                        "manager": "env",
                        "key": "INTERNAL_API_SECRET",
                        "purpose": "internal_api_secret",
                    }
                },
            },
        }

        child_env = _child_environment(job)

        submit_token = child_env["FI_INTERNAL_SUBMIT_SECRET"]
        assert submit_token.startswith(EXECUTION_SUBMIT_TOKEN_PREFIX)
        assert submit_token != "shared-service-secret"
        verified = verify_execution_submit_token(
            submit_token, secret="shared-service-secret"
        )
        assert verified == (exec_id, org_id)

    def test_child_environment_denies_customer_provider_api_keys(self, monkeypatch):
        # A chat job declares no secret_env ref at all, so the ref-scoped
        # scrub never touches RETELL_API_KEY/VAPI_API_KEY. Neither name is on
        # the child env allowlist, and the exact-key pop in
        # _child_environment is a second guard, so a job shape that has no
        # business seeing either provider's key never gets it.
        from simulate.temporal.activities.hosted_runner import _child_environment

        monkeypatch.setenv("RETELL_API_KEY", "platform-retell")
        monkeypatch.setenv("VAPI_API_KEY", "platform-vapi")

        job = {
            "spec": {"target": {"secret_refs": {}}},
            "sink": {"api_url": "http://localhost:8000"},
        }
        child_env = _child_environment(job)

        assert "RETELL_API_KEY" not in child_env
        assert "VAPI_API_KEY" not in child_env

    def test_child_environment_keeps_non_secret_provider_config(self, monkeypatch):
        # Non-secret provider config the SDK child reads straight from env —
        # base URLs, phone number ids, assistant ids — is on the child env
        # allowlist by exact name, so it must still reach the child while the
        # provider API keys do not.
        from simulate.temporal.activities.hosted_runner import _child_environment

        monkeypatch.setenv("VAPI_PHONE_NUMBER_ID", "+15551234567")
        monkeypatch.setenv("RETELL_API_BASE_URL", "https://api.retellai.com")

        job = {
            "spec": {"target": {"secret_refs": {}}},
            "sink": {"api_url": "http://localhost:8000"},
        }
        child_env = _child_environment(job)

        assert child_env["VAPI_PHONE_NUMBER_ID"] == "+15551234567"
        assert child_env["RETELL_API_BASE_URL"] == "https://api.retellai.com"

    def test_child_environment_does_not_inherit_livekit_system_key(self, monkeypatch):
        # LIVEKIT_API_KEY is a runner-set name: it is not on the child env
        # allowlist, so _child_environment never copies the worker's value.
        # The platform's LiveKit runtime key (C5) reaches a voice child only
        # through the job's secret_env env-passthrough ref, overlaid in
        # run_hosted_sdk_job (see
        # test_env_passthrough_system_livekit_key_still_reaches_child).
        from simulate.temporal.activities.hosted_runner import _child_environment

        monkeypatch.setenv("LIVEKIT_API_KEY", "system-lk-key")

        job = {
            "spec": {"target": {"secret_refs": {}}},
            "sink": {"api_url": "http://localhost:8000"},
        }
        child_env = _child_environment(job)

        assert "LIVEKIT_API_KEY" not in child_env

    def test_child_environment_pops_stale_inbound_did_without_lease(self, monkeypatch):
        # _child_environment only ever SETS LIVEKIT_INBOUND_DID when a DID
        # was leased; an inherited value from the worker process must not
        # leak into a job with no lease (defense-in-depth: the C5 guard
        # blocks every originator job without an injected DID before spawn,
        # but a non-originator sip_inbound job reaches the child regardless).
        from simulate.temporal.activities.hosted_runner import _child_environment

        monkeypatch.setenv("LIVEKIT_INBOUND_DID", "STALE")

        job_without_lease = {
            "spec": {"target": {"secret_refs": {}}},
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {},
        }
        assert "LIVEKIT_INBOUND_DID" not in _child_environment(job_without_lease)

        job_with_lease = {
            "spec": {"target": {"secret_refs": {}}},
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {"leased_did": "+15557654321"},
        }
        child_env = _child_environment(job_with_lease)
        assert child_env["LIVEKIT_INBOUND_DID"] == "+15557654321"

    def test_child_environment_denies_new_provider_key_via_profile_table(
        self, monkeypatch
    ):
        # Pin: a new provider profile with an api_key_env must join
        # the inheritance deny automatically, with no hand-maintained edit to
        # this module — the same guarantee _customer_provider_env_keys()
        # already gives the hoisted raise in _resolve_voice_secret_env.
        from simulate.services.hosted_runner import _PROVIDER_PROFILES
        from simulate.temporal.activities.hosted_runner import (
            _child_environment,
            _customer_provider_env_keys,
        )

        monkeypatch.setenv("ZZZ_API_KEY", "platform-zzz")
        _PROVIDER_PROFILES["zzz_synthetic"] = {
            "web_transport_kind": "zzz_websocket",
            "target_id_field": "assistant_id",
            "api_key_env": "ZZZ_API_KEY",
            "emits_web_evidence": True,
            "sip_inbound_originator": None,
            "sip_inbound_originator_fields": (),
        }
        _customer_provider_env_keys.cache_clear()
        try:
            job = {
                "spec": {"target": {"secret_refs": {}}},
                "sink": {"api_url": "http://localhost:8000"},
            }
            child_env = _child_environment(job)

            assert "ZZZ_API_KEY" not in child_env
        finally:
            del _PROVIDER_PROFILES["zzz_synthetic"]
            _customer_provider_env_keys.cache_clear()

    def test_waiting_for_child_slot_heartbeats(self, monkeypatch):
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr

        semaphore = asyncio.Semaphore(0)
        heartbeats = []
        monkeypatch.setattr(hr, "_child_semaphore", semaphore)
        monkeypatch.setattr(hr, "_CHILD_SLOT_HEARTBEAT_SECONDS", 0.001)
        monkeypatch.setattr(hr.activity, "heartbeat", heartbeats.append)

        async def exercise():
            acquire = asyncio.create_task(hr._acquire_child_slot())
            await asyncio.sleep(0.01)
            semaphore.release()
            await acquire

        asyncio.run(exercise())

        assert "waiting_for_child_slot" in heartbeats

    @pytest.mark.parametrize("waiter_name", ["try_acquire", "acquire"])
    def test_child_slot_wait_propagates_same_tick_cancel_without_leaking_permit(
        self,
        monkeypatch,
        waiter_name,
    ):
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr

        semaphore = asyncio.Semaphore(0)
        monkeypatch.setattr(hr, "_child_semaphore", semaphore)
        monkeypatch.setattr(hr, "_CHILD_SLOT_HEARTBEAT_SECONDS", 5.0)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *_args, **_kwargs: None)

        def _make_coro():
            if waiter_name == "try_acquire":
                return hr._try_acquire_child_slot(timeout=5.0)
            return hr._acquire_child_slot()

        async def exercise():
            task = asyncio.create_task(_make_coro())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            semaphore.release()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            async with asyncio.timeout(0.05):
                await semaphore.acquire()

        asyncio.run(exercise())

    @pytest.mark.parametrize("waiter_name", ["try_acquire", "acquire"])
    def test_child_slot_wait_does_not_rely_on_py311_cancel_swallowing_wait_for(
        self,
        monkeypatch,
        waiter_name,
    ):
        import asyncio
        import contextlib

        from simulate.temporal.activities import hosted_runner as hr

        class _Py311WaitForAsyncioProxy:
            def __init__(self) -> None:
                self.wait_for_calls = 0

            def __getattr__(self, name: str):
                return getattr(asyncio, name)

            async def wait_for(self, fut, timeout):
                self.wait_for_calls += 1
                loop = asyncio.get_running_loop()
                if timeout is None:
                    return await fut
                if timeout <= 0:
                    task = asyncio.ensure_future(fut)
                    if task.done():
                        return task.result()
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    try:
                        return task.result()
                    except asyncio.CancelledError as exc:
                        raise TimeoutError from exc

                waiter = loop.create_future()

                def _release_waiter(*_args) -> None:
                    if not waiter.done():
                        waiter.set_result(None)

                timeout_handle = loop.call_later(timeout, _release_waiter)
                task = asyncio.ensure_future(fut)
                task.add_done_callback(_release_waiter)
                try:
                    try:
                        await waiter
                    except asyncio.CancelledError:
                        if task.done():
                            return task.result()
                        task.remove_done_callback(_release_waiter)
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task
                        raise
                    if task.done():
                        return task.result()
                    task.remove_done_callback(_release_waiter)
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    try:
                        return task.result()
                    except asyncio.CancelledError as exc:
                        raise TimeoutError from exc
                finally:
                    timeout_handle.cancel()

        proxy = _Py311WaitForAsyncioProxy()
        semaphore = asyncio.Semaphore(0)
        monkeypatch.setattr(hr, "_child_semaphore", semaphore)
        monkeypatch.setattr(hr, "_CHILD_SLOT_HEARTBEAT_SECONDS", 5.0)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(hr, "asyncio", proxy)

        def _make_coro():
            if waiter_name == "try_acquire":
                return hr._try_acquire_child_slot(timeout=5.0)
            return hr._acquire_child_slot()

        async def exercise():
            task = asyncio.create_task(_make_coro())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            semaphore.release()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            async with asyncio.timeout(0.05):
                await semaphore.acquire()

        asyncio.run(exercise())
        assert proxy.wait_for_calls == 0

    def test_acquire_did_slot_uses_livekit_infra_contract(self, monkeypatch):
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.constants import HOSTED_RUNNER_PARENT_SLACK_SECONDS

        calls = []

        class LeaseProc:
            returncode = 0

            async def communicate(self):
                return (
                    b'{\n  "slot": "07",\n'
                    b'  "phone_number": "+15557654321",\n'
                    b'  "dispatch_rule_name": "sim-slot-07"\n}\n',
                    b"",
                )

        async def fake_exec(*args, **kwargs):
            calls.append(args)
            return LeaseProc()

        monkeypatch.setenv("ALK_SIM_SLOT_LEASE_SCRIPT", "/infra/lease_sim_slot.py")
        monkeypatch.setenv("ALK_RUNNER_PYTHON", "/venv/bin/python")
        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", fake_exec)

        slot = asyncio.run(hr._acquire_did_slot("job-123", 1200))

        assert calls == [
            (
                "/venv/bin/python",
                "/infra/lease_sim_slot.py",
                "acquire",
                "--run-id",
                "job-123",
                "--ttl",
                str(1200 + HOSTED_RUNNER_PARENT_SLACK_SECONDS),
            )
        ]
        assert slot["slot_id"] == "07"
        assert slot["did"] == "+15557654321"
        assert slot["run_id"] == "job-123"

    def test_acquire_did_slot_ttl_tracks_run_seconds(self, monkeypatch):
        # D15: the lease TTL follows the job's own run_seconds, not a shared
        # parent cap — check a second value past the one above.
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.constants import HOSTED_RUNNER_PARENT_SLACK_SECONDS

        calls = []

        class LeaseProc:
            returncode = 0

            async def communicate(self):
                return b'{\n  "slot": "01"\n}\n', b""

        async def fake_exec(*args, **kwargs):
            calls.append(args)
            return LeaseProc()

        monkeypatch.setenv("ALK_SIM_SLOT_LEASE_SCRIPT", "/infra/lease_sim_slot.py")
        monkeypatch.setenv("ALK_RUNNER_PYTHON", "/venv/bin/python")
        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", fake_exec)

        asyncio.run(hr._acquire_did_slot("job-456", 42030))

        assert calls[0][-1] == str(42030 + HOSTED_RUNNER_PARENT_SLACK_SECONDS)

    def test_lease_helper_environment_is_allow_listed(self, monkeypatch):
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr

        envs = []

        class LeaseProc:
            returncode = 0

            async def communicate(self):
                return b'{\n  "slot": "01"\n}\n', b""

        async def fake_exec(*args, **kwargs):
            envs.append(kwargs.get("env"))
            return LeaseProc()

        monkeypatch.setenv("ALK_SIM_SLOT_LEASE_SCRIPT", "/infra/lease_sim_slot.py")
        monkeypatch.setenv("ALK_RUNNER_PYTHON", "/venv/bin/python")
        monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-current")
        monkeypatch.setenv("AGENTCC_ADMIN_TOKEN_PREVIOUS", "admin-previous")
        monkeypatch.setenv("LIVEKIT_URL", "wss://livekit.example")
        monkeypatch.setenv("LIVEKIT_API_KEY", "lk-key")
        monkeypatch.setenv("LIVEKIT_API_SECRET", "lk-secret")
        monkeypatch.setenv("SIM_SLOT_LEASE_STORE", "/infra/leases")
        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", fake_exec)

        asyncio.run(hr._acquire_did_slot("job-123", 1200))
        asyncio.run(hr._release_did_slot({"slot_id": "07", "run_id": "job-123"}))

        assert len(envs) == 2
        for env in envs:
            assert isinstance(env, dict)
            assert "AGENTCC_ADMIN_TOKEN" not in env
            assert "AGENTCC_ADMIN_TOKEN_PREVIOUS" not in env
            assert "ALK_SIM_SLOT_LEASE_SCRIPT" not in env
            assert "LIVEKIT_URL" not in env
            assert "LIVEKIT_API_KEY" not in env
            assert "LIVEKIT_API_SECRET" not in env
            assert env["SIM_SLOT_LEASE_STORE"] == "/infra/leases"

    def test_lease_helper_allowlist_pins_the_helper_specific_names(self):
        from simulate.temporal.activities import hosted_runner as hr

        # The names beyond interpreter and runtime basics are the ones the
        # lease helper (lease_sim_slot.py, in the livekit-infra repo, run via
        # ALK_SIM_SLOT_LEASE_SCRIPT) actually reads from its environment. That
        # repo is not in this tree, so the list is pinned here: a new read in
        # the helper needs an entry in both places, and this assert fails until
        # the two agree.
        helper_names = {
            "SIM_SLOT_LEASE_STORE",
            "SIM_SLOT_LEASE_STORE_TELNYX",
        }
        extra = {
            name
            for name in hr._DID_LEASE_ENV_ALLOW_EXACT
            if name not in hr._CHILD_ENV_ALLOW_EXACT
        }
        assert extra == helper_names

    def test_release_did_slot_argv_carries_run_id_when_present(self, monkeypatch):
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr

        calls = []

        class ReleaseProc:
            returncode = 0

            async def communicate(self):
                return (b'{"status": "ok"}', b"")

        async def fake_exec(*args, **kwargs):
            calls.append(args)
            return ReleaseProc()

        monkeypatch.setenv("ALK_SIM_SLOT_LEASE_SCRIPT", "/infra/lease_sim_slot.py")
        monkeypatch.setenv("ALK_RUNNER_PYTHON", "/venv/bin/python")
        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", fake_exec)

        asyncio.run(hr._release_did_slot({"slot_id": "07", "run_id": "job-123"}))
        assert calls == [
            (
                "/venv/bin/python",
                "/infra/lease_sim_slot.py",
                "release",
                "--slot",
                "07",
                "--run-id",
                "job-123",
            )
        ]

        calls.clear()
        asyncio.run(hr._release_did_slot({"slot_id": "07"}))
        assert calls == [
            (
                "/venv/bin/python",
                "/infra/lease_sim_slot.py",
                "release",
                "--slot",
                "07",
            )
        ]

    def test_lease_argv_adds_carrier_only_for_non_default_provider(self, monkeypatch):
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.constants import HOSTED_RUNNER_PARENT_SLACK_SECONDS

        calls = []

        class LeaseProc:
            returncode = 0

            async def communicate(self):
                return b'{\n  "slot": "01",\n  "phone_number": "+15550001111"\n}\n', b""

        async def fake_exec(*args, **kwargs):
            calls.append(args)
            return LeaseProc()

        monkeypatch.setenv("ALK_SIM_SLOT_LEASE_SCRIPT", "/infra/lease_sim_slot.py")
        monkeypatch.setenv("ALK_RUNNER_PYTHON", "/venv/bin/python")
        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", fake_exec)
        ttl = str(60 + HOSTED_RUNNER_PARENT_SLACK_SECONDS)

        default_slot = asyncio.run(hr._acquire_did_slot("job-1", 60))
        telnyx_slot = asyncio.run(hr._acquire_did_slot("job-2", 60, provider="telnyx"))

        # Default carrier: the same argv as before carriers existed.
        assert calls[0] == (
            "/venv/bin/python",
            "/infra/lease_sim_slot.py",
            "acquire",
            "--run-id",
            "job-1",
            "--ttl",
            ttl,
        )
        assert "provider" not in default_slot
        # Telnyx: --provider goes before the subcommand.
        assert calls[1] == (
            "/venv/bin/python",
            "/infra/lease_sim_slot.py",
            "--provider",
            "telnyx",
            "acquire",
            "--run-id",
            "job-2",
            "--ttl",
            ttl,
        )
        assert telnyx_slot["provider"] == "telnyx"

        calls.clear()
        asyncio.run(hr._release_did_slot(telnyx_slot))
        asyncio.run(hr._release_did_slot(default_slot))
        assert calls == [
            (
                "/venv/bin/python",
                "/infra/lease_sim_slot.py",
                "--provider",
                "telnyx",
                "release",
                "--slot",
                "01",
                "--run-id",
                "job-2",
            ),
            (
                "/venv/bin/python",
                "/infra/lease_sim_slot.py",
                "release",
                "--slot",
                "01",
                "--run-id",
                "job-1",
            ),
        ]

    def test_lease_helper_gets_telnyx_store_but_no_carrier_keys(self, monkeypatch):
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr

        envs = []

        class LeaseProc:
            returncode = 0

            async def communicate(self):
                return b'{\n  "slot": "01"\n}\n', b""

        async def fake_exec(*args, **kwargs):
            envs.append(kwargs.get("env"))
            return LeaseProc()

        monkeypatch.setenv("ALK_SIM_SLOT_LEASE_SCRIPT", "/infra/lease_sim_slot.py")
        monkeypatch.setenv("SIM_SLOT_LEASE_STORE_TELNYX", "/infra/leases-telnyx")
        monkeypatch.setenv("TELNYX_API_KEY", "carrier-key")
        monkeypatch.setenv("TELNYX_SIP_PASSWORD", "carrier-password")
        monkeypatch.setenv("TWILIO_AUTH_TOKEN", "carrier-token")
        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", fake_exec)

        slot = asyncio.run(hr._acquire_did_slot("job-1", 60, provider="telnyx"))
        asyncio.run(hr._release_did_slot(slot))

        assert len(envs) == 2
        for env in envs:
            assert env["SIM_SLOT_LEASE_STORE_TELNYX"] == "/infra/leases-telnyx"
            assert "TELNYX_API_KEY" not in env
            assert "TELNYX_SIP_PASSWORD" not in env
            assert "TWILIO_AUTH_TOKEN" not in env

    def test_release_did_slot_logs_warning_on_non_owner_error(self, monkeypatch):
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr

        warnings = []

        class ReleaseProc:
            returncode = 1

            async def communicate(self):
                return (b'{"status": "error", "code": "not_owner"}', b"")

        async def fake_exec(*args, **kwargs):
            return ReleaseProc()

        monkeypatch.setenv("ALK_SIM_SLOT_LEASE_SCRIPT", "/infra/lease_sim_slot.py")
        monkeypatch.setenv("ALK_RUNNER_PYTHON", "/venv/bin/python")
        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", fake_exec)
        monkeypatch.setattr(hr.activity.logger, "warning", warnings.append)

        asyncio.run(hr._release_did_slot({"slot_id": "07", "run_id": "job-123"}))

        assert any("not_owner" in message for message in warnings)


class TestSimulationRunnerWorkflowReplay:
    # The AST tests above cannot see a command-sequence change reached
    # through indirection (e.g. a raise hoisted into a helper the walk
    # never visits): they read run()'s statement list, not its behavior.
    # A real replay against a recorded history is the only check that
    # would catch a hidden branch or an extra activity call regardless of
    # how it got there, so it is the guard of last resort on this
    # invariant, not a duplicate of the AST tests.

    @staticmethod
    def _payload(obj):
        import base64

        return {
            "metadata": {"encoding": base64.b64encode(b"json/plain").decode()},
            "data": base64.b64encode(json.dumps(obj).encode()).decode(),
        }

    @classmethod
    def _payloads(cls, *objs):
        return {"payloads": [cls._payload(o) for o in objs]}

    @classmethod
    def _build_history(cls, *, include_run_seconds):
        """A hand-built history: build_runner_job completes, then
        run_hosted_sdk_job is already scheduled/started/completed --
        matching what an older worker's history looks like whether or not
        the build result carried a run_seconds field."""
        task_queue = {"name": "simulation_runner", "kind": "TASK_QUEUE_KIND_NORMAL"}
        events = []

        def add(event_type, key, attrs):
            n = len(events) + 1
            events.append(
                {
                    "eventId": str(n),
                    "eventTime": "2026-09-04T00:00:00Z",
                    "eventType": event_type,
                    "taskId": "1",
                    key: attrs,
                }
            )
            return n

        started_input = {
            "test_execution_id": "te-1",
            "run_test_id": "rt-1",
            "org_id": "org-1",
            "scenario_ids": ["s-1"],
            "mode": "voice_sip",
            "simulator_id": None,
            "call_execution_ids": [],
        }
        add(
            "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED",
            "workflowExecutionStartedEventAttributes",
            {
                "workflowType": {"name": "SimulationRunnerWorkflow"},
                "taskQueue": task_queue,
                "input": cls._payloads(started_input),
                "workflowTaskTimeout": "10s",
                "originalExecutionRunId": "run-1",
                "firstExecutionRunId": "run-1",
                "attempt": 1,
            },
        )

        def wft():
            s = add(
                "EVENT_TYPE_WORKFLOW_TASK_SCHEDULED",
                "workflowTaskScheduledEventAttributes",
                {
                    "taskQueue": task_queue,
                    "startToCloseTimeout": "10s",
                    "attempt": 1,
                },
            )
            st = add(
                "EVENT_TYPE_WORKFLOW_TASK_STARTED",
                "workflowTaskStartedEventAttributes",
                {
                    "scheduledEventId": str(s),
                    "identity": "old-worker",
                    "requestId": "r",
                },
            )
            return s, st

        def wft_complete(s, st):
            add(
                "EVENT_TYPE_WORKFLOW_TASK_COMPLETED",
                "workflowTaskCompletedEventAttributes",
                {
                    "scheduledEventId": str(s),
                    "startedEventId": str(st),
                    "identity": "old-worker",
                },
            )

        s, st = wft()
        wft_complete(s, st)

        build_scheduled = add(
            "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED",
            "activityTaskScheduledEventAttributes",
            {
                "activityId": "1",
                "activityType": {"name": "build_runner_job"},
                "taskQueue": task_queue,
                "input": cls._payloads({}),
                "scheduleToCloseTimeout": "0s",
                "scheduleToStartTimeout": "0s",
                "startToCloseTimeout": "120s",
                "heartbeatTimeout": "0s",
                "workflowTaskCompletedEventId": "4",
            },
        )
        build_started = add(
            "EVENT_TYPE_ACTIVITY_TASK_STARTED",
            "activityTaskStartedEventAttributes",
            {
                "scheduledEventId": str(build_scheduled),
                "identity": "old-worker",
                "requestId": "r",
                "attempt": 1,
            },
        )
        # The two histories under test differ only in whether the recorded
        # build payload carries run_seconds.
        build_out = {
            "job_id": "j1",
            "job_json": "{}",
            "mode": "voice_sip",
            "run_id": "r1",
        }
        if include_run_seconds:
            build_out["run_seconds"] = 2130
        add(
            "EVENT_TYPE_ACTIVITY_TASK_COMPLETED",
            "activityTaskCompletedEventAttributes",
            {
                "scheduledEventId": str(build_scheduled),
                "startedEventId": str(build_started),
                "identity": "old-worker",
                "result": cls._payloads(build_out),
            },
        )

        s, st = wft()
        wft_complete(s, st)

        sdk_timeout = "2730s" if include_run_seconds else "3900s"
        sdk_scheduled = add(
            "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED",
            "activityTaskScheduledEventAttributes",
            {
                "activityId": "2",
                "activityType": {"name": "run_hosted_sdk_job"},
                "taskQueue": task_queue,
                "input": cls._payloads({}),
                "scheduleToCloseTimeout": "0s",
                "scheduleToStartTimeout": "0s",
                "startToCloseTimeout": sdk_timeout,
                "heartbeatTimeout": "60s",
                "workflowTaskCompletedEventId": str(st + 1),
            },
        )
        sdk_started = add(
            "EVENT_TYPE_ACTIVITY_TASK_STARTED",
            "activityTaskStartedEventAttributes",
            {
                "scheduledEventId": str(sdk_scheduled),
                "identity": "old-worker",
                "requestId": "r",
                "attempt": 1,
            },
        )
        add(
            "EVENT_TYPE_ACTIVITY_TASK_COMPLETED",
            "activityTaskCompletedEventAttributes",
            {
                "scheduledEventId": str(sdk_scheduled),
                "startedEventId": str(sdk_started),
                "identity": "old-worker",
                "result": cls._payloads(
                    {
                        "phase": "completed",
                        "return_code": 0,
                        "report_hash": "h",
                        "submission_status": "submitted",
                        "detail": None,
                    }
                ),
            },
        )
        wft()
        return {"events": events}

    @classmethod
    def _replay(cls, *, include_run_seconds):
        import asyncio

        from temporalio.client import WorkflowHistory
        from temporalio.worker import Replayer, UnsandboxedWorkflowRunner

        from simulate.temporal.workflows.simulation_runner_workflow import (
            SimulationRunnerWorkflow,
        )

        history = cls._build_history(include_run_seconds=include_run_seconds)
        replayer = Replayer(
            workflows=[SimulationRunnerWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        )

        async def _run():
            return await replayer.replay_workflow(
                WorkflowHistory.from_json("wf-1", json.dumps(history)),
                raise_on_replay_failure=False,
            )

        return asyncio.run(_run())

    def test_replay_pre_run_seconds_history_stays_deterministic(self):
        # A worker running the previous release recorded histories
        # with a four-field BuildRunnerJobOutput (no run_seconds) and
        # run_hosted_sdk_job already scheduled next; today's workflow must
        # still emit that exact same command against such a history.
        result = self._replay(include_run_seconds=False)
        assert result.replay_failure is None, result.replay_failure

    def test_replay_current_history_stays_deterministic(self):
        # Same shape, recorded by the current code: a five-field build
        # result with a positive run_seconds. Confirms the new field
        # itself introduces no divergence from what was already scheduled.
        result = self._replay(include_run_seconds=True)
        assert result.replay_failure is None, result.replay_failure


class _FakeStdout:
    def __init__(self, lines):
        self._lines = list(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._lines:
            raise StopAsyncIteration
        return self._lines.pop(0)


class _FakeProc:
    def __init__(self, lines, return_code=0):
        self.stdout = _FakeStdout(lines)
        self.returncode = return_code
        self._rc = return_code

    async def wait(self):
        self.returncode = self._rc
        return self._rc

    def terminate(self):  # pragma: no cover - cancel path only
        pass


class TestRunHostedSdkJob:
    """Runtime-exercise the restructured run_hosted_sdk_job (try/finally + DID
    lease + secret env), spawning a fake child instead of the real SDK."""

    @pytest.fixture(autouse=True)
    def _skip_db_connection_hygiene(self, monkeypatch):
        """These tests stub the ORM lookups; the resolver's Django
        connection-hygiene call must not open a real DB connection."""
        from simulate.temporal.activities import hosted_runner as hr

        monkeypatch.setattr(hr, "close_old_connections", lambda: None)

    def _run(
        self,
        monkeypatch,
        *,
        mode,
        job,
        status_lines,
        acquire=None,
        released=None,
        run_seconds=900,
    ):
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        async def _fake_exec(*args, **kwargs):
            return _FakeProc([ln.encode() for ln in status_lines])

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        # Bare-calling the activity (no worker) => no Temporal activity context.
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        if acquire is not None:
            monkeypatch.setattr(hr, "_acquire_did_slot", acquire)
        if released is not None:
            monkeypatch.setattr(hr, "_release_did_slot", released)

        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode=mode,
            job_json=json.dumps(job),
            run_seconds=run_seconds,
        )
        return asyncio.run(hr.run_hosted_sdk_job(inp))

    # Both voice modes share the same non-chat guard condition (`mode !=
    # HOSTED_RUNNER_CHAT_MODE`), so the refusal is pinned for each of them
    # rather than only the one mode that happened to be exercised first.
    @pytest.mark.parametrize("mode", ["voice_sip", "voice_webrtc"])
    @pytest.mark.parametrize("run_seconds", [None, 0, -5])
    def test_missing_run_seconds_raises_before_slot_or_lease(
        self, monkeypatch, run_seconds, mode
    ):
        # The workflow no longer guards this — only this activity does,
        # since it never replays. Refuse loudly before the child slot
        # semaphore, any DID lease, or the child is ever touched.
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        slot_calls = []
        exec_calls = []
        lease_calls = []

        async def _acquire_slot():
            slot_calls.append(True)

        async def _fake_exec(*args, **kwargs):
            exec_calls.append(args)
            return _FakeProc([])

        async def _acquire_did(job_id, run_seconds):
            lease_calls.append(job_id)
            return None

        monkeypatch.setattr(hr, "_acquire_child_slot", _acquire_slot)
        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr, "_acquire_did_slot", _acquire_did)

        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode=mode,
            job_json=json.dumps({"mode": mode}),
            run_seconds=run_seconds,
        )

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr.run_hosted_sdk_job(inp))
        assert excinfo.value.type == "hosted_run_budget_missing"
        assert excinfo.value.non_retryable
        assert slot_calls == []
        assert exec_calls == []
        assert lease_calls == []

    def test_chat_job_runs_and_completes(self, monkeypatch):
        job = {
            "mode": "chat",
            "spec": {"run_id": "run-x", "target": {"secret_refs": {}}},
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {"run_id": "run-x"},
        }
        lines = [
            '{"phase": "running", "job_id": "job-x"}',
            '{"phase": "completed", "job_id": "job-x", "report_hash": "h1", '
            '"submission_status": "submitted"}',
        ]
        out = self._run(monkeypatch, mode="chat", job=job, status_lines=lines)
        assert out.phase == "completed"
        assert out.return_code == 0
        assert out.submission_status == "submitted"

    def test_chat_mode_with_run_seconds_none_proceeds_to_spawn(self, monkeypatch):
        # Chat never derives a budget from run_seconds, so a replayed
        # pre-field payload (run_seconds=None) must not be blocked by the
        # voice-only guard above.
        job = {
            "mode": "chat",
            "spec": {"run_id": "run-x", "target": {"secret_refs": {}}},
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {"run_id": "run-x"},
        }
        lines = [
            '{"phase": "completed", "job_id": "job-x", '
            '"submission_status": "submitted"}'
        ]
        out = self._run(
            monkeypatch,
            mode="chat",
            job=job,
            status_lines=lines,
            run_seconds=None,
        )
        assert out.phase == "completed"

    def test_voice_sip_leases_injects_and_releases(self, monkeypatch):
        released_slots = []

        async def _acquire(job_id, run_seconds):
            return {
                "did": "+15557654321",
                "dispatch_rule_name": "rule-9",
                "room_name": "sim-slot-01",
                "slot_id": "s9",
            }

        async def _release(slot):
            released_slots.append(slot["slot_id"])

        job = {
            "mode": "voice_sip",
            "voice": {
                "agent_definition": {"transport": {"kind": "sip_inbound"}},
                "params": {},
            },
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {"run_id": "run-x", "secret_env": []},
        }
        lines = [
            '{"phase": "completed", "job_id": "job-x", "submission_status": "submitted"}'
        ]
        out = self._run(
            monkeypatch,
            mode="voice_sip",
            job=job,
            status_lines=lines,
            acquire=_acquire,
            released=_release,
        )
        assert out.phase == "completed"
        # The leased slot was released in finally.
        assert released_slots == ["s9"]

    @staticmethod
    def _carrier_sip_job(provider, kind="sip_inbound"):
        metadata = {"run_id": "run-x", "secret_env": []}
        if provider is not None:
            metadata["telephony_provider"] = provider
        return {
            "mode": "voice_sip",
            "voice": {
                "agent_definition": {"transport": {"kind": kind}},
                "params": {},
            },
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": metadata,
        }

    def test_voice_sip_threads_carrier_to_lease_and_release(self, monkeypatch):
        leased = []
        released = []

        async def _acquire(job_id, run_seconds, *, provider="twilio"):
            leased.append(provider)
            return {
                "did": "+15557654321",
                "dispatch_rule_name": "rule-9",
                "room_name": "sim-slot-01",
                "slot_id": "s9",
                "pool_trunk_id": "ST_pool",
                "provider": provider,
            }

        async def _release(slot):
            released.append((slot["slot_id"], slot.get("provider")))

        lines = [
            '{"phase": "completed", "job_id": "job-x", "submission_status": "submitted"}'
        ]
        out = self._run(
            monkeypatch,
            mode="voice_sip",
            job=self._carrier_sip_job("telnyx"),
            status_lines=lines,
            acquire=_acquire,
            released=_release,
        )
        assert out.phase == "completed"
        assert leased == ["telnyx"]
        assert released == [("s9", "telnyx")]

    def test_voice_sip_non_default_carrier_fails_closed_without_lease(
        self, monkeypatch
    ):
        from temporalio.exceptions import ApplicationError

        async def _acquire(job_id, run_seconds, *, provider="twilio"):
            return None

        with pytest.raises(ApplicationError) as excinfo:
            self._run(
                monkeypatch,
                mode="voice_sip",
                job=self._carrier_sip_job("telnyx"),
                status_lines=[],
                acquire=_acquire,
            )
        assert excinfo.value.type == "did_lease_required"
        assert excinfo.value.non_retryable is True

    def test_voice_sip_non_default_carrier_outbound_runs_without_lease(
        self, monkeypatch
    ):
        # sip_outbound dials over the carrier's own outbound trunk and never
        # consumes a leased number, so a missing lease is not an error.
        async def _acquire(job_id, run_seconds, *, provider="twilio"):
            return None

        lines = [
            '{"phase": "completed", "job_id": "job-x", "submission_status": "submitted"}'
        ]
        out = self._run(
            monkeypatch,
            mode="voice_sip",
            job=self._carrier_sip_job("telnyx", kind="sip_outbound"),
            status_lines=lines,
            acquire=_acquire,
        )
        assert out.phase == "completed"

    @pytest.mark.parametrize("provider", [None, "twilio"])
    def test_voice_sip_default_carrier_without_lease_still_runs(
        self, monkeypatch, provider
    ):
        calls = []

        async def _acquire(job_id, run_seconds):
            calls.append((job_id, run_seconds))
            return None

        lines = [
            '{"phase": "completed", "job_id": "job-x", "submission_status": "submitted"}'
        ]
        out = self._run(
            monkeypatch,
            mode="voice_sip",
            job=self._carrier_sip_job(provider),
            status_lines=lines,
            acquire=_acquire,
        )
        assert out.phase == "completed"
        # The default carrier calls the lease exactly as before (no kwarg).
        assert calls == [("job-x", 900)]

    def test_voice_sip_unknown_carrier_is_refused_before_lease(self, monkeypatch):
        from temporalio.exceptions import ApplicationError

        async def _acquire(*args, **kwargs):  # pragma: no cover - must not run
            raise AssertionError("an unknown carrier must not lease")

        with pytest.raises(ApplicationError) as excinfo:
            self._run(
                monkeypatch,
                mode="voice_sip",
                job=self._carrier_sip_job("bogus"),
                status_lines=[],
                acquire=_acquire,
            )
        assert excinfo.value.type == "unsupported_telephony_provider"

    def test_web_voice_never_leases(self, monkeypatch):
        async def _acquire(  # pragma: no cover - must not be called
            job_id, run_seconds
        ):
            raise AssertionError("web voice must not lease a DID")

        job = {
            "mode": "voice_webrtc",
            "voice": {
                "agent_definition": {"transport": {"kind": "webrtc"}},
                "params": {},
            },
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {"run_id": "run-x", "secret_env": []},
        }
        lines = [
            '{"phase": "completed", "job_id": "job-x", "submission_status": "submitted"}'
        ]
        out = self._run(
            monkeypatch,
            mode="voice_webrtc",
            job=job,
            status_lines=lines,
            acquire=_acquire,
        )
        assert out.phase == "completed"

    def _originator_sip_job(self, originator):
        return {
            "mode": "voice_sip",
            "voice": {
                "agent_definition": {
                    "transport": {
                        "kind": "sip_inbound",
                        "inbound_call_originator": originator,
                    }
                },
                "params": {},
            },
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {"run_id": "run-x", "secret_env": []},
        }

    @pytest.mark.parametrize("originator", ["retell", "vapi"])
    @pytest.mark.parametrize(
        "slot",
        [
            {"slot_id": "s1", "dispatch_rule_name": "r1"},
            # A whitespace-only DID must be treated as absent, not as
            # a real leased number — both _inject_did_slot and the guard's
            # own .strip() must agree it never reaches metadata.leased_did.
            {"slot_id": "s1", "dispatch_rule_name": "r1", "did": " "},
        ],
        ids=["no_did_key", "whitespace_only_did"],
    )
    def test_guard_blocks_originator_job_when_lease_has_no_did(
        self, monkeypatch, originator, slot, tmp_path
    ):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        exec_calls = []
        released = []

        async def _fake_exec(*args, **kwargs):
            exec_calls.append(args)
            return _FakeProc([])

        async def _acquire(job_id, run_seconds):
            return slot

        async def _release(slot):
            released.append(slot)

        # Pin the scratch dir so we can assert it is cleaned up when
        # the guard raises before any child is ever spawned.
        scratch_dir = tmp_path / "alk-runner-scratch"
        scratch_dir.mkdir()
        # Also pin _runs_base() into tmp_path so the run_root assertion below
        # exercises the real path, not the host's system temp dir.
        runs_base = tmp_path / "alk-runner-runs"
        monkeypatch.setenv("ALK_RUNNER_RUN_ROOT", str(runs_base))

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
        monkeypatch.setattr(hr, "_release_did_slot", _release)
        monkeypatch.setattr(hr.tempfile, "mkdtemp", lambda *a, **k: str(scratch_dir))

        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_sip",
            job_json=json.dumps(self._originator_sip_job(originator)),
            run_seconds=900,
        )

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr.run_hosted_sdk_job(inp))
        assert excinfo.value.non_retryable
        assert excinfo.value.type == "inbound_originator_requires_leased_did"
        assert exec_calls == []
        # The leased slot must still be released even though the guard raised.
        assert released == [slot]
        # No child was ever started, so the scratch dir must not leak.
        assert not scratch_dir.exists()
        # Nor must the empty run_root the guard blocked before any child
        # could write artifacts into it.
        assert not (runs_base / "job-x").exists()

    @pytest.mark.parametrize("originator", ["retell", "vapi"])
    def test_guard_blocks_originator_job_when_lease_returns_none(
        self, monkeypatch, originator
    ):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        exec_calls = []
        release_calls = []

        async def _fake_exec(*args, **kwargs):
            exec_calls.append(args)
            return _FakeProc([])

        async def _acquire(job_id, run_seconds):
            return None

        async def _release(slot):  # pragma: no cover - must not be called
            release_calls.append(slot)

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
        monkeypatch.setattr(hr, "_release_did_slot", _release)

        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_sip",
            job_json=json.dumps(self._originator_sip_job(originator)),
            run_seconds=900,
        )

        with pytest.raises(ApplicationError):
            asyncio.run(hr.run_hosted_sdk_job(inp))
        assert exec_calls == []
        assert release_calls == []

    @pytest.mark.parametrize("originator", ["retell", "vapi"])
    def test_guard_rejects_whitespace_leased_did_planted_directly(
        self, monkeypatch, originator
    ):
        # Pin the guard's OWN .strip() independently of
        # _inject_did_slot's — plant metadata.leased_did = " " directly
        # (bypassing _inject_did_slot entirely: the lease returns no slot, so
        # the injector never runs) and confirm the guard still treats
        # whitespace-only as no DID rather than relying on the injector to
        # have already cleaned it up.
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        exec_calls = []

        async def _fake_exec(*args, **kwargs):
            exec_calls.append(args)
            return _FakeProc([])

        async def _acquire(job_id, run_seconds):
            return None

        async def _release(slot):  # pragma: no cover - must not be called
            pass

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
        monkeypatch.setattr(hr, "_release_did_slot", _release)

        job = self._originator_sip_job(originator)
        job["metadata"]["leased_did"] = " "

        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_sip",
            job_json=json.dumps(job),
            run_seconds=900,
        )

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr.run_hosted_sdk_job(inp))
        assert excinfo.value.non_retryable
        assert excinfo.value.type == "inbound_originator_requires_leased_did"
        assert exec_calls == []

    @pytest.mark.parametrize("originator", ["retell", "vapi"])
    def test_guard_blocks_originator_job_when_only_stale_params_inbound_did_set(
        self, monkeypatch, originator
    ):
        # Regression guard: the guard predicate must read
        # metadata.leased_did, not voice.params.inbound_did. A job that
        # (incorrectly) carries only the stale params location and no
        # metadata.leased_did must still be blocked.
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        exec_calls = []

        async def _fake_exec(*args, **kwargs):
            exec_calls.append(args)
            return _FakeProc([])

        async def _acquire(job_id, run_seconds):
            return {"slot_id": "s1", "dispatch_rule_name": "r1"}  # no "did"

        async def _release(slot):
            pass

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
        monkeypatch.setattr(hr, "_release_did_slot", _release)

        job = self._originator_sip_job(originator)
        job["voice"]["params"]["inbound_did"] = "+15557654321"

        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_sip",
            job_json=json.dumps(job),
            run_seconds=900,
        )

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr.run_hosted_sdk_job(inp))
        assert excinfo.value.type == "inbound_originator_requires_leased_did"
        assert exec_calls == []

    def test_guard_blocks_originator_job_when_lease_has_rule_but_no_room(
        self, monkeypatch
    ):
        # D11: a leased slot naming a routing rule but no room can never route
        # a call to the simulator — refuse before spawning (mirrors
        # test_guard_blocks_originator_job_when_lease_has_no_did).
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        exec_calls = []
        released = []

        async def _fake_exec(*args, **kwargs):
            exec_calls.append(args)
            return _FakeProc([])

        async def _acquire(job_id, run_seconds):
            return {
                "did": "+15557654321",
                "dispatch_rule_name": "rule-9",
                "slot_id": "s9",
            }

        async def _release(slot):
            released.append(slot["slot_id"])

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
        monkeypatch.setattr(hr, "_release_did_slot", _release)

        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_sip",
            job_json=json.dumps(self._originator_sip_job("retell")),
            run_seconds=900,
        )

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr.run_hosted_sdk_job(inp))
        assert excinfo.value.non_retryable
        assert excinfo.value.type == "leased_slot_requires_room"
        assert exec_calls == []
        assert released == ["s9"]

    def test_guard_room_message_falls_back_to_unknown_slot_id(self, monkeypatch):
        # D11: a malformed lease is the very case this guard exists for, so
        # slot_id/slot can both be missing too — the message must not render
        # the literal "None" for the slot identity.
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        async def _fake_exec(*args, **kwargs):
            return _FakeProc([])

        async def _acquire(job_id, run_seconds):
            return {"did": "+15557654321", "dispatch_rule_name": "rule-9"}

        async def _release(slot):
            pass

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
        monkeypatch.setattr(hr, "_release_did_slot", _release)

        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_sip",
            job_json=json.dumps(self._originator_sip_job("retell")),
            run_seconds=900,
        )

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr.run_hosted_sdk_job(inp))
        assert excinfo.value.type == "leased_slot_requires_room"
        assert "<unknown>" in str(excinfo.value)
        assert "None" not in str(excinfo.value)

    def test_slot_with_did_and_no_routing_fields_spawns_normally(self, monkeypatch):
        # A slot naming neither a rule nor a room is not a malformed lease —
        # the kit self-provisions its own rule for it, exactly as today.
        async def _acquire(job_id, run_seconds):
            return {"did": "+15557654321", "slot_id": "s9"}

        job = self._originator_sip_job("retell")
        lines = [
            '{"phase": "completed", "job_id": "job-x", "submission_status": "submitted"}'
        ]
        out = self._run(
            monkeypatch,
            mode="voice_sip",
            job=job,
            status_lines=lines,
            acquire=_acquire,
        )
        assert out.phase == "completed"

    def test_number_guard_fires_before_room_guard(self, monkeypatch):
        # Guard order: a slot with a routing rule and no number is reported as
        # the missing-number guard, not the missing-room guard.
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        exec_calls = []

        async def _fake_exec(*args, **kwargs):
            exec_calls.append(args)
            return _FakeProc([])

        async def _acquire(job_id, run_seconds):
            return {"dispatch_rule_name": "rule-9", "slot_id": "s9"}

        async def _release(slot):
            pass

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
        monkeypatch.setattr(hr, "_release_did_slot", _release)

        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_sip",
            job_json=json.dumps(self._originator_sip_job("retell")),
            run_seconds=900,
        )

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr.run_hosted_sdk_job(inp))
        assert excinfo.value.type == "inbound_originator_requires_leased_did"
        assert exec_calls == []

    def test_sip_outbound_job_with_rule_only_slot_not_refused_by_d11(self, monkeypatch):
        # A sip_outbound job also leases a slot today and must not trip the
        # sip_inbound-only D11 guard.
        async def _acquire(job_id, run_seconds):
            return {
                "did": "+15557654321",
                "dispatch_rule_name": "rule-9",
                "slot_id": "s9",
            }

        job = {
            "mode": "voice_sip",
            "voice": {
                "agent_definition": {
                    "transport": {"kind": "sip_outbound", "sip_call_to": "+1"}
                },
                "params": {},
            },
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {"run_id": "run-x", "secret_env": []},
        }
        lines = [
            '{"phase": "completed", "job_id": "job-x", "submission_status": "submitted"}'
        ]
        out = self._run(
            monkeypatch,
            mode="voice_sip",
            job=job,
            status_lines=lines,
            acquire=_acquire,
        )
        assert out.phase == "completed"

    def test_guard_leaves_chat_job_untouched(self, monkeypatch):
        # A chat job has no "voice" key at all — the guard's safe .get() chain
        # must not raise or block it.
        job = {
            "mode": "chat",
            "spec": {"run_id": "run-x", "target": {"secret_refs": {}}},
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {"run_id": "run-x"},
        }
        lines = [
            '{"phase": "completed", "job_id": "job-x", "submission_status": "submitted"}'
        ]
        out = self._run(monkeypatch, mode="chat", job=job, status_lines=lines)
        assert out.phase == "completed"

    def test_missing_provider_credential_blocks_child_and_releases_slot(
        self, monkeypatch, tmp_path
    ):
        # A secret_env ref to a deleted/nonexistent ProviderCredentials row must
        # never fall through to the worker's own env — it should fail loudly
        # before the child ever dials on the platform's own key.
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.models.agent_definition import ProviderCredentials
        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        exec_calls = []
        released = []

        async def _fake_exec(*args, **kwargs):
            exec_calls.append(args)
            return _FakeProc([])

        async def _acquire(job_id, run_seconds):
            return {
                "did": "+15557654321",
                "dispatch_rule_name": "r1",
                "room_name": "sim-slot-01",
                "slot_id": "s1",
            }

        async def _release(slot):
            released.append(slot["slot_id"])

        def _raise_missing(*args, **kwargs):
            raise ProviderCredentials.DoesNotExist

        # Pin the scratch dir so we can assert it is cleaned up when
        # credential resolution raises before any child is ever spawned.
        scratch_dir = tmp_path / "alk-runner-scratch"
        scratch_dir.mkdir()

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
        monkeypatch.setattr(hr, "_release_did_slot", _release)
        monkeypatch.setattr(ProviderCredentials.objects, "get", _raise_missing)
        monkeypatch.setattr(hr.tempfile, "mkdtemp", lambda *a, **k: str(scratch_dir))

        job = {
            "mode": "voice_sip",
            "voice": {
                "agent_definition": {
                    "transport": {
                        "kind": "sip_inbound",
                        "inbound_call_originator": "retell",
                    }
                },
                "params": {},
            },
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {
                "run_id": "run-x",
                "secret_env": [
                    {
                        "key": "RETELL_API_KEY",
                        "manager": "provider_credentials",
                        "credential_id": "does-not-exist",
                        "field": "api_key",
                    }
                ],
            },
        }
        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_sip",
            job_json=json.dumps(job),
            run_seconds=900,
        )

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr.run_hosted_sdk_job(inp))
        assert excinfo.value.type == "provider_credentials_missing"
        assert excinfo.value.non_retryable
        assert exec_calls == []
        # The leased slot must still be released even though resolution raised.
        assert released == ["s1"]
        # No child was ever started, so the scratch dir must not leak.
        assert not scratch_dir.exists()

    def test_empty_provider_credential_field_blocks_child_and_releases_slot(
        self, monkeypatch
    ):
        # An existing ProviderCredentials row whose resolved field
        # decrypts to an empty string must fail exactly like a missing row —
        # never let the child dial on an empty key.
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.models.agent_definition import ProviderCredentials
        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        exec_calls = []
        released = []

        async def _fake_exec(*args, **kwargs):
            exec_calls.append(args)
            return _FakeProc([])

        async def _acquire(job_id, run_seconds):
            return {
                "did": "+15557654321",
                "dispatch_rule_name": "r1",
                "room_name": "sim-slot-01",
                "slot_id": "s1",
            }

        async def _release(slot):
            released.append(slot["slot_id"])

        fake_credentials = SimpleNamespace(
            get_api_key=lambda: "", get_api_secret=lambda: ""
        )

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
        monkeypatch.setattr(hr, "_release_did_slot", _release)
        monkeypatch.setattr(
            ProviderCredentials.objects, "get", lambda *a, **k: fake_credentials
        )

        job = {
            "mode": "voice_sip",
            "voice": {
                "agent_definition": {
                    "transport": {
                        "kind": "sip_inbound",
                        "inbound_call_originator": "retell",
                    }
                },
                "params": {},
            },
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {
                "run_id": "run-x",
                "secret_env": [
                    {
                        "key": "RETELL_API_KEY",
                        "manager": "provider_credentials",
                        "credential_id": "cred-1",
                        "field": "api_key",
                    }
                ],
            },
        }
        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_sip",
            job_json=json.dumps(job),
            run_seconds=900,
        )

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr.run_hosted_sdk_job(inp))
        assert excinfo.value.type == "provider_credentials_missing"
        assert excinfo.value.non_retryable
        assert exec_calls == []
        assert released == ["s1"]

    def test_livekit_webrtc_empty_api_secret_blocks_child(self, monkeypatch):
        # Reachable for a backend-built job — a customer LiveKit
        # ProviderCredentials row saved with an api_key but a blank
        # api_secret (services/hosted_runner.py's _voice_livekit_runtime
        # webrtc branch emits a provider_credentials ref for both fields).
        # No DID lease is involved on the webrtc path.
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.models.agent_definition import ProviderCredentials
        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        exec_calls = []

        async def _fake_exec(*args, **kwargs):
            exec_calls.append(args)
            return _FakeProc([])

        fake_credentials = SimpleNamespace(
            get_api_key=lambda: "customer-lk-key", get_api_secret=lambda: ""
        )

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(
            ProviderCredentials.objects, "get", lambda *a, **k: fake_credentials
        )

        job = {
            "mode": "voice_webrtc",
            "voice": {
                "agent_definition": {"transport": {"kind": "webrtc"}},
                "params": {},
            },
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {
                "run_id": "run-x",
                "secret_env": [
                    {
                        "key": "LIVEKIT_API_KEY",
                        "manager": "provider_credentials",
                        "credential_id": "cred-2",
                        "field": "api_key",
                    },
                    {
                        "key": "LIVEKIT_API_SECRET",
                        "manager": "provider_credentials",
                        "credential_id": "cred-2",
                        "field": "api_secret",
                    },
                ],
            },
        }
        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_webrtc",
            job_json=json.dumps(job),
            run_seconds=900,
        )

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr.run_hosted_sdk_job(inp))
        assert excinfo.value.type == "provider_credentials_missing"
        assert exec_calls == []

    def test_env_passthrough_customer_key_blocks_child_even_when_worker_has_value(
        self, monkeypatch
    ):
        # A manager:"env" ref for a CUSTOMER provider key must never
        # let the child dial on the worker's own key — even when the worker
        # process happens to have that exact env var set (e.g. for the
        # platform's own, unrelated use). The ref itself is the bug signal,
        # not just an unresolved lookup.
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        monkeypatch.setenv("RETELL_API_KEY", "platform-key")

        exec_calls = []

        async def _fake_exec(*args, **kwargs):
            exec_calls.append(args)
            return _FakeProc([])

        async def _acquire(job_id, run_seconds):
            return {
                "did": "+15557654321",
                "dispatch_rule_name": "r1",
                "room_name": "sim-slot-01",
                "slot_id": "s1",
            }

        async def _release(slot):
            pass

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
        monkeypatch.setattr(hr, "_release_did_slot", _release)

        job = self._originator_sip_job("retell")
        job["metadata"]["secret_env"] = [
            {"key": "RETELL_API_KEY", "manager": "env", "source": "RETELL_API_KEY"},
        ]

        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_sip",
            job_json=json.dumps(job),
            run_seconds=900,
        )

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr.run_hosted_sdk_job(inp))
        assert excinfo.value.type == "provider_credentials_missing"
        assert excinfo.value.non_retryable
        assert exec_calls == []

    def test_env_passthrough_system_livekit_key_still_reaches_child(self, monkeypatch):
        # Positive case: a system LiveKit runtime var
        # (platform-owned by design, see _voice_livekit_runtime) must still
        # reach the child via env passthrough.
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        monkeypatch.setenv("LIVEKIT_API_KEY", "system-lk-key")

        seen_env = {}

        async def _fake_exec(*args, **kwargs):
            seen_env.update(kwargs.get("env") or {})
            return _FakeProc(
                [
                    b'{"phase": "completed", "job_id": "job-x", '
                    b'"submission_status": "submitted"}'
                ]
            )

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)

        job = {
            "mode": "voice_webrtc",
            "voice": {
                "agent_definition": {"transport": {"kind": "webrtc"}},
                "params": {},
            },
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {
                "run_id": "run-x",
                "secret_env": [
                    {
                        "key": "LIVEKIT_API_KEY",
                        "manager": "env",
                        "source": "LIVEKIT_API_KEY",
                    },
                ],
            },
        }
        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_webrtc",
            job_json=json.dumps(job),
            run_seconds=900,
        )
        out = asyncio.run(hr.run_hosted_sdk_job(inp))
        assert out.phase == "completed"
        assert seen_env["LIVEKIT_API_KEY"] == "system-lk-key"

    def test_declared_ref_that_resolves_to_nothing_is_scrubbed_not_inherited(
        self, monkeypatch
    ):
        # A declared secret_env ref that resolves to
        # nothing (here, a falsy credential_id -> _resolve_provider_credential
        # returns None) must not fall back to whatever the worker process
        # happens to have under that name. LIVEKIT_API_KEY is not on the
        # child env allowlist, and the ref-scoped scrub in _child_environment
        # (_secret_env_ref_keys pop) also removes it; the overlay from
        # _resolve_voice_secret_env adds nothing back for an unresolved ref.
        import asyncio

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        monkeypatch.setenv("LIVEKIT_API_KEY", "platform-lk")

        seen_env = {}

        async def _fake_exec(*args, **kwargs):
            seen_env.update(kwargs.get("env") or {})
            return _FakeProc(
                [
                    b'{"phase": "completed", "job_id": "job-x", '
                    b'"submission_status": "submitted"}'
                ]
            )

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)

        job = {
            "mode": "voice_webrtc",
            "voice": {
                "agent_definition": {"transport": {"kind": "webrtc"}},
                "params": {},
            },
            "sink": {"api_url": "http://localhost:8000"},
            "metadata": {
                "run_id": "run-x",
                "secret_env": [
                    {
                        "key": "LIVEKIT_API_KEY",
                        "manager": "provider_credentials",
                        "credential_id": "",
                        "field": "api_key",
                    }
                ],
            },
        }
        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_webrtc",
            job_json=json.dumps(job),
            run_seconds=900,
        )
        out = asyncio.run(hr.run_hosted_sdk_job(inp))
        assert out.phase == "completed"
        assert "LIVEKIT_API_KEY" not in seen_env

    def test_setting_manager_ref_for_customer_key_is_blocked(self):
        # A manager:"setting" ref for a customer
        # provider key must be blocked exactly like a manager:"env" ref —
        # the customer-key rule must not live only inside the env-passthrough
        # branch, where a "setting" ref (or any future manager) would
        # silently bypass it.
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities.hosted_runner import (
            _resolve_voice_secret_env,
        )

        job = {
            "metadata": {
                "secret_env": [
                    {
                        "key": "RETELL_API_KEY",
                        "manager": "setting",
                        "setting": "RETELL_API_KEY",
                    }
                ]
            }
        }
        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(_resolve_voice_secret_env(job))
        assert excinfo.value.type == "provider_credentials_missing"
        assert excinfo.value.non_retryable


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestVoiceSecretResolution:
    def test_resolve_provider_credential_decrypts(self, organization, workspace):
        import asyncio

        from simulate.models.agent_definition import (
            AgentDefinition,
            ProviderCredentials,
        )
        from simulate.temporal.activities.hosted_runner import (
            _resolve_voice_secret_env,
        )

        agent = AgentDefinition.objects.create(
            agent_name="v",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            inbound=True,
            description="d",
            organization=organization,
            workspace=workspace,
        )
        creds = ProviderCredentials.objects.create(
            agent_definition=agent,
            provider_type="vapi",
            api_key="plain-vapi-key",
        )
        job = {
            "metadata": {
                "secret_env": [
                    {
                        "key": "VAPI_API_KEY",
                        "manager": "provider_credentials",
                        "credential_id": str(creds.id),
                        "field": "api_key",
                    }
                ]
            }
        }
        resolved = asyncio.run(_resolve_voice_secret_env(job))
        assert resolved["VAPI_API_KEY"] == "plain-vapi-key"


# ---------------------------------------------------------------------------
# Hosted chat target key — the http target uses only the customer's own key
# ---------------------------------------------------------------------------

_CHAT_TARGET_URL = "https://chat.example.test/v1"

# Worker env names the hosted child must never inherit: each added exact name,
# plus one name per added prefix. Literal on purpose, so the list does not
# follow the module's constants if an entry is removed there.
_NEWLY_DENIED_CHILD_ENV = [
    "PG_PASSWORD",
    "PG_USER",
    "CH_PASSWORD",
    "CH_USERNAME",
    "INTEGRATION_ENCRYPTION_KEY",
    "AGENTCC_INTERNAL_API_KEY",
    "AGENTCC_ADMIN_TOKEN",
    "AGENTCC_ADMIN_TOKEN_PREVIOUS",
    "AGENTCC_WEBHOOK_SECRET",
    "AGENTCC_HARNESS_API_KEY",
    "PROPERTY_CATALOG_CH_PASSWORD",
    "S3_SECRET_KEY",
    "GCS_HMAC_SECRET_KEY",
    "CHANNEL_REDIS_URL",
    "FI_API_KEY",
    "FI_SECRET_KEY",
    "FUTURE_AGI_API_KEY",
    "FUTURE_AGI_SECRET_KEY",
    "AGENT_LEARNING_API_KEY",
    "AGENT_LEARNING_SECRET_KEY",
    "PG_SOMETHING",
    "CH_SOMETHING",
    "CHANNEL_SOMETHING",
]

# Worker env names that are not on the child env allowlist, so the child never
# inherits them. Literal on purpose; the last entry is an arbitrary name.
_NOT_ALLOWLISTED_CHILD_ENV = [
    "CH25_PASSWORD",
    "CH25_USER",
    "MINIO_ROOT_PASSWORD",
    "SQL_WORKBENCH_PRIMARY_CH_PASSWORD",
    "DATABASE_URL",
    "REDIS_URL",
    "CELERY_BROKER_URL",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "INTERNAL_API_SECRET",
    "FI_API_KEY",
    "FI_SECRET_KEY",
    "FUTURE_AGI_API_URL",
    "HARNESS_ACTOR_WORLD",
    "SOME_UNKNOWN_SETTING",
]

# Every exact name on the child env allowlist. Literal on purpose, and pinned
# to the module constant by test_allowlist_literal_matches_the_module.
_ALLOWLISTED_CHILD_ENV_EXACT = [
    "PATH",
    "PYTHONPATH",
    "PYTHONUNBUFFERED",
    "PYTHONIOENCODING",
    "PYTHONUTF8",
    "PYTHONHASHSEED",
    "PYTHONDONTWRITEBYTECODE",
    "LANG",
    "LC_ALL",
    "HOME",
    "TMPDIR",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
    "ALK_UNSAFE_INPROCESS_CODE_ACTORS",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "SIMULATOR_LLM_API_KEY",
    "SIMULATOR_LLM_BASE_URL",
    "SIMULATOR_LLM_API_KEY_HEADER",
    "SIMULATOR_LLM_THINKING",
    "SIMULATOR_LLM_FALLBACK_MODELS",
    "AGENTCC_API_KEY",
    "AGENTCC_BASE_URL",
    "DEEPGRAM_API_KEY",
    "CARTESIA_API_KEY",
    "ELEVEN_API_KEY",
    "ELEVENLABS_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "ALK_VOICE_MAX_CASE_CONCURRENCY",
    "HARNESS_CALLER_BARGE_IN_RATE",
    "LIVEKIT_INBOUND_TRUNK_ID",
    "VAPI_ASSISTANT_ID",
    "VAPI_PHONE_NUMBER_ID",
    "VAPI_PUBLIC_API_KEY",
    "VAPI_API_BASE_URL",
    "RETELL_API_BASE_URL",
]

# Django settings that hold backend logins under names the child-env denylist
# does not match. A manager:"setting" secret_env ref may not name them.
_UNLISTED_SETTING_NAMES = ["DATABASES", "CLICKHOUSE", "CACHES"]

# Env-passthrough secret_env refs whose source is not on the passthrough
# allowlist. Each is paired with the worker env name the resolver would read.
_UNLISTED_PASSTHROUGH_REFS = [
    (
        {"key": "SIM_VALUE", "manager": "env", "source": "AWS_SECRET_ACCESS_KEY"},
        "AWS_SECRET_ACCESS_KEY",
    ),
    (
        {
            "key": "SIM_VALUE",
            "manager": "env",
            "source": "GOOGLE_APPLICATION_CREDENTIALS",
        },
        "GOOGLE_APPLICATION_CREDENTIALS",
    ),
    (
        {"key": "SIM_VALUE", "manager": "env", "source": "DATABASE_URL"},
        "DATABASE_URL",
    ),
    (
        {"key": "SIM_VALUE", "manager": "env", "source": "SOME_UNLISTED_NAME"},
        "SOME_UNLISTED_NAME",
    ),
    (
        {
            "key": "SIM_VALUE",
            "manager": "env",
            "source": "HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS",
        },
        "HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS",
    ),
    # No source: the key is the name read.
    ({"key": "AWS_SECRET_ACCESS_KEY", "manager": "env"}, "AWS_SECRET_ACCESS_KEY"),
    # No manager, and an unknown manager, both resolve as env passthrough.
    ({"key": "SIM_VALUE", "source": "AWS_SECRET_ACCESS_KEY"}, "AWS_SECRET_ACCESS_KEY"),
    (
        {"key": "SIM_VALUE", "manager": "vault", "source": "AWS_SECRET_ACCESS_KEY"},
        "AWS_SECRET_ACCESS_KEY",
    ),
    # A listed key does not make an unlisted source acceptable.
    (
        {
            "key": "LIVEKIT_API_KEY",
            "manager": "env",
            "source": "AWS_SECRET_ACCESS_KEY",
        },
        "AWS_SECRET_ACCESS_KEY",
    ),
]

_SIMULATOR_GOOGLE_SOURCE_NAMES = [
    "HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS",
    "HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT",
    "HOSTED_SIMULATOR_GOOGLE_CLOUD_LOCATION",
    "HOSTED_SIMULATOR_GOOGLE_GENAI_USE_VERTEXAI",
]
_SIMULATOR_GOOGLE_CHILD_NAMES = [
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "GOOGLE_GENAI_USE_VERTEXAI",
]


def _clear_simulator_google_env(monkeypatch):
    """Unset every HOSTED_SIMULATOR_* source and worker GOOGLE_* child name."""
    for name in (*_SIMULATOR_GOOGLE_SOURCE_NAMES, *_SIMULATOR_GOOGLE_CHILD_NAMES):
        monkeypatch.delenv(name, raising=False)


# Synthetic stand-in for a service-account file; never a real credential.
_SYNTHETIC_GOOGLE_CREDENTIAL = b'{"type": "synthetic-test-credential"}'
_SYNTHETIC_GOOGLE_PROJECT = "synthetic-proj-7d3"


@pytest.fixture
def _reset_simulator_google_warning(monkeypatch):
    """Clear the once-per-process shared-credential warning flag for one test;
    monkeypatch restores the previous value afterwards."""
    from simulate.temporal.activities import hosted_runner as hr

    monkeypatch.setitem(hr._SIMULATOR_GOOGLE_SHARED_WARNING, "logged", False)


def _set_google_credential_files(
    monkeypatch, tmp_path, runner_content, simulator_content
):
    """Point the runner's and the simulator's credential names at two tmp
    files holding the given synthetic bytes; return both paths."""
    runner_file = tmp_path / "runner-sa.json"
    simulator_file = tmp_path / "simulator-sa.json"
    runner_file.write_bytes(runner_content)
    simulator_file.write_bytes(simulator_content)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(runner_file))
    monkeypatch.setenv(
        "HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS", str(simulator_file)
    )
    return runner_file, simulator_file


def _shared_google_warnings(logs):
    return [
        entry
        for entry in logs
        if entry["event"] == "hosted_simulator_google_credentials_shared"
    ]


class _RecordingEnviron(dict):
    """A stand-in for os.environ that records every name looked up."""

    def __init__(self, values, read_names):
        super().__init__(values)
        self._read_names = read_names

    def get(self, name, default=None):
        self._read_names.append(name)
        return super().get(name, default)

    def __getitem__(self, name):
        self._read_names.append(name)
        return super().__getitem__(name)


def _chat_job(target_secret_refs):
    return {
        "mode": "chat",
        "spec": {
            "run_id": "run-x",
            "target": {
                "adapter": "http",
                "config": {"url": _CHAT_TARGET_URL},
                "secret_refs": target_secret_refs,
            },
        },
        "sink": {"api_url": "http://localhost:8000"},
        "metadata": {"run_id": "run-x"},
    }


def _run_chat_job(monkeypatch, tmp_path, job, exec_calls=None):
    """Run a chat job through run_hosted_sdk_job with a stub child and return
    the environment the child was started with."""
    import asyncio

    from simulate.temporal.activities import hosted_runner as hr
    from simulate.temporal.types.hosted_runner import RunHostedJobInput

    seen_env: dict[str, str] = {}

    async def _fake_exec(*args, **kwargs):
        if exec_calls is not None:
            exec_calls.append(args)
        seen_env.update(kwargs.get("env") or {})
        return _FakeProc(
            [
                b'{"phase": "completed", "job_id": "job-x", '
                b'"submission_status": "submitted"}'
            ]
        )

    monkeypatch.setenv("ALK_RUNNER_RUN_ROOT", str(tmp_path))
    monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
    inp = RunHostedJobInput(
        job_id="job-x",
        run_id="run-x",
        mode="chat",
        job_json=json.dumps(job),
        run_seconds=None,
    )
    out = asyncio.run(hr.run_hosted_sdk_job(inp))
    assert out.phase == "completed"
    return seen_env


def _watch_run_state(monkeypatch, tmp_path):
    """Point scratch and the run root at empty dirs under ``tmp_path`` and
    note the free child slots, so a refused run can be checked for leftovers."""
    import tempfile

    from simulate.temporal.activities import hosted_runner as hr

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    return SimpleNamespace(
        scratch=scratch, runs=runs, free_slots=hr._child_semaphore._value
    )


def _assert_no_partial_state(state, exec_calls):
    """A refused run started no child and left no scratch dir (job.json), no
    run root and no held child slot."""
    from simulate.temporal.activities import hosted_runner as hr

    assert exec_calls == []
    assert list(state.scratch.iterdir()) == []
    assert list(state.runs.iterdir()) == []
    assert hr._child_semaphore._value == state.free_slots


def _build_http_target(monkeypatch, creds):
    """Build the chat target as if a chat-endpoint source returned ``creds``."""
    from simulate.services import hosted_runner

    monkeypatch.setattr(
        hosted_runner, "_chat_target_credentials", lambda _a, **_kw: creds
    )
    return hosted_runner._build_target(SimpleNamespace())


class TestHostedChatTargetKey:
    @pytest.fixture(autouse=True)
    def _skip_db_connection_hygiene(self, monkeypatch):
        """These tests touch no database; the activity's Django
        connection-hygiene call must not open a real DB connection on the
        shared sync_to_async thread, or results depend on test order."""
        from simulate.temporal.activities import hosted_runner as hr

        monkeypatch.setattr(hr, "close_old_connections", lambda: None)

    def test_voice_credential_rows_do_not_make_an_http_target(self, settings):
        from simulate.services.hosted_runner import _build_target

        settings.ALK_RUNNER_DEFAULT_CHAT_TARGET = "my_module:reply"
        creds = SimpleNamespace(
            id=uuid.uuid4(), server_url=_CHAT_TARGET_URL, api_key="enc::stored"
        )
        agent = SimpleNamespace(
            credentials_legacy=creds,
            active_version=SimpleNamespace(credentials=creds),
        )

        target = _build_target(agent)

        assert target["adapter"] == "callable"
        assert target["secret_refs"] == {}

    def test_http_target_without_customer_key_has_no_secret_refs(self, monkeypatch):
        creds = SimpleNamespace(
            id=uuid.uuid4(), server_url=_CHAT_TARGET_URL, api_key=""
        )

        from tracer.services.simulation_mark import (
            SIMULATION_HEADER_SECRET_ENV,
            simulation_request_headers,
        )

        monkeypatch.delenv(SIMULATION_HEADER_SECRET_ENV, raising=False)
        target = _build_http_target(monkeypatch, creds)

        assert target["adapter"] == "http"
        assert target["config"] == {
            "url": _CHAT_TARGET_URL,
            "headers": simulation_request_headers(run_id=None),
        }
        assert "Authorization" not in target["config"]["headers"]
        assert target["secret_refs"] == {}

    def test_http_target_with_customer_key_names_that_credential(self, monkeypatch):
        creds = SimpleNamespace(
            id=uuid.uuid4(), server_url=_CHAT_TARGET_URL, api_key="enc::stored"
        )

        target = _build_http_target(monkeypatch, creds)

        assert target["adapter"] == "http"
        assert target["secret_refs"] == {
            "api_key": {
                "key": "ALK_RUNNER_TARGET_API_KEY",
                "manager": "provider_credentials",
                "credential_id": str(creds.id),
                "field": "api_key",
                "purpose": "api_key",
            }
        }

    def test_chat_run_without_customer_key_gets_no_worker_target_key(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("ALK_RUNNER_TARGET_API_KEY", "worker-target-value")

        seen_env = _run_chat_job(monkeypatch, tmp_path, _chat_job({}))

        assert "ALK_RUNNER_TARGET_API_KEY" not in seen_env

    def test_worker_runner_values_are_not_inherited(self, monkeypatch):
        from simulate.temporal.activities.hosted_runner import _child_environment

        monkeypatch.setenv("ALK_RUNNER_TARGET_API_KEY", "worker-target-value")
        monkeypatch.setenv("ALK_RUNNER_INTERNAL_SECRET", "worker-internal-value")
        monkeypatch.setenv("FI_INTERNAL_SUBMIT_SECRET", "worker-submit-value")

        child_env = _child_environment(_chat_job({}))

        assert "ALK_RUNNER_TARGET_API_KEY" not in child_env
        assert "ALK_RUNNER_INTERNAL_SECRET" not in child_env
        assert "FI_INTERNAL_SUBMIT_SECRET" not in child_env

    def test_sink_submit_secret_still_set_from_sink_ref(self, monkeypatch):
        from simulate.authentication import (
            EXECUTION_SUBMIT_TOKEN_PREFIX,
            verify_execution_submit_token,
        )
        from simulate.temporal.activities.hosted_runner import _child_environment

        exec_id = uuid.uuid4()
        org_id = uuid.uuid4()
        monkeypatch.setenv("INTERNAL_API_SECRET", "sink-ref-value")
        monkeypatch.setenv("FI_INTERNAL_SUBMIT_SECRET", "worker-submit-value")
        job = _chat_job({})
        job["organization_id"] = str(org_id)
        job["sink"]["test_execution_id"] = str(exec_id)
        job["sink"]["secret_refs"] = {
            "internal_api_secret": {
                "manager": "env",
                "key": "INTERNAL_API_SECRET",
                "purpose": "internal_api_secret",
            }
        }

        child_env = _child_environment(job)

        submit_token = child_env["FI_INTERNAL_SUBMIT_SECRET"]
        assert submit_token.startswith(EXECUTION_SUBMIT_TOKEN_PREFIX)
        assert submit_token not in ("sink-ref-value", "worker-submit-value")
        verified = verify_execution_submit_token(submit_token, secret="sink-ref-value")
        assert verified == (exec_id, org_id)
        assert "INTERNAL_API_SECRET" not in child_env

    @pytest.mark.parametrize(
        ("purpose", "source"),
        [
            ("internal_api_secret", "AGENTCC_ADMIN_TOKEN"),
            ("internal_api_secret", "AGENTCC_ADMIN_TOKEN_PREVIOUS"),
            ("api_key", "FI_SECRET_KEY"),
        ],
    )
    def test_sink_ref_requires_its_own_source_before_spawn(
        self, monkeypatch, tmp_path, purpose, source
    ):
        from temporalio.exceptions import ApplicationError

        job = _chat_job({})
        job["sink"]["secret_refs"] = {
            purpose: {"manager": "env", "key": source, "purpose": purpose}
        }
        exec_calls = []
        state = _watch_run_state(monkeypatch, tmp_path)

        with pytest.raises(ApplicationError) as excinfo:
            _run_chat_job(monkeypatch, state.runs, job, exec_calls)

        assert excinfo.value.type == "sink_secret_ref_refused"
        assert excinfo.value.non_retryable
        _assert_no_partial_state(state, exec_calls)

    @pytest.mark.parametrize("manager", ["env", "setting", None])
    def test_target_ref_with_other_manager_is_refused(self, monkeypatch, manager):
        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities.hosted_runner import _child_environment

        monkeypatch.setenv("ALK_RUNNER_TARGET_API_KEY", "worker-target-value")
        ref = {"key": "ALK_RUNNER_TARGET_API_KEY", "purpose": "api_key"}
        if manager is not None:
            ref["manager"] = manager

        with pytest.raises(ApplicationError) as excinfo:
            _child_environment(_chat_job({"api_key": ref}))

        assert excinfo.value.type == "target_secret_ref_refused"
        assert excinfo.value.non_retryable
        assert "worker-target-value" not in str(excinfo.value)

    def test_env_target_ref_is_refused_before_the_child_starts(
        self, monkeypatch, tmp_path
    ):
        from temporalio.exceptions import ApplicationError

        monkeypatch.setenv("ALK_RUNNER_TARGET_API_KEY", "worker-target-value")
        ref = {
            "manager": "env",
            "key": "ALK_RUNNER_TARGET_API_KEY",
            "purpose": "api_key",
        }
        exec_calls: list = []
        state = _watch_run_state(monkeypatch, tmp_path)

        with pytest.raises(ApplicationError) as excinfo:
            _run_chat_job(
                monkeypatch, state.runs, _chat_job({"api_key": ref}), exec_calls
            )

        assert excinfo.value.type == "target_secret_ref_refused"
        assert excinfo.value.non_retryable
        _assert_no_partial_state(state, exec_calls)

    def test_admin_token_names_are_denied_exactly(self):
        from simulate.temporal.activities.hosted_runner import _CHILD_ENV_DENY_EXACT

        assert "AGENTCC_ADMIN_TOKEN" in _CHILD_ENV_DENY_EXACT
        assert "AGENTCC_ADMIN_TOKEN_PREVIOUS" in _CHILD_ENV_DENY_EXACT

    @pytest.mark.parametrize("name", _NEWLY_DENIED_CHILD_ENV)
    def test_denied_worker_value_is_not_inherited(self, monkeypatch, name):
        from simulate.temporal.activities.hosted_runner import _child_environment

        monkeypatch.setenv(name, "synthetic-denied-value")

        child_env = _child_environment(_chat_job({}))

        assert name not in child_env

    @pytest.mark.parametrize("name", _NOT_ALLOWLISTED_CHILD_ENV)
    def test_unlisted_worker_value_is_not_inherited(self, monkeypatch, name):
        from simulate.temporal.activities.hosted_runner import _child_environment

        monkeypatch.setenv(name, "test-value")

        child_env = _child_environment(_chat_job({}))

        assert name not in child_env

    @pytest.mark.parametrize("name", [*_ALLOWLISTED_CHILD_ENV_EXACT, "LC_CTYPE"])
    def test_allowlisted_worker_value_is_passed_through(
        self, monkeypatch, settings, name
    ):
        from simulate.temporal.activities.hosted_runner import _child_environment

        # Self-hosted: Cloud leaves out the worker's Vapi public key (next test).
        settings.CLOUD_DEPLOYMENT = ""
        monkeypatch.setenv(name, "test-value")

        child_env = _child_environment(_chat_job({}))

        assert child_env[name] == "test-value"

    def test_cloud_worker_vapi_public_key_is_not_inherited(self, monkeypatch, settings):
        from simulate.temporal.activities.hosted_runner import _child_environment

        settings.CLOUD_DEPLOYMENT = "US"
        monkeypatch.setenv("VAPI_PUBLIC_API_KEY", "test-value")
        monkeypatch.setenv("VAPI_ASSISTANT_ID", "test-value")

        child_env = _child_environment(_chat_job({}))

        assert "VAPI_PUBLIC_API_KEY" not in child_env
        assert child_env["VAPI_ASSISTANT_ID"] == "test-value"

    def test_allowlist_literal_matches_the_module(self):
        from simulate.temporal.activities import hosted_runner as hr

        assert set(_ALLOWLISTED_CHILD_ENV_EXACT) == hr._CHILD_ENV_ALLOW_EXACT
        assert len(_ALLOWLISTED_CHILD_ENV_EXACT) == len(hr._CHILD_ENV_ALLOW_EXACT)
        assert hr._CHILD_ENV_ALLOW_PREFIXES == ("LC_",)
        # No allowlisted name is also a backend-only name.
        assert not [
            name
            for name in hr._CHILD_ENV_ALLOW_EXACT
            if hr._is_backend_only_secret(name)
        ]

    def test_runner_set_values_are_added_after_filtering(self, monkeypatch):
        from simulate.authentication import (
            EXECUTION_SUBMIT_TOKEN_PREFIX,
            verify_execution_submit_token,
        )
        from simulate.temporal.activities.hosted_runner import _child_environment

        exec_id = uuid.uuid4()
        org_id = uuid.uuid4()
        monkeypatch.setenv("INTERNAL_API_SECRET", "test-sink-value")
        monkeypatch.setenv("FI_BASE_URL", "http://worker.example.test")
        job = _chat_job({})
        job["organization_id"] = str(org_id)
        job["sink"]["test_execution_id"] = str(exec_id)
        job["sink"]["secret_refs"] = {
            "internal_api_secret": {
                "manager": "env",
                "key": "INTERNAL_API_SECRET",
                "purpose": "internal_api_secret",
            }
        }

        child_env = _child_environment(job)

        submit_token = child_env["FI_INTERNAL_SUBMIT_SECRET"]
        assert submit_token.startswith(EXECUTION_SUBMIT_TOKEN_PREFIX)
        assert submit_token != "test-sink-value"
        verified = verify_execution_submit_token(submit_token, secret="test-sink-value")
        assert verified == (exec_id, org_id)
        assert child_env["FI_BASE_URL"] == "http://localhost:8000"
        assert "INTERNAL_API_SECRET" not in child_env

        # Without a job api_url the worker's own FI_BASE_URL is not inherited.
        job_without_url = _chat_job({})
        del job_without_url["sink"]["api_url"]

        assert "FI_BASE_URL" not in _child_environment(job_without_url)

    def test_filter_log_line_carries_counts_only(self):
        from structlog.testing import capture_logs

        from simulate.temporal.activities.hosted_runner import (
            _child_environment,
            _customer_provider_env_keys,
        )

        # Fill the provider-key cache before the worker env is replaced.
        _customer_provider_env_keys()
        worker_env = {
            "PATH": "/test/bin",
            "LANG": "C.UTF-8",
            "SOME_UNKNOWN_SETTING": "test-unknown-value",
            "DATABASE_URL": "test-database-value",
            "HARNESS_ACTOR_WORLD": "test-world-value",
        }

        with patch.dict("os.environ", worker_env, clear=True), capture_logs() as logs:
            _child_environment(_chat_job({}))

        entries = [
            entry
            for entry in logs
            if entry["event"] == "hosted_runner_child_env_filtered"
        ]
        assert len(entries) == 1
        entry = entries[0]
        assert set(entry) == {"event", "log_level", "dropped", "kept"}
        assert entry["log_level"] == "info"
        assert entry["dropped"] == 3
        assert entry["kept"] == 2
        rendered = repr(logs)
        for name, value in worker_env.items():
            assert name not in rendered
            assert value not in rendered

    def test_hosted_chat_job_starts_with_the_env_the_child_needs(
        self, monkeypatch, tmp_path
    ):
        from simulate.authentication import (
            EXECUTION_SUBMIT_TOKEN_PREFIX,
            verify_execution_submit_token,
        )

        exec_id = uuid.uuid4()
        org_id = uuid.uuid4()
        monkeypatch.setenv("AGENTCC_API_KEY", "synthetic-gateway-key")
        monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
        monkeypatch.setenv("ALK_UNSAFE_INPROCESS_CODE_ACTORS", "1")
        monkeypatch.setenv("INTERNAL_API_SECRET", "synthetic-sink-value")
        monkeypatch.setenv("FI_API_KEY", "synthetic-worker-api-key")
        monkeypatch.setenv("FI_SECRET_KEY", "synthetic-worker-secret-key")
        monkeypatch.setenv("PG_PASSWORD", "synthetic-db-value")
        monkeypatch.setenv("CH_PASSWORD", "synthetic-ch-value")
        job = _chat_job({})
        job["organization_id"] = str(org_id)
        # The backend emits a callable target for hosted chat today.
        job["spec"]["target"] = {
            "adapter": "callable",
            "adapter_version": "1",
            "config": {"target": "my_module:reply"},
            "secret_refs": {},
            "required_capabilities": ["text"],
        }
        job["sink"]["run_test_id"] = "run-test-x"
        job["sink"]["test_execution_id"] = str(exec_id)
        job["sink"]["secret_refs"] = {
            "internal_api_secret": {
                "manager": "env",
                "key": "INTERNAL_API_SECRET",
                "purpose": "internal_api_secret",
            }
        }
        exec_calls: list = []

        seen_env = _run_chat_job(monkeypatch, tmp_path, job, exec_calls)

        assert len(exec_calls) == 1
        assert seen_env["AGENTCC_API_KEY"] == "synthetic-gateway-key"
        assert seen_env["AGENTCC_BASE_URL"] == "https://gateway.example.test"
        assert seen_env["ALK_UNSAFE_INPROCESS_CODE_ACTORS"] == "1"
        submit_token = seen_env["FI_INTERNAL_SUBMIT_SECRET"]
        assert submit_token.startswith(EXECUTION_SUBMIT_TOKEN_PREFIX)
        assert submit_token != "synthetic-sink-value"
        verified = verify_execution_submit_token(
            submit_token, secret="synthetic-sink-value"
        )
        assert verified == (exec_id, org_id)
        assert seen_env["FI_BASE_URL"] == "http://localhost:8000"
        assert seen_env["FI_RUN_TEST_ID"] == "run-test-x"
        assert seen_env["FI_TEST_EXECUTION_ID"] == str(exec_id)
        assert seen_env["FI_RUN_ROOT"] == str(tmp_path / "job-x")
        for name in (
            "INTERNAL_API_SECRET",
            "FI_API_KEY",
            "FI_SECRET_KEY",
            "PG_PASSWORD",
            "CH_PASSWORD",
        ):
            assert name not in seen_env

    @pytest.mark.parametrize(
        "ref",
        [
            {"key": "SIM_VALUE", "manager": "env", "source": "INTERNAL_API_SECRET"},
            {"key": "SIM_VALUE", "manager": "env", "source": "PG_PASSWORD"},
            {"key": "SIM_VALUE", "manager": "env", "source": "PG_SOMETHING"},
            {"key": "FI_API_KEY", "manager": "env"},
            {"key": "AGENTCC_ADMIN_TOKEN", "manager": "env"},
            {
                "key": "SIM_VALUE",
                "manager": "env",
                "source": "AGENTCC_ADMIN_TOKEN_PREVIOUS",
            },
            {
                "key": "AGENTCC_ADMIN_TOKEN_PREVIOUS",
                "manager": "env",
                "source": "LIVEKIT_API_KEY",
            },
            {"key": "SIM_VALUE", "manager": "setting", "setting": "CH_PASSWORD"},
            {"key": "SIM_VALUE", "manager": "setting", "setting": "CHANNEL_REDIS_URL"},
            {"key": "SIM_VALUE", "manager": "setting", "setting": "SECRET_KEY"},
            {"key": "DATABASE_URL", "manager": "setting", "setting": "SIM_VALUE"},
            {"key": "SIM_VALUE", "manager": "env", "source": "CH25_PASSWORD"},
            {"key": "SIM_VALUE", "manager": "env", "source": "CH25_USER"},
            {"key": "SIM_VALUE", "manager": "env", "source": "MINIO_ROOT_PASSWORD"},
            {
                "key": "SIM_VALUE",
                "manager": "env",
                "source": "SQL_WORKBENCH_PRIMARY_CH_PASSWORD",
            },
        ],
    )
    def test_secret_env_ref_cannot_source_a_denied_name(self, monkeypatch, ref):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities.hosted_runner import (
            _resolve_voice_secret_env,
        )

        for attr in ("key", "source", "setting"):
            if ref.get(attr):
                monkeypatch.setenv(ref[attr], "synthetic-denied-value")
        job = {"metadata": {"secret_env": [ref]}}

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(_resolve_voice_secret_env(job))

        assert excinfo.value.type == "secret_env_source_refused"
        assert excinfo.value.non_retryable
        message = str(excinfo.value)
        assert "synthetic-denied-value" not in message
        if ref.get("source") == "AGENTCC_ADMIN_TOKEN_PREVIOUS":
            assert f"source {ref['source']!r} names a backend-only" in message

    def test_denied_source_is_refused_before_any_credential_resolves(self, monkeypatch):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr

        resolved_refs: list = []

        def _record(credential_ref, cache, **kwargs):
            resolved_refs.append(credential_ref)
            return "value"

        monkeypatch.setattr(hr, "_resolve_provider_credential", _record)
        job = {
            "metadata": {
                "secret_env": [
                    {
                        "key": "VAPI_API_KEY",
                        "manager": "provider_credentials",
                        "credential_id": str(uuid.uuid4()),
                        "field": "api_key",
                    },
                    {"key": "SIM_VALUE", "manager": "env", "source": "PG_PASSWORD"},
                ]
            }
        }

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr._resolve_voice_secret_env(job))

        assert excinfo.value.type == "secret_env_source_refused"
        assert resolved_refs == []

    def test_denied_secret_env_source_leaves_no_partial_state(
        self, monkeypatch, tmp_path
    ):
        from temporalio.exceptions import ApplicationError

        monkeypatch.setenv("INTERNAL_API_SECRET", "synthetic-denied-value")
        job = _chat_job({})
        job["metadata"]["secret_env"] = [
            {"key": "SIM_VALUE", "manager": "env", "source": "INTERNAL_API_SECRET"}
        ]
        exec_calls: list = []
        state = _watch_run_state(monkeypatch, tmp_path)

        with pytest.raises(ApplicationError) as excinfo:
            _run_chat_job(monkeypatch, state.runs, job, exec_calls)

        assert excinfo.value.type == "secret_env_source_refused"
        assert excinfo.value.non_retryable
        _assert_no_partial_state(state, exec_calls)

    def test_denied_secret_env_source_on_sip_job_takes_no_did_lease(
        self, monkeypatch, tmp_path
    ):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr
        from simulate.temporal.types.hosted_runner import RunHostedJobInput

        lease_calls: list = []
        release_calls: list = []
        exec_calls: list = []

        async def _acquire(job_id, run_seconds):
            lease_calls.append(job_id)
            return {"slot_id": "slot-x"}

        async def _release(slot):
            release_calls.append(slot)

        async def _fake_exec(*args, **kwargs):
            exec_calls.append(args)
            return _FakeProc([])

        monkeypatch.setenv("INTERNAL_API_SECRET", "synthetic-denied-value")
        state = _watch_run_state(monkeypatch, tmp_path)
        monkeypatch.setenv("ALK_RUNNER_RUN_ROOT", str(state.runs))
        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
        monkeypatch.setattr(hr, "_release_did_slot", _release)
        job = {
            "mode": "voice_sip",
            "metadata": {
                "secret_env": [
                    {
                        "key": "SIM_VALUE",
                        "manager": "env",
                        "source": "INTERNAL_API_SECRET",
                    }
                ]
            },
        }
        inp = RunHostedJobInput(
            job_id="job-x",
            run_id="run-x",
            mode="voice_sip",
            job_json=json.dumps(job),
            run_seconds=900,
        )

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr.run_hosted_sdk_job(inp))

        assert excinfo.value.type == "secret_env_source_refused"
        assert excinfo.value.non_retryable
        assert lease_calls == []
        assert release_calls == []
        _assert_no_partial_state(state, exec_calls)

    @pytest.mark.parametrize("setting_name", _UNLISTED_SETTING_NAMES)
    def test_unlisted_setting_ref_is_refused_before_the_child_starts(
        self, monkeypatch, tmp_path, setting_name
    ):
        from temporalio.exceptions import ApplicationError

        job = _chat_job({})
        job["metadata"]["secret_env"] = [
            {"key": "SIM_VALUE", "manager": "setting", "setting": setting_name}
        ]
        exec_calls: list = []
        state = _watch_run_state(monkeypatch, tmp_path)

        with pytest.raises(ApplicationError) as excinfo:
            _run_chat_job(monkeypatch, state.runs, job, exec_calls)

        assert excinfo.value.type == "secret_env_source_refused"
        assert excinfo.value.non_retryable
        _assert_no_partial_state(state, exec_calls)

    @pytest.mark.parametrize("setting_name", _UNLISTED_SETTING_NAMES)
    def test_unlisted_setting_ref_is_never_read(self, monkeypatch, setting_name):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr

        read_names: list[str] = []

        class _RecordingSettings:
            def __getattr__(self, name):
                read_names.append(name)
                return {"USER": "synthetic-user", "PASSWORD": "synthetic-value"}

        monkeypatch.setattr(hr, "settings", _RecordingSettings())
        job = {
            "metadata": {
                "secret_env": [
                    {"key": "SIM_VALUE", "manager": "setting", "setting": setting_name}
                ]
            }
        }

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr._resolve_voice_secret_env(job))

        assert excinfo.value.type == "secret_env_source_refused"
        assert excinfo.value.non_retryable
        assert "synthetic-value" not in str(excinfo.value)
        assert read_names == []

    @pytest.mark.parametrize("setting_name", _UNLISTED_SETTING_NAMES)
    def test_customer_key_setting_ref_is_never_read(self, monkeypatch, setting_name):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr

        read_names: list[str] = []

        class _RecordingSettings:
            def __getattr__(self, name):
                read_names.append(name)
                return {"USER": "synthetic-user", "PASSWORD": "synthetic-value"}

        monkeypatch.setattr(hr, "settings", _RecordingSettings())
        job = {
            "metadata": {
                "secret_env": [
                    {
                        "key": "RETELL_API_KEY",
                        "manager": "setting",
                        "setting": setting_name,
                    }
                ]
            }
        }

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr._resolve_voice_secret_env(job))

        assert excinfo.value.type == "provider_credentials_missing"
        assert excinfo.value.non_retryable
        assert "synthetic-value" not in str(excinfo.value)
        assert read_names == []

    def test_listed_setting_ref_still_resolves(self, monkeypatch, settings):
        import asyncio

        from simulate.temporal.activities.hosted_runner import (
            _resolve_voice_secret_env,
        )

        settings.LIVEKIT_API_KEY = "synthetic-setting-value"
        monkeypatch.delenv("LIVEKIT_API_KEY", raising=False)
        job = {
            "metadata": {
                "secret_env": [
                    {
                        "key": "LIVEKIT_API_KEY",
                        "manager": "setting",
                        "setting": "LIVEKIT_API_KEY",
                    }
                ]
            }
        }

        resolved = asyncio.run(_resolve_voice_secret_env(job))

        assert resolved == {"LIVEKIT_API_KEY": "synthetic-setting-value"}

    def test_listed_setting_with_non_string_value_is_refused(
        self, monkeypatch, settings
    ):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities.hosted_runner import (
            _resolve_voice_secret_env,
        )

        settings.LIVEKIT_API_SECRET = {"nested": "synthetic-value"}
        monkeypatch.setenv("LIVEKIT_API_SECRET", "synthetic-env-value")
        job = {
            "metadata": {
                "secret_env": [
                    {
                        "key": "LIVEKIT_API_SECRET",
                        "manager": "setting",
                        "setting": "LIVEKIT_API_SECRET",
                    }
                ]
            }
        }

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(_resolve_voice_secret_env(job))

        assert excinfo.value.type == "secret_env_source_refused"
        assert excinfo.value.non_retryable
        assert "synthetic-value" not in str(excinfo.value)
        assert "synthetic-env-value" not in str(excinfo.value)

    def test_passthrough_allowlist_literal(self):
        from simulate.temporal.activities import hosted_runner as hr

        assert hr._SECRET_ENV_PASSTHROUGH_NAMES == frozenset(
            {"LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"}
        )

    @pytest.mark.parametrize(("ref", "source_name"), _UNLISTED_PASSTHROUGH_REFS)
    def test_unlisted_passthrough_source_is_refused_and_never_read(
        self, monkeypatch, ref, source_name
    ):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr

        # Fill the provider-key cache before the worker env is replaced.
        hr._customer_provider_env_keys()
        read_names: list[str] = []
        monkeypatch.setattr(
            hr.os,
            "environ",
            _RecordingEnviron({source_name: "synthetic-value"}, read_names),
        )
        job = {"metadata": {"secret_env": [ref]}}

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr._resolve_voice_secret_env(job))

        assert excinfo.value.type == "secret_env_source_refused"
        assert excinfo.value.non_retryable
        assert "synthetic-value" not in str(excinfo.value)
        assert source_name not in read_names

    @pytest.mark.parametrize(
        "source_name",
        [
            "AWS_SECRET_ACCESS_KEY",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "DATABASE_URL",
            "SOME_UNLISTED_NAME",
        ],
    )
    def test_unlisted_passthrough_source_is_refused_before_the_child_starts(
        self, monkeypatch, tmp_path, source_name
    ):
        from temporalio.exceptions import ApplicationError

        monkeypatch.setenv(source_name, "synthetic-value")
        job = _chat_job({})
        job["metadata"]["secret_env"] = [
            {"key": "SIM_VALUE", "manager": "env", "source": source_name}
        ]
        exec_calls: list = []
        state = _watch_run_state(monkeypatch, tmp_path)

        with pytest.raises(ApplicationError) as excinfo:
            _run_chat_job(monkeypatch, state.runs, job, exec_calls)

        assert excinfo.value.type == "secret_env_source_refused"
        assert excinfo.value.non_retryable
        assert "synthetic-value" not in str(excinfo.value)
        _assert_no_partial_state(state, exec_calls)

    def test_customer_key_passthrough_with_unlisted_source_keeps_its_rule(
        self, monkeypatch
    ):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr

        hr._customer_provider_env_keys()
        read_names: list[str] = []
        monkeypatch.setattr(
            hr.os,
            "environ",
            _RecordingEnviron({"AWS_SECRET_ACCESS_KEY": "synthetic-value"}, read_names),
        )
        job = {
            "metadata": {
                "secret_env": [
                    {
                        "key": "RETELL_API_KEY",
                        "manager": "env",
                        "source": "AWS_SECRET_ACCESS_KEY",
                    }
                ]
            }
        }

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr._resolve_voice_secret_env(job))

        assert excinfo.value.type == "provider_credentials_missing"
        assert excinfo.value.non_retryable
        assert "synthetic-value" not in str(excinfo.value)
        assert "AWS_SECRET_ACCESS_KEY" not in read_names

    @pytest.mark.parametrize(
        "ref",
        [
            {"key": "LIVEKIT_API_KEY", "manager": "env", "source": "LIVEKIT_API_KEY"},
            {
                "key": "LIVEKIT_API_SECRET",
                "manager": "env",
                "source": "LIVEKIT_API_SECRET",
            },
            {"key": "LIVEKIT_API_SECRET", "manager": "env"},
        ],
    )
    def test_listed_passthrough_source_still_resolves(self, monkeypatch, ref):
        import asyncio

        from simulate.temporal.activities.hosted_runner import (
            _resolve_voice_secret_env,
        )

        monkeypatch.setenv("LIVEKIT_API_KEY", "synthetic-lk-key")
        monkeypatch.setenv("LIVEKIT_API_SECRET", "synthetic-lk-secret")
        expected = {
            "LIVEKIT_API_KEY": "synthetic-lk-key",
            "LIVEKIT_API_SECRET": "synthetic-lk-secret",
        }[ref["key"]]
        job = {"metadata": {"secret_env": [ref]}}

        resolved = asyncio.run(_resolve_voice_secret_env(job))

        assert resolved == {ref["key"]: expected}

    def test_simulator_google_overlay_sets_child_names(self, monkeypatch):
        from simulate.temporal.activities.hosted_runner import _child_environment

        _clear_simulator_google_env(monkeypatch)
        monkeypatch.setenv(
            "HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS", "/tmp/test-sa.json"
        )
        monkeypatch.setenv("HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT", "test-project")

        child_env = _child_environment(_chat_job({}))

        assert child_env["GOOGLE_APPLICATION_CREDENTIALS"] == "/tmp/test-sa.json"
        assert child_env["GOOGLE_CLOUD_PROJECT"] == "test-project"
        assert "GOOGLE_CLOUD_LOCATION" not in child_env
        assert "GOOGLE_GENAI_USE_VERTEXAI" not in child_env
        for name in _SIMULATOR_GOOGLE_SOURCE_NAMES:
            assert name not in child_env

    def test_simulator_google_overlay_sets_location_and_vertex_switch(
        self, monkeypatch
    ):
        from simulate.temporal.activities.hosted_runner import _child_environment

        _clear_simulator_google_env(monkeypatch)
        monkeypatch.setenv("HOSTED_SIMULATOR_GOOGLE_CLOUD_LOCATION", "test-location")
        monkeypatch.setenv("HOSTED_SIMULATOR_GOOGLE_GENAI_USE_VERTEXAI", "true")

        child_env = _child_environment(_chat_job({}))

        assert child_env["GOOGLE_CLOUD_LOCATION"] == "test-location"
        assert child_env["GOOGLE_GENAI_USE_VERTEXAI"] == "true"
        assert "GOOGLE_APPLICATION_CREDENTIALS" not in child_env
        assert "GOOGLE_CLOUD_PROJECT" not in child_env

    def test_simulator_google_credentials_path_is_made_absolute(self, monkeypatch):
        import os

        from simulate.temporal.activities.hosted_runner import _child_environment

        _clear_simulator_google_env(monkeypatch)
        monkeypatch.setenv(
            "HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS", "test-dir/test-sa.json"
        )

        child_env = _child_environment(_chat_job({}))

        value = child_env["GOOGLE_APPLICATION_CREDENTIALS"]
        assert os.path.isabs(value)
        assert value == os.path.abspath("test-dir/test-sa.json")

    def test_worker_google_values_are_not_a_fallback(self, monkeypatch):
        from simulate.temporal.activities.hosted_runner import _child_environment

        _clear_simulator_google_env(monkeypatch)
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/worker-sa.json")
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "worker-project")
        monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "worker-location")
        monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")

        child_env = _child_environment(_chat_job({}))

        for name in _SIMULATOR_GOOGLE_CHILD_NAMES:
            assert name not in child_env

    def test_simulator_google_values_win_over_worker_values(self, monkeypatch):
        from simulate.temporal.activities.hosted_runner import _child_environment

        _clear_simulator_google_env(monkeypatch)
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/worker-sa.json")
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "worker-project")
        monkeypatch.setenv(
            "HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS", "/tmp/test-sa.json"
        )
        monkeypatch.setenv("HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT", "test-project")

        child_env = _child_environment(_chat_job({}))

        assert child_env["GOOGLE_APPLICATION_CREDENTIALS"] == "/tmp/test-sa.json"
        assert child_env["GOOGLE_CLOUD_PROJECT"] == "test-project"

    def test_empty_simulator_google_value_sets_nothing(self, monkeypatch):
        from simulate.temporal.activities.hosted_runner import _child_environment

        _clear_simulator_google_env(monkeypatch)
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/worker-sa.json")
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "worker-project")
        for name in _SIMULATOR_GOOGLE_SOURCE_NAMES:
            monkeypatch.setenv(name, "")

        child_env = _child_environment(_chat_job({}))

        for name in (*_SIMULATOR_GOOGLE_CHILD_NAMES, *_SIMULATOR_GOOGLE_SOURCE_NAMES):
            assert name not in child_env

    def test_simulator_google_overlay_reaches_the_started_child(
        self, monkeypatch, tmp_path
    ):
        _clear_simulator_google_env(monkeypatch)
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/worker-sa.json")
        monkeypatch.setenv(
            "HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS", "/tmp/test-sa.json"
        )
        monkeypatch.setenv("HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT", "test-project")

        seen_env = _run_chat_job(monkeypatch, tmp_path, _chat_job({}))

        assert seen_env["GOOGLE_APPLICATION_CREDENTIALS"] == "/tmp/test-sa.json"
        assert seen_env["GOOGLE_CLOUD_PROJECT"] == "test-project"
        for name in _SIMULATOR_GOOGLE_SOURCE_NAMES:
            assert name not in seen_env

    def test_vertex_runner_child_gets_the_mapped_google_values(
        self, monkeypatch, tmp_path
    ):
        # A runner wired like docker-compose.distributed.yml's
        # worker-simulation-runner: its own GOOGLE_* values plus the
        # HOSTED_SIMULATOR_* names, and a Vertex simulator.
        _clear_simulator_google_env(monkeypatch)
        monkeypatch.setenv("SIMULATOR_LLM_PROVIDER", "vertex")
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/test/worker-sa.json")
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-worker-project")
        monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "test-worker-location")
        monkeypatch.setenv(
            "HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS",
            "/test/simulator-sa.json",
        )
        monkeypatch.setenv(
            "HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT", "test-simulator-project"
        )
        monkeypatch.setenv("HOSTED_SIMULATOR_GOOGLE_CLOUD_LOCATION", "global")
        monkeypatch.setenv("DATABASE_URL", "synthetic-database-value")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic-aws-value")
        monkeypatch.setenv("PG_PASSWORD", "synthetic-db-value")

        seen_env = _run_chat_job(monkeypatch, tmp_path, _chat_job({}))

        assert seen_env["GOOGLE_APPLICATION_CREDENTIALS"] == "/test/simulator-sa.json"
        assert seen_env["GOOGLE_CLOUD_PROJECT"] == "test-simulator-project"
        assert seen_env["GOOGLE_CLOUD_LOCATION"] == "global"
        for name in _SIMULATOR_GOOGLE_SOURCE_NAMES:
            assert name not in seen_env
        for name in ("DATABASE_URL", "AWS_SECRET_ACCESS_KEY", "PG_PASSWORD"):
            assert name not in seen_env
        for value in (
            "/test/worker-sa.json",
            "test-worker-project",
            "test-worker-location",
            "synthetic-database-value",
            "synthetic-aws-value",
            "synthetic-db-value",
        ):
            assert value not in seen_env.values()

    @pytest.mark.usefixtures("_reset_simulator_google_warning")
    def test_shared_google_credential_warns_once_by_name_only(
        self, monkeypatch, tmp_path
    ):
        import hashlib

        from structlog.testing import capture_logs

        from simulate.temporal.activities.hosted_runner import _child_environment

        _clear_simulator_google_env(monkeypatch)
        runner_file, simulator_file = _set_google_credential_files(
            monkeypatch,
            tmp_path,
            _SYNTHETIC_GOOGLE_CREDENTIAL,
            _SYNTHETIC_GOOGLE_CREDENTIAL,
        )
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", _SYNTHETIC_GOOGLE_PROJECT)
        monkeypatch.setenv(
            "HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT", _SYNTHETIC_GOOGLE_PROJECT
        )

        with capture_logs() as logs:
            _child_environment(_chat_job({}))
            _child_environment(_chat_job({}))

        entries = _shared_google_warnings(logs)
        assert len(entries) == 1
        entry = entries[0]
        assert set(entry) == {"event", "log_level", "shared_settings", "detail"}
        assert entry["log_level"] == "warning"
        assert entry["shared_settings"] == [
            "GOOGLE_APPLICATION_CREDENTIALS",
            "GOOGLE_CLOUD_PROJECT",
        ]
        assert "HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS" in entry["detail"]
        rendered = repr(logs)
        for value in (
            str(tmp_path),
            str(runner_file),
            str(simulator_file),
            runner_file.name,
            simulator_file.name,
            _SYNTHETIC_GOOGLE_CREDENTIAL.decode(),
            "synthetic-test-credential",
            hashlib.sha256(_SYNTHETIC_GOOGLE_CREDENTIAL).hexdigest(),
            _SYNTHETIC_GOOGLE_PROJECT,
        ):
            assert value not in rendered

    @pytest.mark.usefixtures("_reset_simulator_google_warning")
    def test_distinct_google_credential_does_not_warn(self, monkeypatch, tmp_path):
        from structlog.testing import capture_logs

        from simulate.temporal.activities.hosted_runner import _child_environment

        _clear_simulator_google_env(monkeypatch)
        _set_google_credential_files(
            monkeypatch,
            tmp_path,
            _SYNTHETIC_GOOGLE_CREDENTIAL,
            b'{"type": "synthetic-simulator-credential"}',
        )
        # Equal projects alone are not sharing: the credential files differ.
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", _SYNTHETIC_GOOGLE_PROJECT)
        monkeypatch.setenv(
            "HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT", _SYNTHETIC_GOOGLE_PROJECT
        )

        with capture_logs() as logs:
            _child_environment(_chat_job({}))

        assert _shared_google_warnings(logs) == []

    @pytest.mark.usefixtures("_reset_simulator_google_warning")
    def test_unset_simulator_google_names_do_not_warn(self, monkeypatch, tmp_path):
        from structlog.testing import capture_logs

        from simulate.temporal.activities.hosted_runner import _child_environment

        _clear_simulator_google_env(monkeypatch)
        runner_file = tmp_path / "runner-sa.json"
        runner_file.write_bytes(_SYNTHETIC_GOOGLE_CREDENTIAL)
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(runner_file))
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", _SYNTHETIC_GOOGLE_PROJECT)

        with capture_logs() as logs:
            _child_environment(_chat_job({}))

        assert _shared_google_warnings(logs) == []

    @pytest.mark.usefixtures("_reset_simulator_google_warning")
    def test_empty_google_credential_files_do_not_warn(self, monkeypatch, tmp_path):
        # Compose mounts /dev/null for both when no Google credential is set:
        # two empty files are no credential, so nothing is shared.
        from structlog.testing import capture_logs

        from simulate.temporal.activities.hosted_runner import _child_environment

        _clear_simulator_google_env(monkeypatch)
        _set_google_credential_files(monkeypatch, tmp_path, b"", b"")

        with capture_logs() as logs:
            _child_environment(_chat_job({}))

        assert _shared_google_warnings(logs) == []

    def test_caller_barge_in_rate_of_zero_reaches_the_child(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("HARNESS_CALLER_BARGE_IN_RATE", "0")
        monkeypatch.setenv("INTERNAL_API_SECRET", "synthetic-internal-value")
        monkeypatch.setenv("DATABASE_URL", "synthetic-database-value")
        monkeypatch.setenv("HARNESS_ACTOR_WORLD", "synthetic-world-value")

        seen_env = _run_chat_job(monkeypatch, tmp_path, _chat_job({}))

        assert seen_env["HARNESS_CALLER_BARGE_IN_RATE"] == "0"
        for name in ("INTERNAL_API_SECRET", "DATABASE_URL", "HARNESS_ACTOR_WORLD"):
            assert name not in seen_env

    def test_target_ref_without_job_organization_is_refused(self, monkeypatch):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities import hosted_runner as hr

        resolved_refs: list = []

        def _record(credential_ref, cache, **kwargs):
            resolved_refs.append(credential_ref)
            return "value"

        monkeypatch.setattr(hr, "_resolve_provider_credential", _record)
        ref = {
            "key": "ALK_RUNNER_TARGET_API_KEY",
            "manager": "provider_credentials",
            "credential_id": str(uuid.uuid4()),
            "field": "api_key",
            "purpose": "api_key",
        }

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(hr._resolve_target_secret_env(_chat_job({"api_key": ref})))

        assert excinfo.value.type == "target_credential_scope_refused"
        assert excinfo.value.non_retryable
        assert resolved_refs == []


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestHostedChatTargetKeyResolution:
    def _credentials(self, organization, workspace, api_key):
        from simulate.models.agent_definition import ProviderCredentials

        agent = AgentDefinition.objects.create(
            agent_name="chat target",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="d",
            organization=organization,
            workspace=workspace,
            # The endpoint the target is built for; the key is only sent there.
            websocket_url=_CHAT_TARGET_URL,
        )
        return ProviderCredentials.objects.create(
            agent_definition=agent,
            provider_type="vapi",
            api_key=api_key,
            server_url=_CHAT_TARGET_URL,
        )

    def test_child_gets_exactly_the_customer_key(
        self, organization, workspace, monkeypatch, tmp_path
    ):
        creds = self._credentials(organization, workspace, "customer-chat-value")
        monkeypatch.setenv("ALK_RUNNER_TARGET_API_KEY", "worker-target-value")
        target = _build_http_target(monkeypatch, creds)
        assert target["secret_refs"]["api_key"]["credential_id"] == str(creds.id)
        job = _chat_job(target["secret_refs"])
        job["metadata"]["organization_id"] = str(organization.id)

        seen_env = _run_chat_job(monkeypatch, tmp_path, job)

        assert seen_env["ALK_RUNNER_TARGET_API_KEY"] == "customer-chat-value"

    def test_missing_credential_row_fails_without_worker_value(self, monkeypatch):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities.hosted_runner import (
            _resolve_target_secret_env,
        )

        monkeypatch.setenv("ALK_RUNNER_TARGET_API_KEY", "worker-target-value")
        ref = {
            "key": "ALK_RUNNER_TARGET_API_KEY",
            "manager": "provider_credentials",
            "credential_id": str(uuid.uuid4()),
            "field": "api_key",
            "purpose": "api_key",
        }
        job = _chat_job({"api_key": ref})
        job["metadata"]["organization_id"] = str(uuid.uuid4())

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(_resolve_target_secret_env(job))

        assert excinfo.value.type == "provider_credentials_missing"
        assert excinfo.value.non_retryable

    def test_credential_of_another_organization_is_refused(
        self, organization, workspace, monkeypatch, tmp_path
    ):
        from temporalio.exceptions import ApplicationError

        from simulate.models.agent_definition import ProviderCredentials

        creds = self._credentials(organization, workspace, "customer-chat-value")
        target = _build_http_target(monkeypatch, creds)
        job = _chat_job(target["secret_refs"])
        job["metadata"]["organization_id"] = str(uuid.uuid4())
        exec_calls: list = []
        state = _watch_run_state(monkeypatch, tmp_path)

        with (
            patch.object(ProviderCredentials, "get_api_key", autospec=True) as decrypt,
            pytest.raises(ApplicationError) as excinfo,
        ):
            _run_chat_job(monkeypatch, state.runs, job, exec_calls)

        assert excinfo.value.type == "target_credential_scope_refused"
        assert excinfo.value.non_retryable
        assert "customer-chat-value" not in str(excinfo.value)
        assert str(organization.id) not in str(excinfo.value)
        decrypt.assert_not_called()
        _assert_no_partial_state(state, exec_calls)

    def test_credential_without_an_owner_is_refused(self, organization):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.models.agent_definition import ProviderCredentials
        from simulate.temporal.activities.hosted_runner import (
            _resolve_target_secret_env,
        )

        creds = ProviderCredentials.objects.create(
            provider_type="vapi",
            api_key="customer-chat-value",
            server_url=_CHAT_TARGET_URL,
        )
        ref = {
            "key": "ALK_RUNNER_TARGET_API_KEY",
            "manager": "provider_credentials",
            "credential_id": str(creds.id),
            "field": "api_key",
            "purpose": "api_key",
        }
        job = _chat_job({"api_key": ref})
        job["metadata"]["organization_id"] = str(organization.id)

        with pytest.raises(ApplicationError) as excinfo:
            asyncio.run(_resolve_target_secret_env(job))

        assert excinfo.value.type == "target_credential_scope_refused"
        assert excinfo.value.non_retryable


# ---------------------------------------------------------------------------
# CSAT task — write path + idempotency (regression: registration + guard bug)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestAlkVoiceCsatScoring:
    """The dedicated CSAT task must write conversation_metrics_data['csat_score']
    even when the eval path already set overall_score, and must be idempotent on
    its own output — not on overall_score."""

    def _completed_voice_call(self, auth_client, run_test):
        _, call_ids = _start_and_batch(auth_client, run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        call.status = CallExecution.CallStatus.COMPLETED
        # A recording_url routes scoring through _score_from_recording so the
        # patched _run_agent_csat is exercised.
        call.recording_url = "https://example.com/rec.wav"
        call.save(update_fields=["status", "recording_url"])
        return call

    def test_writes_csat_when_eval_already_set_overall_score(
        self, auth_client, run_test
    ):
        from simulate.tasks import alk_sim

        call = self._completed_voice_call(auth_client, run_test)
        # Eval path won the race and wrote overall_score; csat_score still absent.
        call.overall_score = 3.0
        call.conversation_metrics_data = {"foo": "bar"}
        call.save(update_fields=["overall_score", "conversation_metrics_data"])

        with (
            patch("simulate.tasks.alk_sim.close_old_connections"),
            patch.object(alk_sim, "_run_agent_csat", return_value=8.0),
        ):
            alk_sim.calculate_alk_voice_csat_score._original_func(str(call.id))

        call.refresh_from_db()
        assert call.conversation_metrics_data["csat_score"] == 8.0
        assert call.call_metadata["csat_status"] == "completed"
        # eval-derived overall_score must not be clobbered
        assert call.overall_score == 3.0

    def test_scores_the_recording_at_an_address_a_server_can_fetch(
        self, auth_client, run_test
    ):
        """An unreachable URL is sniffed as text, so the judge scores a link, not the call."""
        from simulate.tasks import alk_sim

        call = self._completed_voice_call(auth_client, run_test)

        with (
            patch("simulate.tasks.alk_sim.close_old_connections"),
            patch.object(
                alk_sim,
                "server_reachable_url",
                return_value="http://minio:9000/rec.wav",
            ),
            patch.object(alk_sim, "_run_agent_csat", return_value=8.0) as scorer,
        ):
            alk_sim.calculate_alk_voice_csat_score._original_func(str(call.id))

        scorer.assert_called_once_with("http://minio:9000/rec.wav")

    def test_idempotent_on_existing_csat_score(self, auth_client, run_test):
        from simulate.tasks import alk_sim

        call = self._completed_voice_call(auth_client, run_test)
        call.conversation_metrics_data = {"csat_score": 6.0}
        call.save(update_fields=["conversation_metrics_data"])

        with (
            patch("simulate.tasks.alk_sim.close_old_connections"),
            patch.object(alk_sim, "_run_agent_csat", return_value=9.0) as scorer,
        ):
            alk_sim.calculate_alk_voice_csat_score._original_func(str(call.id))

        scorer.assert_not_called()
        call.refresh_from_db()
        assert call.conversation_metrics_data["csat_score"] == 6.0
        assert call.call_metadata["csat_status"] == "completed"

    def test_seeds_overall_score_when_unset(self, auth_client, run_test):
        from simulate.tasks import alk_sim

        call = self._completed_voice_call(auth_client, run_test)
        assert call.overall_score is None

        with (
            patch("simulate.tasks.alk_sim.close_old_connections"),
            patch.object(alk_sim, "_run_agent_csat", return_value=7.0),
        ):
            alk_sim.calculate_alk_voice_csat_score._original_func(str(call.id))

        call.refresh_from_db()
        assert call.conversation_metrics_data["csat_score"] == 7.0
        assert call.overall_score == 7.0
        assert call.call_metadata["csat_status"] == "completed"

    def test_failed_scorer_is_durable_and_retryable(self, auth_client, run_test):
        from simulate.tasks import alk_sim

        call = self._completed_voice_call(auth_client, run_test)
        with (
            patch("simulate.tasks.alk_sim.close_old_connections"),
            patch.object(alk_sim, "_run_agent_csat", return_value=None),
            pytest.raises(RuntimeError, match="returned no result"),
        ):
            alk_sim.calculate_alk_voice_csat_score._original_func(str(call.id))

        call.refresh_from_db()
        assert call.call_metadata["csat_status"] == "failed"
        assert "returned no result" in call.call_metadata["csat_error"]
        assert not (call.conversation_metrics_data or {}).get("csat_score")

    def test_csat_no_evidence_is_skipped(self, auth_client, run_test):
        """A call with neither a recording nor a transcript has nothing to
        score: CSAT is skipped with that reason, the scorer never runs, and the
        run settles."""
        from structlog.testing import capture_logs

        from simulate.services.scoring_status import REASON_CSAT_NO_EVIDENCE
        from simulate.tasks import alk_sim

        call = self._completed_voice_call(auth_client, run_test)
        call.recording_url = None
        call.call_metadata = {
            **(call.call_metadata or {}),
            "eval_started": True,
            "eval_completed": True,
            "csat_status": "pending",
        }
        call.save(update_fields=["recording_url", "call_metadata"])
        SimTestExecution.objects.filter(id=call.test_execution_id).update(
            status=SimTestExecution.ExecutionStatus.EVALUATING
        )

        with (
            patch("simulate.tasks.alk_sim.close_old_connections"),
            patch.object(alk_sim, "_run_agent_csat") as scorer,
            capture_logs() as logs,
        ):
            alk_sim.calculate_alk_voice_csat_score._original_func(str(call.id))

        scorer.assert_not_called()
        call.refresh_from_db()
        assert call.call_metadata["csat_status"] == "skipped"
        assert call.call_metadata["csat_error"] == REASON_CSAT_NO_EVIDENCE
        execution = SimTestExecution.objects.get(id=call.test_execution_id)
        assert execution.status == SimTestExecution.ExecutionStatus.COMPLETED
        events = [line["event"] for line in logs]
        assert events.count("alk_csat_skipped_no_evidence") == 1

    def test_csat_skips_a_call_that_is_not_completed(self, auth_client, run_test):
        from simulate.services.scoring_status import REASON_CSAT_NOT_CONNECTED
        from simulate.tasks import alk_sim

        call = self._completed_voice_call(auth_client, run_test)
        call.status = CallExecution.CallStatus.FAILED
        call.save(update_fields=["status"])
        assert call.recording_url

        with (
            patch("simulate.tasks.alk_sim.close_old_connections"),
            patch.object(alk_sim, "_run_agent_csat", return_value=5.0) as scorer,
        ):
            alk_sim.calculate_alk_voice_csat_score._original_func(str(call.id))

        scorer.assert_not_called()
        call.refresh_from_db()
        assert call.call_metadata["csat_status"] == "skipped"
        assert call.call_metadata["csat_error"] == REASON_CSAT_NOT_CONNECTED
        assert "csat_score" not in (call.conversation_metrics_data or {})
        assert call.overall_score is None

    def test_text_call_falls_back_to_call_transcript(self, auth_client, run_test):
        from simulate.tasks import alk_sim

        call = self._completed_voice_call(auth_client, run_test)
        call.simulation_call_type = CallExecution.SimulationCallType.TEXT
        call.recording_url = None
        call.save(update_fields=["simulation_call_type", "recording_url"])
        CallTranscript.objects.create(
            call_execution=call,
            speaker_role=CallTranscript.SpeakerRole.USER,
            content="Thanks, that resolved my issue.",
            start_time_ms=0,
            end_time_ms=1000,
        )

        with (
            patch("simulate.tasks.alk_sim.close_old_connections"),
            patch.object(alk_sim, "_run_agent_csat", return_value=9.0) as scorer,
        ):
            alk_sim.calculate_alk_voice_csat_score._original_func(str(call.id))

        scorer.assert_called_once_with("Customer: Thanks, that resolved my issue.")
        call.refresh_from_db()
        assert call.conversation_metrics_data["csat_score"] == 9.0
        assert call.overall_score == 9.0


def test_alk_sim_task_module_registered_for_worker():
    """The CSAT activity must be import-registered at worker startup, else
    apply_async dispatches to an activity no worker has registered and it never
    runs (csat_dispatched=True, csat_score=None, silent)."""
    from tfc.temporal.common.registry import TEMPORAL_ACTIVITY_MODULES

    assert "simulate.tasks.alk_sim" in TEMPORAL_ACTIVITY_MODULES


class TestHostedRunnerProviderSupport:
    """Bland targets are unsupported by the released SDK and route native."""

    def test_bland_provider_unsupported(self):
        from simulate.services.hosted_runner import hosted_runner_supports

        assert not hosted_runner_supports(
            SimpleNamespace(provider="bland", credentials_legacy=None)
        )

    def test_supported_providers(self):
        from simulate.services.hosted_runner import hosted_runner_supports

        for prov in ("vapi", "retell", "livekit"):
            assert hosted_runner_supports(
                SimpleNamespace(provider=prov, credentials_legacy=None)
            )

    def test_declared_bland_rejects_regardless_of_credentials_legacy(self):
        # Credentials are not consulted (they can never name Bland — every
        # other provider is coerced to vapi), so a stale credentials_legacy
        # must not rescue a bland column.
        from simulate.services.hosted_runner import hosted_runner_supports

        creds = SimpleNamespace(provider_type="vapi")
        assert not hosted_runner_supports(
            SimpleNamespace(provider="bland", credentials_legacy=creds)
        )

    def test_supported_column_ignores_credentials_legacy(self):
        # A supported column passes regardless of credentials_legacy, since
        # the rail no longer reads it.
        from simulate.services.hosted_runner import hosted_runner_supports

        creds = SimpleNamespace(provider_type="retell")
        assert hosted_runner_supports(
            SimpleNamespace(provider="vapi", credentials_legacy=creds)
        )

    def test_snapshot_missing_provider_key_falls_back_to_stale_bland_column(self):
        # exclude_none drops "provider" from a snapshot cut while the column
        # was null; the rail must still reject on the column, not read the
        # missing key as "unset" and let the run through.
        from simulate.services.hosted_runner import hosted_runner_supports

        agent = SimpleNamespace(provider="bland", credentials_legacy=None)
        version = SimpleNamespace(
            configuration_snapshot={},
            credentials=SimpleNamespace(provider_type="vapi"),
        )
        assert not hosted_runner_supports(agent, version)

    def test_credentials_rewrite_cannot_mask_a_stale_bland_column(self):
        # sync_provider_credentials rewrites the pinned version's own
        # credentials row (and can touch its snapshot) without touching the
        # column; the rail must still reject on the column.
        from simulate.services.hosted_runner import hosted_runner_supports

        agent = SimpleNamespace(provider="bland", credentials_legacy=None)
        version = SimpleNamespace(
            configuration_snapshot={"provider": "vapi"},
            credentials=SimpleNamespace(provider_type="vapi"),
        )
        assert not hosted_runner_supports(agent, version)

    def test_hosted_runner_supports_agrees_across_both_rails(self):
        from simulate.services.hosted_runner import hosted_runner_supports

        agent = SimpleNamespace(provider="retell", credentials_legacy=None)
        version = SimpleNamespace(configuration_snapshot={"provider": "retell"})
        assert hosted_runner_supports(agent, version)

    def test_hosted_runner_build_error_is_non_retryable(self):
        # A deterministic build failure (bad job shape) must fail once, not be
        # retried three times with backoff.
        from simulate.temporal.retry_policies import DB_RETRY_POLICY

        assert "HostedRunnerBuildError" in DB_RETRY_POLICY.non_retryable_error_types

    def test_none_agent_definition(self):
        from simulate.services.hosted_runner import hosted_runner_supports

        assert not hosted_runner_supports(None)

    def test_customer_provider_env_keys_track_profile_table(self):
        # Pin the derivation to the profile table so the two can
        # never silently drift apart even if the derivation is later inlined
        # for import reasons. A new provider profile with an api_key_env
        # automatically joins this set with no hand-maintained edit required.
        from simulate.services.hosted_runner import _PROVIDER_PROFILES
        from simulate.temporal.activities.hosted_runner import (
            _customer_provider_env_keys,
        )

        assert _customer_provider_env_keys() == {
            p["api_key_env"] for p in _PROVIDER_PROFILES.values() if p["api_key_env"]
        }


@pytest.mark.integration
@pytest.mark.django_db
class TestHostedRerunDispatch:
    """A hosted execution's call_and_eval rerun must re-dispatch through the
    simulation runner (reusing the TestExecution id), not the native
    CallExecutionWorkflow that fails with an empty provider phone number."""

    def test_dispatch_hosted_rerun_reuses_execution(self, run_test):
        from simulate.views.run_test import _dispatch_hosted_rerun

        scenario_ids = [
            str(sid) for sid in run_test.scenarios.values_list("id", flat=True)
        ]
        te = SimTestExecution.objects.create(
            run_test=run_test,
            status=SimTestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            scenario_ids=scenario_ids,
            simulator_agent=run_test.simulator_agent,
        )

        with patch(
            "simulate.temporal.client.start_simulation_runner_workflow",
            return_value="wf-hosted-1",
        ) as dispatch:
            workflow_id = _dispatch_hosted_rerun(te)

        assert workflow_id == "wf-hosted-1"
        _, kwargs = dispatch.call_args
        assert kwargs["test_execution_id"] == str(te.id)
        assert kwargs["run_test_id"] == str(run_test.id)
        assert kwargs["scenario_ids"] == scenario_ids
        assert kwargs["simulator_id"] == str(run_test.simulator_agent_id)
        # The dispatch hands over no call by itself: the calls it reruns were
        # handed over when they were reset, and the execution is left as it is.
        te.refresh_from_db()
        assert "result_sink" not in (te.execution_metadata or {})


def test_dataset_language_none_single_multi():
    """Regression: multi-language datasets must map to Deepgram 'multi', not None
    (None → English STT → non-English cases silence-fail)."""
    from simulate.models import AgentDefinition
    from simulate.services.hosted_runner import _dataset_language

    code_by_label = {
        label.lower(): code for code, label in AgentDefinition.LanguageChoices.choices
    }
    single_label = next(iter(AgentDefinition.LanguageChoices.labels))

    assert _dataset_language([]) is None
    assert _dataset_language([{"persona": {}}]) is None
    assert (
        _dataset_language([{"persona": {"language": single_label}}])
        == code_by_label[single_label.lower()]
    )
    labels = list(AgentDefinition.LanguageChoices.labels)[:2]
    mixed = [{"persona": {"language": labels[0]}}, {"persona": {"language": labels[1]}}]
    assert _dataset_language(mixed) == "multi"


# NOTE: the two tests below were previously nested inside
# test_dataset_language_none_single_multi (an indentation slip that predates
# this branch) and so were never collected by pytest — dedented to module
# level so the coverage they claim actually runs.
def test_target_speaks_first_toggle_overrides_direction():
    """The explicit target_speaks_first toggle wins over the inbound/outbound
    heuristic; None falls back to it; Retell stays pinned regardless."""
    from simulate.services.hosted_runner import _voice_params

    # True → wait for the target (agent_first) even for an inbound target
    # that the heuristic would have opened simulator_first.
    assert (
        _voice_params("webrtc", inbound=True, target_speaks_first=True)[
            "conversation_direction"
        ]
        == "agent_first"
    )
    # False → the simulator opens even for an outbound target.
    assert (
        _voice_params("webrtc", inbound=False, target_speaks_first=False)[
            "conversation_direction"
        ]
        == "simulator_first"
    )
    # None → unchanged heuristic (inbound → simulator_first).
    assert (
        _voice_params("webrtc", inbound=True, target_speaks_first=None)[
            "conversation_direction"
        ]
        == "simulator_first"
    )
    # Retell cannot greet first in the SDK → clamped even when the toggle
    # asks for agent_first.
    assert (
        _voice_params("retell_webcall", inbound=False, target_speaks_first=True)[
            "conversation_direction"
        ]
        == "simulator_first"
    )


def test_resolve_target_speaks_first_precedence():
    """Snapshot wins over the column; strings coerce. Once the pinned version
    has a snapshot dict, it alone decides — same whole-dict precedence as
    ``_agent_field`` (see ``_resolve_agent_inbound``): a key it lacks means
    "unset" (``None`` — auto), the column is NOT consulted; only a version with
    no snapshot dict at all falls back to the column."""
    from types import SimpleNamespace

    from simulate.services.hosted_runner import _resolve_target_speaks_first

    agent_true = SimpleNamespace(target_speaks_first=True)
    agent_none = SimpleNamespace(target_speaks_first=None)

    # Snapshot overrides the column.
    version = SimpleNamespace(configuration_snapshot={"target_speaks_first": False})
    assert _resolve_target_speaks_first(version, agent_true) is False

    # String "false" must not be truthy.
    version = SimpleNamespace(configuration_snapshot={"target_speaks_first": "false"})
    assert _resolve_target_speaks_first(version, agent_true) is False
    version = SimpleNamespace(configuration_snapshot={"target_speaks_first": "true"})
    assert _resolve_target_speaks_first(version, agent_none) is True

    # Missing in snapshot → None (auto); the column is NOT consulted once the
    # snapshot is a dict (a versioned run must not see a later column edit).
    version = SimpleNamespace(configuration_snapshot={})
    assert _resolve_target_speaks_first(version, agent_true) is None

    # Absent everywhere → None (auto: derive from inbound/outbound).
    assert _resolve_target_speaks_first(None, agent_none) is None
    assert _resolve_target_speaks_first(None, SimpleNamespace()) is None


class TestAgentFieldsReadFromVersionSnapshot:
    """The version's configuration_snapshot is the source of truth for the
    hosted builder; AgentDefinition columns mirror only the latest save and are
    being retired. A run pinned to an older version must see that version."""

    @staticmethod
    def _agent(contact_number="", provider="retell", assistant_id="agent_1"):
        from types import SimpleNamespace

        return SimpleNamespace(
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            agent_name="Def Name",
            description="def prompt",
            contact_number=contact_number,
            provider=provider,
            assistant_id=assistant_id,
            credentials_legacy=None,
            latest_version=None,
        )

    @staticmethod
    def _version(**snapshot):
        from types import SimpleNamespace

        return SimpleNamespace(configuration_snapshot=snapshot, credentials=None)

    def test_snapshot_contact_number_decides_phone_mode(self):
        from simulate.services.hosted_runner import resolve_runner_mode

        # Definition says "no phone", the pinned version says phone → phone.
        agent = self._agent(contact_number="")
        assert (
            resolve_runner_mode(agent, self._version(contact_number="+15551234567"))
            == "voice_sip"
        )
        # Definition says phone, the pinned version says none → web. The stale
        # column must not turn a web-call version into a leased-DID run.
        agent = self._agent(contact_number="+15551234567")
        assert (
            resolve_runner_mode(agent, self._version(contact_number=""))
            == "voice_webrtc"
        )

    def test_snapshot_without_the_key_means_unset(self):
        from simulate.services.hosted_runner import _target_uses_phone

        agent = self._agent(contact_number="+15551234567")
        assert _target_uses_phone(agent, self._version(inbound=False)) is False

    def test_non_dict_snapshot_falls_back_to_definition_column(self):
        """A snapshot that is neither a dict nor None must not be read as
        authoritative — only a dict snapshot is; anything else falls back to
        the definition column."""
        from simulate.services.hosted_runner import _agent_field

        agent = self._agent(assistant_id="def_agent")
        version = SimpleNamespace(configuration_snapshot=["not", "a", "dict"])
        assert (
            _agent_field(agent, version, "assistant_id", agent.assistant_id)
            == "def_agent"
        )

    def test_whitespace_only_contact_number_is_not_a_phone_target(self):
        """A whitespace-only contact_number must resolve to no-phone, not a
        truthy non-empty string."""
        from simulate.services.hosted_runner import _target_uses_phone

        agent = self._agent(contact_number="   ")
        assert _target_uses_phone(agent, None) is False

    def test_versionless_agent_falls_back_to_definition(self):
        from simulate.services.hosted_runner import resolve_runner_mode

        agent = self._agent(contact_number="+15551234567")
        assert resolve_runner_mode(agent, None) == "voice_sip"
        agent = self._agent(contact_number="")
        assert resolve_runner_mode(agent, None) == "voice_webrtc"

    def test_latest_version_is_used_when_run_has_no_pinned_version(self):
        from simulate.services.hosted_runner import resolve_runner_mode

        agent = self._agent(contact_number="+15551234567")
        agent.latest_version = self._version(contact_number="")
        assert resolve_runner_mode(agent, None) == "voice_webrtc"

    def test_resolve_agent_version_prefers_active_over_latest(self):
        """_resolve_agent_version's own versionless fallback must match
        resolve_run_agent_version's last rung — one ladder for the module,
        not two that can silently disagree."""
        from simulate.services.hosted_runner import _agent_field

        agent = self._agent(assistant_id="def_agent")
        agent.active_version = self._version(assistant_id="active_agent")
        agent.latest_version = self._version(assistant_id="latest_agent")
        assert (
            _agent_field(agent, None, "assistant_id", agent.assistant_id)
            == "active_agent"
        )

    def test_hosted_runner_supports_rejects_bland_from_either_rail(self):
        # A safety rail, not a plain field read: unlike every other field, a
        # stale Bland column still blocks routing even when the pinned
        # snapshot names a supported provider, and vice versa.
        from simulate.services.hosted_runner import hosted_runner_supports

        agent = self._agent(provider="bland")
        assert hosted_runner_supports(agent, self._version(provider="retell")) is False
        agent = self._agent(provider="retell")
        assert hosted_runner_supports(agent, self._version(provider="bland")) is False

    def test_hosted_runner_supports_rejects_declared_bland_despite_vapi_credentials(
        self,
    ):
        from simulate.services.hosted_runner import hosted_runner_supports

        agent = self._agent(provider="retell")
        version = self._version(provider="bland")
        version.credentials = SimpleNamespace(provider_type="vapi")
        assert hosted_runner_supports(agent, version) is False

    def test_originator_from_number_and_prompt_come_from_snapshot(self):
        from simulate.services.hosted_runner import _voice_agent_definition

        agent = self._agent(contact_number="+15550000001", assistant_id="def_agent")
        version = self._version(
            contact_number="+15559999999",
            assistant_id="snap_agent",
            agent_name="Snap Name",
            description="snap prompt",
        )
        agent_def, _secret_env = _voice_agent_definition(
            agent, "retell", "sip_inbound", None, agent_version=version
        )
        transport = agent_def["transport"]
        assert transport["inbound_call_originator"] == "retell"
        assert transport["originator_from_number"] == "+15559999999"
        assert transport["originator_agent_id"] == "snap_agent"
        assert agent_def["name"] == "Snap Name"
        assert agent_def["system_prompt"] == "snap prompt"

    def test_web_target_id_comes_from_snapshot(self):
        from simulate.services.hosted_runner import _voice_agent_definition

        agent = self._agent(contact_number="", assistant_id="def_agent")
        version = self._version(contact_number="", assistant_id="snap_agent")
        agent_def, _ = _voice_agent_definition(
            agent, "retell", "retell_webcall", None, agent_version=version
        )
        assert agent_def["target"]["agent_id"] == "snap_agent"

    def test_agent_type_read_from_snapshot_for_mode(self):
        """resolve_runner_mode must read agent_type via _agent_field, not
        the bare AgentDefinition column, the same "pinned version wins" rule
        as every other field the builder reads."""
        from simulate.services.hosted_runner import resolve_runner_mode

        # Definition says TEXT, the pinned version says VOICE + phone -> sip.
        agent = self._agent(contact_number="+15551234567")
        agent.agent_type = AgentDefinition.AgentTypeChoices.TEXT
        version = self._version(
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+15551234567",
        )
        assert resolve_runner_mode(agent, version) == "voice_sip"

        # Definition says VOICE, the pinned version says TEXT -> chat.
        agent = self._agent(contact_number="+15551234567")
        version = self._version(agent_type=AgentDefinition.AgentTypeChoices.TEXT)
        assert resolve_runner_mode(agent, version) == "chat"

    def test_agent_field_for_run_agrees_with_resolve_runner_mode(self):
        """The view-side helper (agent_field_for_run) must read agent_type
        the same way resolve_runner_mode does for the same run, or the view's
        eligibility gate could disagree with the builder's mode."""
        from types import SimpleNamespace

        from simulate.services.hosted_runner import agent_field_for_run

        agent = self._agent(contact_number="+15551234567")
        agent.agent_type = AgentDefinition.AgentTypeChoices.TEXT
        version = self._version(agent_type=AgentDefinition.AgentTypeChoices.VOICE)
        run_test = SimpleNamespace(agent_definition=agent, agent_version=version)
        assert (
            agent_field_for_run(run_test, "agent_type", agent.agent_type)
            == AgentDefinition.AgentTypeChoices.VOICE
        )

    def test_agent_field_for_run_uses_the_passed_test_execution(self):
        """agent_field_for_run must actually feed its test_execution keyword
        into the ladder, not just accept and ignore it — otherwise a caller
        passing an execution pin (a rerun, say) silently falls back to
        run_test.agent_version / latest_version instead."""
        from types import SimpleNamespace

        from simulate.services.hosted_runner import agent_field_for_run

        agent = self._agent()
        agent.agent_type = AgentDefinition.AgentTypeChoices.VOICE
        agent.latest_version = self._version(
            agent_type=AgentDefinition.AgentTypeChoices.VOICE
        )
        run_test = SimpleNamespace(agent_definition=agent, agent_version=None)
        test_execution = SimpleNamespace(
            agent_version=self._version(
                agent_type=AgentDefinition.AgentTypeChoices.TEXT
            )
        )
        assert (
            agent_field_for_run(
                run_test, "agent_type", agent.agent_type, test_execution=test_execution
            )
            == AgentDefinition.AgentTypeChoices.TEXT
        )

    def test_agent_version_override_is_read_verbatim_not_the_ladder(self):
        """The agent_version= override must win even though run_test itself
        is pinned to a different (VOICE) snapshot — a caller with an
        already-resolved version to check (e.g. a pending PATCH) must not be
        silently overridden by the ladder."""
        from types import SimpleNamespace

        from simulate.services.hosted_runner import agent_field_for_run

        agent = self._agent()
        voice_pin = self._version(agent_type=AgentDefinition.AgentTypeChoices.VOICE)
        text_override = self._version(agent_type=AgentDefinition.AgentTypeChoices.TEXT)
        run_test = SimpleNamespace(agent_definition=agent, agent_version=voice_pin)
        assert (
            agent_field_for_run(
                run_test, "agent_type", agent.agent_type, agent_version=text_override
            )
            == AgentDefinition.AgentTypeChoices.TEXT
        )

    def test_agent_version_none_still_resolves_the_definition_ladder(self):
        """An explicit agent_version=None skips the run/execution rungs, but
        _agent_field still resolves the definition's own active_version —
        not a bypass straight to the column."""
        from types import SimpleNamespace

        from simulate.services.hosted_runner import agent_field_for_run

        agent = self._agent()
        agent.agent_type = AgentDefinition.AgentTypeChoices.TEXT
        agent.active_version = self._version(
            agent_type=AgentDefinition.AgentTypeChoices.VOICE
        )
        pinned = self._version(agent_type=AgentDefinition.AgentTypeChoices.TEXT)
        run_test = SimpleNamespace(agent_definition=agent, agent_version=pinned)
        assert (
            agent_field_for_run(
                run_test, "agent_type", agent.agent_type, agent_version=None
            )
            == AgentDefinition.AgentTypeChoices.VOICE
        )

    def test_voice_provider_reads_provider_from_snapshot(self):
        """_voice_provider's own snapshot read (the credentials arm is already
        covered by test_hosted_runner_supports_reads_provider_from_snapshot and
        TestHostedRunnerProviderSupport). Reverting _voice_provider to the
        definition column must fail this."""
        from simulate.services.hosted_runner import _voice_provider

        agent = self._agent(provider="vapi")
        version = self._version(provider="retell")
        assert _voice_provider(agent, None, version) == "retell"

    def test_resolve_run_agent_version_ladder(self):
        """run_test.agent_version wins, then test_execution.agent_version
        (the native path backfills this), then the definition's
        latest_version — the one ladder shared by the view and the builder."""
        from types import SimpleNamespace

        from simulate.services.hosted_runner import resolve_run_agent_version

        latest = self._version(contact_number="+15550000000")
        agent = self._agent()
        agent.latest_version = latest
        pinned = self._version(contact_number="+15551111111")
        backfilled = self._version(contact_number="+15552222222")

        run_test = SimpleNamespace(agent_version=pinned, agent_definition=agent)
        assert resolve_run_agent_version(run_test) is pinned
        assert (
            resolve_run_agent_version(
                run_test, SimpleNamespace(agent_version=backfilled)
            )
            is pinned
        )

        run_test_no_pin = SimpleNamespace(agent_version=None, agent_definition=agent)
        assert (
            resolve_run_agent_version(
                run_test_no_pin, SimpleNamespace(agent_version=backfilled)
            )
            is backfilled
        )
        assert resolve_run_agent_version(run_test_no_pin, None) is latest

    def test_resolve_run_agent_version_prefers_active_over_latest(self):
        """The last rung must match every other version-resolving call site
        in the app (active_version or latest_version), not latest_version
        alone — otherwise an unpinned run can pick a different version (and
        credentials row) than the rest of the platform treats as current."""
        from types import SimpleNamespace

        from simulate.services.hosted_runner import resolve_run_agent_version

        active = self._version(contact_number="+15550000001")
        latest = self._version(contact_number="+15550000002")
        agent = self._agent()
        agent.active_version = active
        agent.latest_version = latest

        run_test_no_pin = SimpleNamespace(agent_version=None, agent_definition=agent)
        assert resolve_run_agent_version(run_test_no_pin, None) is active

    def test_unpinned_full_build_prefers_resolved_version_credentials_over_legacy(
        self,
    ):
        """An unpinned run now resolves active/latest before reading
        credentials, so the version's own credentials row wins over the
        definition-level legacy one — a deliberate repair (the version-scoped
        row is what the platform's credential-editing endpoints write)."""
        from types import SimpleNamespace

        from simulate.services.hosted_runner import (
            _voice_credentials,
            resolve_run_agent_version,
        )

        version_creds = SimpleNamespace(provider_type="retell")
        version = self._version()
        version.credentials = version_creds
        agent = self._agent()
        agent.latest_version = version
        agent.credentials_legacy = SimpleNamespace(provider_type="vapi")

        run_test = SimpleNamespace(agent_version=None, agent_definition=agent)
        resolved = resolve_run_agent_version(run_test, None)
        assert _voice_credentials(agent, resolved) is version_creds

    def test_view_mode_and_builder_transport_agree_when_pin_is_backfilled(self):
        """When run_test.agent_version is None but the execution's pin was
        backfilled (the native path does this before a hosted rerun), the
        shared resolve_run_agent_version ladder must give the view
        (resolve_runner_mode) and the builder (_voice_transport_kind) the same
        version — otherwise the mode/transport mismatch guard at
        _build_voice_job raises HostedRunnerBuildError."""
        from simulate.services.hosted_runner import (
            _voice_transport_kind,
            resolve_run_agent_version,
            resolve_runner_mode,
        )

        agent = self._agent(contact_number="")
        backfilled = self._version(contact_number="+15551234567")
        run_test = SimpleNamespace(agent_version=None, agent_definition=agent)
        test_execution = SimpleNamespace(agent_version=backfilled)

        resolved = resolve_run_agent_version(run_test, test_execution)
        mode = resolve_runner_mode(agent, resolved)
        transport = _voice_transport_kind(
            agent, "retell", inbound=False, agent_version=resolved
        )
        assert mode == "voice_sip"
        assert transport == "sip_inbound"


@pytest.mark.django_db
class TestViewGatesReadVersionSnapshot:
    """The DB-free suites above stand in AgentDefinition/AgentVersion with
    SimpleNamespace; these use real ORM instances (a real configuration_snapshot
    JSONField round-trip) to prove each request-time gate still reads the
    pinned version, not a column edited after the pin, the same way the
    builder does for the same run/execution. Most tests pin ``run_test``
    directly, so the ladder's active_version/latest_version querying
    properties are exercised only where a test leaves the run unpinned."""

    @staticmethod
    def _pinned_voice_agent(organization, workspace, *, provider="retell", phone=""):
        """Column says TEXT; the pinned version's snapshot, captured while the
        column still said VOICE, says VOICE — mirrors an agent_type edit that
        reached the column after a version was already pinned."""
        agent = AgentDefinition.objects.create(
            agent_name="Gate Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number=phone,
            inbound=True,
            description="gate agent",
            provider=provider,
            assistant_id="gate_asst",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        version = agent.create_version(
            description="pinned", commit_message="v1", status="active"
        )
        agent.agent_type = AgentDefinition.AgentTypeChoices.TEXT
        agent.save(update_fields=["agent_type"])
        return agent, version

    def test_hosted_runner_eligible_reads_snapshot_not_column(
        self, organization, workspace
    ):
        import simulate.views.run_test as run_test_module
        from simulate.views.run_test import RunTestExecutionView

        agent, version = self._pinned_voice_agent(organization, workspace)
        run_test = RunTest.objects.create(
            name="Gate RT",
            agent_definition=agent,
            agent_version=version,
            organization=organization,
            workspace=workspace,
        )
        # Pin the flag instead of relying on its process default: a TEXT
        # classification would short-circuit True regardless of the flag, so
        # False here can only come from a genuine VOICE read of the snapshot.
        with patch.object(
            run_test_module.app_settings, "HOSTED_RUNNER_VOICE_ENABLED", False
        ):
            assert RunTestExecutionView()._hosted_runner_eligible(run_test) is False

    def test_hosted_runner_eligible_routes_voice_when_enabled(
        self, organization, workspace
    ):
        import simulate.views.run_test as run_test_module
        from simulate.views.run_test import RunTestExecutionView

        agent, version = self._pinned_voice_agent(organization, workspace)
        run_test = RunTest.objects.create(
            name="Gate RT",
            agent_definition=agent,
            agent_version=version,
            organization=organization,
            workspace=workspace,
        )
        with patch.object(
            run_test_module.app_settings, "HOSTED_RUNNER_VOICE_ENABLED", True
        ):
            assert RunTestExecutionView()._hosted_runner_eligible(run_test) is True

    def test_hosted_execution_eligible_reads_snapshot_not_column(
        self, organization, workspace
    ):
        import simulate.views.run_test as run_test_module
        from simulate.views.run_test import _hosted_execution_eligible

        agent, version = self._pinned_voice_agent(organization, workspace)
        run_test = RunTest.objects.create(
            name="Gate RT",
            agent_definition=agent,
            agent_version=version,
            organization=organization,
            workspace=workspace,
        )
        test_execution = SimTestExecution.objects.create(run_test=run_test)
        with patch.object(
            run_test_module.app_settings, "HOSTED_RUNNER_VOICE_ENABLED", False
        ):
            assert _hosted_execution_eligible(run_test, test_execution) is False

    def test_hosted_execution_eligible_routes_voice_when_enabled(
        self, organization, workspace
    ):
        import simulate.views.run_test as run_test_module
        from simulate.views.run_test import _hosted_execution_eligible

        agent, version = self._pinned_voice_agent(organization, workspace)
        run_test = RunTest.objects.create(
            name="Gate RT",
            agent_definition=agent,
            agent_version=version,
            organization=organization,
            workspace=workspace,
        )
        test_execution = SimTestExecution.objects.create(run_test=run_test)
        with patch.object(
            run_test_module.app_settings, "HOSTED_RUNNER_VOICE_ENABLED", True
        ):
            assert _hosted_execution_eligible(run_test, test_execution) is True

    def test_hosted_runner_mode_reads_snapshot_not_column(
        self, organization, workspace
    ):
        from simulate.views.run_test import RunTestExecutionView

        agent, version = self._pinned_voice_agent(
            organization, workspace, phone="+15551234567"
        )
        run_test = RunTest.objects.create(
            name="Gate RT",
            agent_definition=agent,
            agent_version=version,
            organization=organization,
            workspace=workspace,
        )
        # A TEXT read would resolve "chat"; the pinned snapshot's VOICE +
        # phone must resolve voice_sip instead.
        assert RunTestExecutionView()._hosted_runner_mode(run_test) == "voice_sip"

    def test_components_patch_gate_reads_snapshot_not_column(
        self, auth_client, organization, workspace
    ):
        # A TEXT read of the stale column would return 200 (no check run);
        # only a VOICE read of the pinned snapshot 400s on the missing key.
        agent, version = self._pinned_voice_agent(organization, workspace)
        run_test = RunTest.objects.create(
            name="Gate RT",
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
        )
        response = auth_client.patch(
            f"/simulate/run-tests/{run_test.id}/components/",
            {"version": str(version.id), "enable_tool_evaluation": True},
            format="json",
        )
        assert response.status_code == 400
        assert response.json()["result"]["error_code"] == (
            "API_KEY_AND_ASSISTANT_ID_REQUIRED"
        )

    def test_create_run_test_view_gate_reads_snapshot_not_column(
        self, auth_client, organization, workspace, scenario
    ):
        # A TEXT read of the stale column would skip the entitlement gate
        # and 201; only a VOICE read of the version about to be pinned
        # reaches check_feature and 403s, before any RunTest row exists.
        from ee.usage.schemas.events import CheckResult

        agent, version = self._pinned_voice_agent(organization, workspace)
        with (
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
            patch("tfc.ee_gates.voice_sim_oss_gate_response", return_value=None),
            patch(
                "ee.usage.services.entitlements.Entitlements.check_feature"
            ) as mock_check,
        ):
            mock_check.return_value = CheckResult(
                allowed=False,
                reason="Voice simulation requires PAYG plan",
                error_code="ENTITLEMENT_DENIED",
            )
            response = auth_client.post(
                "/simulate/run-tests/create/",
                {
                    "name": "Gate Create RT",
                    "agent_definition_id": str(agent.id),
                    "agent_version": str(version.id),
                    "scenario_ids": [str(scenario.id)],
                },
                format="json",
            )
        assert response.status_code == 403
        mock_check.assert_called_once_with(str(organization.id), "has_voice_sim")

    def _other_agent_version(self, organization, workspace):
        """A version belonging to a DIFFERENT same-org agent."""
        other = AgentDefinition.objects.create(
            agent_name="Other Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=False,
            description="other agent",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        return other.create_version(
            description="foreign", commit_message="v1", status="active"
        )

    def test_create_run_test_rejects_cross_agent_version(
        self, auth_client, organization, workspace, scenario
    ):
        # Issue 1: pairing a voice definition with another same-org agent's
        # version must be refused before any RunTest row exists — otherwise the
        # foreign snapshot answers the voice gate and the run reads its
        # snapshot/credentials.
        voice_agent, _ = self._pinned_voice_agent(organization, workspace)
        foreign_version = self._other_agent_version(organization, workspace)
        before = RunTest.objects.count()
        response = auth_client.post(
            "/simulate/run-tests/create/",
            {
                "name": "Cross Agent RT",
                "agent_definition_id": str(voice_agent.id),
                "agent_version": str(foreign_version.id),
                "scenario_ids": [str(scenario.id)],
            },
            format="json",
        )
        assert response.status_code == 404
        assert RunTest.objects.count() == before

    def test_components_patch_rejects_cross_agent_version(
        self, auth_client, organization, workspace
    ):
        # Issue 1: the same constraint on the components-update version lookup.
        voice_agent, _ = self._pinned_voice_agent(organization, workspace)
        run_test = RunTest.objects.create(
            name="Cross Agent Patch RT",
            agent_definition=voice_agent,
            organization=organization,
            workspace=workspace,
        )
        foreign_version = self._other_agent_version(organization, workspace)
        response = auth_client.patch(
            f"/simulate/run-tests/{run_test.id}/components/",
            {"version": str(foreign_version.id)},
            format="json",
        )
        assert response.status_code == 404
        run_test.refresh_from_db()
        assert run_test.agent_version_id is None

    def test_bulk_rerun_routes_each_execution_by_its_own_pinned_version(
        self, auth_client, organization, workspace, scenario
    ):
        """Two executions of the same unpinned run_test, pinned to different
        versions whose OWN declared provider differs (one Bland/unsupported,
        one Retell/supported) — the bulk rerun must dispatch each through the
        runner its own pin resolves to, not one decision for the whole batch."""
        import simulate.views.run_test as run_test_module

        agent = AgentDefinition.objects.create(
            agent_name="Bulk Rerun Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="",
            inbound=True,
            description="bulk rerun agent",
            provider="bland",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        unsupported_version = agent.create_version(
            description="unsupported provider",
            commit_message="v-bland",
            status="active",
        )
        agent.provider = "retell"
        agent.save(update_fields=["provider"])
        supported_version = agent.create_version(
            description="supported provider", commit_message="v-retell", status="active"
        )

        run_test = RunTest.objects.create(
            name="Bulk Rerun RT",
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
        )
        run_test.scenarios.add(scenario)

        native_execution = SimTestExecution.objects.create(
            run_test=run_test,
            agent_definition=agent,
            agent_version=unsupported_version,
            status=SimTestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            scenario_ids=[str(scenario.id)],
        )
        hosted_execution = SimTestExecution.objects.create(
            run_test=run_test,
            agent_definition=agent,
            agent_version=supported_version,
            status=SimTestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            scenario_ids=[str(scenario.id)],
        )
        CallExecution.objects.create(
            test_execution=native_execution,
            scenario=scenario,
            phone_number="+1234567890",
            status=CallExecution.CallStatus.COMPLETED,
            service_provider_call_id="vapi-test-123",
            eval_outputs={"eval1": {"score": 0.9}},
            call_metadata={
                "base_prompt": "You are a test agent",
                "voice_settings": {"provider": "elevenlabs"},
                "call_direction": "inbound",
                "eval_started": True,
                "eval_completed": True,
            },
        )
        CallExecution.objects.create(
            test_execution=hosted_execution,
            scenario=scenario,
            phone_number="+1234567890",
            status=CallExecution.CallStatus.COMPLETED,
            service_provider_call_id="vapi-test-456",
            eval_outputs={"eval1": {"score": 0.7}},
            call_metadata={
                "base_prompt": "You are a test agent",
                "voice_settings": {"provider": "elevenlabs"},
                "call_direction": "inbound",
                "eval_started": True,
                "eval_completed": True,
            },
        )

        with (
            patch.object(
                run_test_module.app_settings, "HOSTED_RUNNER_VOICE_ENABLED", True
            ),
            patch.object(
                run_test_module, "_voice_sim_gate_response", return_value=None
            ),
            patch.object(
                run_test_module,
                "_dispatch_hosted_rerun",
                return_value="hosted-wf",
            ) as dispatch_hosted,
            patch(
                "simulate.temporal.client.rerun_call_executions",
                return_value={"merged": False, "workflow_id": "native-wf"},
            ) as dispatch_native,
        ):
            response = auth_client.post(
                f"/simulate/run-tests/{run_test.id}/rerun-test-executions/",
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [
                        str(native_execution.id),
                        str(hosted_execution.id),
                    ],
                },
                format="json",
            )

        assert response.status_code == 200
        dispatch_hosted.assert_called_once()
        assert dispatch_hosted.call_args[0][0].id == hosted_execution.id
        dispatch_native.assert_called_once()
        assert dispatch_native.call_args.kwargs["test_execution_id"] == str(
            native_execution.id
        )
        # A swallowed per-call error (missing agent_definition, say) would
        # still return 200 with a per-execution failure_count > 0 instead of
        # tripping dispatch_native/dispatch_hosted — assert it directly too.
        results_by_id = {r["test_execution_id"]: r for r in response.data["results"]}
        assert results_by_id[str(native_execution.id)]["failure_count"] == 0
        assert results_by_id[str(hosted_execution.id)]["failure_count"] == 0


# ---------------------------------------------------------------------------
# Unanswered calls receive no passing harness eval
# ---------------------------------------------------------------------------


def _customer_only_transcript():
    return [
        {
            "speaker_role": "user",
            "content": "Hello? Is anyone there?",
            "start_time_ms": 0,
            "end_time_ms": 3000,
        },
        {
            "speaker_role": "user",
            "content": "Hello?",
            "start_time_ms": 5000,
            "end_time_ms": 6000,
        },
    ]


def _answered_transcript():
    return _customer_only_transcript() + [
        {
            "speaker_role": "assistant",
            "content": "Sorry, I am here now. How can I help?",
            "start_time_ms": 7000,
            "end_time_ms": 10000,
        }
    ]


def _tool_calls_only_transcript():
    return [
        {
            "speaker_role": "user",
            "content": "Please transfer me to billing.",
            "start_time_ms": 0,
            "end_time_ms": 3000,
        },
        {
            "speaker_role": "tool_calls",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "transfer_call",
                    "arguments": {"department": "billing"},
                }
            ],
            "start_time_ms": 3500,
            "end_time_ms": 4000,
        },
    ]


def _ingest_with_harness_evals(auth_client, run_test, transcript, evaluations=None):
    _, call_ids = _start_and_batch(auth_client, run_test)
    resp = auth_client.patch(
        f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
        {
            "status": "completed",
            "transcript": transcript,
            "call_metadata": {
                "harness_evaluations": (
                    evaluations
                    if evaluations is not None
                    else [{"name": "ride_booked", "passed": True}]
                ),
            },
        },
        format="json",
    )
    assert resp.status_code == 200, resp.content
    return CallExecution.objects.get(id=call_ids[0])


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestSilentAgentHarnessEvals:
    @pytest.mark.parametrize("fixture_name", ["text_run_test", "run_test"])
    def test_customer_only_call_gets_a_skipped_eval_and_no_pass(
        self, auth_client, request, fixture_name
    ):
        from simulate.services.run_results_v3 import call_outcome
        from simulate.utils.processing_outcomes import (
            HARNESS_VERDICT_WITHHELD_KEY,
            SILENT_AGENT_SKIP_REASON,
        )

        call = _ingest_with_harness_evals(
            auth_client,
            request.getfixturevalue(fixture_name),
            _customer_only_transcript(),
        )

        (output,) = call.eval_outputs.values()
        assert output["status"] == "skipped"
        assert output["skipped"] is True
        assert output["output"] is None
        assert output["reason"] == SILENT_AGENT_SKIP_REASON
        assert output["name"] == "ride_booked"
        assert output["source"] == "harness"
        assert call.call_metadata["processing_skipped"] is True
        assert call.call_metadata["processing_skip_reason"] == SILENT_AGENT_SKIP_REASON
        assert call.call_metadata[HARNESS_VERDICT_WITHHELD_KEY] is True
        assert call_outcome(call, {}) == "inconclusive"

    @pytest.mark.parametrize("fixture_name", ["text_run_test", "run_test"])
    def test_customer_only_call_preserves_explicit_failing_harness_eval_and_worker_keys(
        self, auth_client, request, fixture_name
    ):
        from simulate.services.run_results_v3 import call_outcome
        from simulate.utils.processing_outcomes import SILENT_AGENT_SKIP_REASON

        call = _ingest_with_harness_evals(
            auth_client,
            request.getfixturevalue(fixture_name),
            _customer_only_transcript(),
            evaluations=[
                {
                    "name": "ride_booked",
                    "passed": True,
                    "kind": "checkpoint",
                    "subject": "worker:dispatch",
                },
                {
                    "name": "policy_breach",
                    "passed": False,
                    "reason": "Policy violated",
                },
            ],
        )

        by_name = {entry["name"]: entry for entry in call.eval_outputs.values()}
        assert by_name["ride_booked"]["status"] == "skipped"
        assert by_name["ride_booked"]["output"] is None
        assert by_name["ride_booked"]["reason"] == SILENT_AGENT_SKIP_REASON
        assert by_name["ride_booked"]["subject"] == "worker:dispatch"
        assert by_name["ride_booked"]["kind"] == "checkpoint"
        assert by_name["policy_breach"]["status"] == "completed"
        assert by_name["policy_breach"]["output"] == "Failed"
        assert call_outcome(call, {}) == "failed"

    def test_customer_only_call_preserves_failing_numeric_score_below_threshold(
        self, auth_client, text_run_test
    ):
        from simulate.utils.processing_outcomes import SILENT_AGENT_SKIP_REASON

        template = EvalTemplate.objects.create(
            name="alk-numeric-quality-check",
            organization=text_run_test.organization,
            workspace=text_run_test.workspace,
            owner="user",
            eval_type="llm",
            output_type_normalized="percentage",
            pass_threshold=0.7,
        )
        passing_template = EvalTemplate.objects.create(
            name="alk-numeric-passing-check",
            organization=text_run_test.organization,
            workspace=text_run_test.workspace,
            owner="user",
            eval_type="llm",
            output_type_normalized="percentage",
            pass_threshold=0.7,
        )
        call = _ingest_with_harness_evals(
            auth_client,
            text_run_test,
            _customer_only_transcript(),
            evaluations=[
                {
                    "name": "low_score",
                    "kind": "eval",
                    "score": 0.2,
                    "platform_template": template.name,
                },
                {
                    "name": "high_score",
                    "kind": "eval",
                    "score": 0.9,
                    "platform_template": passing_template.name,
                },
            ],
        )

        by_name = {entry["name"]: entry for entry in call.eval_outputs.values()}
        assert by_name["low_score"]["status"] == "completed"
        assert by_name["low_score"]["output"] == 0.2
        assert by_name["high_score"]["status"] == "skipped"
        assert by_name["high_score"]["output"] is None
        assert by_name["high_score"]["reason"] == SILENT_AGENT_SKIP_REASON
        assert by_name["high_score"]["platform_template"] == passing_template.name

    @pytest.mark.parametrize("fixture_name", ["text_run_test", "run_test"])
    def test_call_the_agent_answered_keeps_its_pass(
        self, auth_client, request, fixture_name
    ):
        from simulate.services.run_results_v3 import call_outcome

        call = _ingest_with_harness_evals(
            auth_client,
            request.getfixturevalue(fixture_name),
            _answered_transcript(),
        )

        (output,) = call.eval_outputs.values()
        assert output["output"] == "Passed"
        assert output["status"] == "completed"
        assert not call.call_metadata.get("processing_skipped")
        assert call_outcome(call, {}) == "passed"

    @pytest.mark.parametrize("fixture_name", ["text_run_test", "run_test"])
    def test_agent_that_only_acted_keeps_its_pass(
        self, auth_client, request, fixture_name
    ):
        from simulate.services.run_results_v3 import call_outcome

        call = _ingest_with_harness_evals(
            auth_client,
            request.getfixturevalue(fixture_name),
            _tool_calls_only_transcript(),
        )

        (output,) = call.eval_outputs.values()
        assert output["output"] == "Passed"
        assert output["status"] == "completed"
        assert not call.call_metadata.get("processing_skipped")
        assert not call.call_metadata.get("harness_verdict_withheld")
        assert call_outcome(call, {}) == "passed"

    def test_only_acted_chat_agent_turn_counts_as_an_agent_message(
        self, auth_client, text_run_test
    ):
        from simulate.services.test_executor import conversation_presence_signals

        call = _ingest_with_harness_evals(
            auth_client, text_run_test, _tool_calls_only_transcript()
        )

        _, has_agent_message, has_customer_message = conversation_presence_signals(call)
        assert (has_agent_message, has_customer_message) == (True, True)

    @pytest.mark.parametrize("kind", ["system", "tool_call_result"])
    def test_chat_system_or_tool_call_result_only_does_not_count_as_agent_message(
        self, auth_client, text_run_test, kind
    ):
        from simulate.services.run_results_v3 import call_outcome
        from simulate.services.test_executor import conversation_presence_signals

        transcript = [
            {
                "speaker_role": "user",
                "content": "Hello?",
                "start_time_ms": 0,
                "end_time_ms": 1000,
            },
            {
                "speaker_role": kind,
                "content": "System note or tool result payload",
                "start_time_ms": 1500,
                "end_time_ms": 2000,
            },
        ]
        call = _ingest_with_harness_evals(auth_client, text_run_test, transcript)

        _, has_agent_message, has_customer_message = conversation_presence_signals(call)
        assert (has_agent_message, has_customer_message) == (False, True)
        (output,) = call.eval_outputs.values()
        assert output["status"] == "skipped"
        assert call.call_metadata["harness_verdict_withheld"] is True
        assert call_outcome(call, {}) == "inconclusive"

    def test_unstructured_chat_messages_fall_back_to_messages_field(
        self, text_run_test
    ):
        from simulate.models.chat_message import ChatMessageModel
        from simulate.pydantic_schemas.chat import ChatRole
        from simulate.services.test_executor import conversation_presence_signals

        execution = SimTestExecution.objects.create(
            run_test=text_run_test, status=SimTestExecution.ExecutionStatus.COMPLETED
        )
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=text_run_test.scenarios.first(),
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            status=CallExecution.CallStatus.COMPLETED,
        )
        ChatMessageModel.objects.create(
            role=ChatRole.ASSISTANT,
            call_execution=call,
            messages=["Hello from legacy chat row"],
            content=[],
            session_id=f"legacy-{call.id}",
            organization=text_run_test.organization,
            workspace=text_run_test.workspace,
        )

        _, has_agent_message, _ = conversation_presence_signals(call)
        assert has_agent_message is True

    def test_call_with_no_transcript_at_all_gets_no_pass(
        self, auth_client, text_run_test
    ):
        from simulate.services.run_results_v3 import call_outcome

        call = _ingest_with_harness_evals(auth_client, text_run_test, [])

        (output,) = call.eval_outputs.values()
        assert output["status"] == "skipped"
        assert call.call_metadata["processing_skipped"] is True
        assert call_outcome(call, {}) == "inconclusive"

    def test_entries_from_other_sources_are_left_alone(self):
        from simulate.services.alk_simulate_ingestion import (
            _skip_harness_evals_without_agent,
        )

        native = {"name": "tone", "output": "Passed", "status": "completed"}
        call = SimpleNamespace(
            call_metadata={},
            eval_outputs={
                "native-id": native,
                "harness-id": {
                    "name": "ride_booked",
                    "output": "Passed",
                    "status": "completed",
                    "source": "harness",
                },
            },
        )
        with patch(
            "simulate.services.test_executor.conversation_presence_signals",
            return_value=(2, False, True),
        ):
            assert _skip_harness_evals_without_agent(call) is True
        assert call.eval_outputs["native-id"] == native
        assert call.eval_outputs["harness-id"]["status"] == "skipped"
        assert call.eval_outputs["harness-id"]["source"] == "harness"


def _agent_answers_later(call, *, voice):
    from simulate.services.alk_simulate_ingestion import _store_alk_chat_messages

    turn = {
        "speaker_role": "assistant",
        "content": "Sorry, I am here now. How can I help?",
        "start_time_ms": 7000,
        "end_time_ms": 10000,
    }
    if voice:
        CallTranscript.objects.create(
            call_execution=call,
            speaker_role="assistant",
            content=turn["content"],
            start_time_ms=turn["start_time_ms"],
            end_time_ms=turn["end_time_ms"],
        )
    else:
        _store_alk_chat_messages(call, [turn])


def _reapply_harness_verdicts(call):
    from simulate.services.alk_simulate_ingestion import (
        _apply_harness_evaluation_outputs,
        _skip_harness_evals_without_agent,
    )

    _apply_harness_evaluation_outputs(call)
    _skip_harness_evals_without_agent(call)
    call.save(update_fields=["eval_outputs", "call_metadata"])
    call.refresh_from_db()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestSilentAgentMarkFollowsTheTranscript:
    @pytest.mark.parametrize(
        ("fixture_name", "voice"), [("text_run_test", False), ("run_test", True)]
    )
    def test_a_later_agent_turn_restores_the_pass(
        self, auth_client, request, fixture_name, voice
    ):
        from simulate.services.run_results_v3 import call_outcome

        call = _ingest_with_harness_evals(
            auth_client,
            request.getfixturevalue(fixture_name),
            _customer_only_transcript(),
        )
        assert call.call_metadata["processing_skipped"] is True
        assert call_outcome(call, {}) == "inconclusive"

        _agent_answers_later(call, voice=voice)
        _reapply_harness_verdicts(call)

        (output,) = call.eval_outputs.values()
        assert output["output"] == "Passed"
        assert output["status"] == "completed"
        assert call.call_metadata["processing_skipped"] is False
        assert call.call_metadata["processing_skip_reason"] is None
        assert "harness_verdict_withheld" not in call.call_metadata
        assert call_outcome(call, {}) == "passed"

    def test_an_executor_skip_is_left_alone_when_the_agent_spoke(
        self, auth_client, text_run_test
    ):
        from simulate.utils.processing_outcomes import set_processing_skip_metadata

        call = _ingest_with_harness_evals(
            auth_client, text_run_test, _answered_transcript()
        )
        call.call_metadata = set_processing_skip_metadata(
            call.call_metadata, skipped=True, reason="Call too short to process."
        )
        call.save(update_fields=["call_metadata"])

        _reapply_harness_verdicts(call)

        assert call.call_metadata["processing_skipped"] is True
        assert call.call_metadata["processing_skip_reason"] == (
            "Call too short to process."
        )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestSilentAgentSkipsTheErrorLocalizer:
    @pytest.mark.parametrize("fixture_name", ["text_run_test", "run_test"])
    @pytest.mark.parametrize(
        ("transcript", "localized"),
        [(_customer_only_transcript, False), (_answered_transcript, True)],
    )
    @patch("model_hub.tasks.user_evaluation.trigger_error_localization_for_simulate")
    def test_localizer_runs_only_on_a_verdict_that_is_kept(
        self,
        trigger_localizer,
        auth_client,
        request,
        fixture_name,
        transcript,
        localized,
    ):
        run_test = request.getfixturevalue(fixture_name)
        template = EvalTemplate.objects.create(
            name=f"alk-platform-check-{fixture_name}",
            organization=run_test.organization,
            workspace=run_test.workspace,
            owner="user",
            eval_type="llm",
            output_type_normalized="pass_fail",
        )
        _, call_ids = _start_and_batch(auth_client, run_test)

        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {
                "status": "completed",
                "transcript": transcript(),
                "call_metadata": {
                    "harness_evaluations": [
                        {
                            "name": "response_wording",
                            "kind": "eval",
                            "passed": True,
                            "platform_template": template.name,
                        }
                    ]
                },
            },
            format="json",
        )

        assert resp.status_code == 200, resp.content
        call = CallExecution.objects.get(id=call_ids[0])
        (output,) = call.eval_outputs.values()
        assert (output["status"] == "completed") is localized
        assert trigger_localizer.called is localized


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestSilentTextRerunAndErroredAlkIngestion:
    @pytest.mark.parametrize("rerun_mode", ["single", "batched", "bulk"])
    def test_silent_text_rerun_clears_old_chat_messages_and_withholds_pass(
        self, auth_client, api_client, text_run_test, rerun_mode
    ):
        from simulate.models.chat_message import ChatMessageModel
        from simulate.models.test_execution import CallExecutionSnapshot
        from simulate.services.call_rerun import (
            clear_call_for_rerun,
            clear_calls_for_rerun,
        )
        from simulate.services.run_results_v3 import call_outcome
        from simulate.utils.processing_outcomes import (
            HARNESS_VERDICT_WITHHELD_KEY,
            SILENT_AGENT_SKIP_REASON,
        )
        from simulate.views.run_test import TestExecutionRerunView

        # Attempt 1: agent answered, so ChatMessageModel holds all 3 turns.
        call = _ingest_with_harness_evals(
            auth_client, text_run_test, _answered_transcript()
        )
        assert call_outcome(call, {}) == "passed"
        assert ChatMessageModel.objects.filter(call_execution=call).count() == len(
            _answered_transcript()
        )

        if rerun_mode == "single":
            clear_call_for_rerun(call, clear_metadata=False)
        elif rerun_mode == "batched":
            # The hosted rerun and resume paths reset their calls together.
            clear_calls_for_rerun([call], clear_metadata=False)
        else:
            view = TestExecutionRerunView()
            ok, failed = view._prepare_call_executions_for_rerun_bulk(
                CallExecution.objects.filter(id=call.id), "call_and_eval"
            )
            assert ok == [str(call.id)]
            assert failed == []

        # Old chat rows are snapshotted and removed before the rerun ingests.
        assert ChatMessageModel.objects.filter(call_execution=call).count() == 0
        snap = CallExecutionSnapshot.objects.filter(call_execution=call).latest(
            "snapshot_timestamp"
        )
        assert any(row.get("speaker_role") == "assistant" for row in snap.transcripts)

        # Attempt 2: agent never answers; harness still reports a pass.
        retry_payload = {
            "status": "completed",
            "transcript": _customer_only_transcript(),
            "call_metadata": {
                "harness_evaluations": [{"name": "ride_booked", "passed": True}],
            },
        }
        if rerun_mode in ("single", "batched"):
            resp = auth_client.patch(
                f"{ALK_BASE}/call-executions/{call.id}/result/",
                retry_payload,
                format="json",
            )
            assert resp.status_code == 200, resp.content
        else:
            from django.test import override_settings

            # Bulk rerun registers a platform CreateCallExecution, so the route
            # accepts the result under internal-service auth rather than SDK auth.
            api_client.credentials(HTTP_AUTHORIZATION="Bearer hosted-runner-secret")
            with override_settings(INTERNAL_API_SECRET="hosted-runner-secret"):
                resp = api_client.patch(
                    f"{ALK_BASE}/call-executions/{call.id}/result/",
                    retry_payload,
                    format="json",
                )
            assert resp.status_code == 200, resp.content
        call.refresh_from_db()

        (output,) = call.eval_outputs.values()
        assert output["status"] == "skipped"
        assert output["reason"] == SILENT_AGENT_SKIP_REASON
        assert call.call_metadata[HARNESS_VERDICT_WITHHELD_KEY] is True
        assert call.call_metadata["processing_skip_reason"] == SILENT_AGENT_SKIP_REASON
        assert call_outcome(call, {}) == "inconclusive"

    @pytest.mark.parametrize(
        ("payload_status", "seeded_meta"),
        [
            ("failed", {}),
            ("cancelled", {}),
            (
                "completed",
                {
                    "harness_outcome_status": "passed",
                    "hosted_harness_receipt": {
                        "status": "passed",
                        "call": {"turns": 4},
                    },
                },
            ),
        ],
    )
    def test_alk_errored_skipped_and_lost_transcript_calls_skip_silent_stamp(
        self, auth_client, text_run_test, payload_status, seeded_meta
    ):
        from simulate.utils.processing_outcomes import (
            HARNESS_VERDICT_WITHHELD_KEY,
            SILENT_AGENT_SKIP_REASON,
        )

        _, call_ids = _start_and_batch(auth_client, text_run_test)
        if seeded_meta:
            call = CallExecution.objects.get(id=call_ids[0])
            call.call_metadata = {**(call.call_metadata or {}), **seeded_meta}
            call.save(update_fields=["call_metadata"])
        resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {
                "status": payload_status,
                "transcript": [],
            },
            format="json",
        )
        assert resp.status_code == 200, resp.content
        call = CallExecution.objects.get(id=call_ids[0])
        assert not call.call_metadata.get(HARNESS_VERDICT_WITHHELD_KEY)
        assert (
            call.call_metadata.get("processing_skip_reason") != SILENT_AGENT_SKIP_REASON
        )

    def test_alk_followup_patch_keeps_silent_withhold_with_transcript(
        self, auth_client, api_client, text_run_test
    ):
        from django.test import override_settings

        from simulate.utils.processing_outcomes import (
            HARNESS_VERDICT_WITHHELD_KEY,
            SILENT_AGENT_SKIP_REASON,
        )

        _, call_ids = _start_and_batch(auth_client, text_run_test)
        call = CallExecution.objects.get(id=call_ids[0])
        call.call_metadata = {
            **(call.call_metadata or {}),
            "harness_outcome_status": "passed",
            "hosted_harness_receipt": {
                "status": "passed",
                "call": {"turns": 1},
            },
        }
        call.save(update_fields=["call_metadata"])

        first_resp = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
            {
                "status": "completed",
                "transcript": _customer_only_transcript(),
                "call_metadata": {
                    "harness_evaluations": [{"name": "ride_booked", "passed": True}],
                },
            },
            format="json",
        )
        assert first_resp.status_code == 200, first_resp.content
        call.refresh_from_db()
        assert call.transcript_available is True
        assert call.call_metadata.get(HARNESS_VERDICT_WITHHELD_KEY) is True
        assert (
            call.call_metadata.get("processing_skip_reason") == SILENT_AGENT_SKIP_REASON
        )

        # Follow-up patches on finished calls are accepted only from the trusted
        # internal runner, which must not drop the silent-agent withhold when a
        # customer-only transcript is already persisted.
        api_client.credentials(HTTP_AUTHORIZATION="Bearer hosted-runner-secret")
        with override_settings(INTERNAL_API_SECRET="hosted-runner-secret"):
            followup_resp = api_client.patch(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/result/",
                {
                    "status": "completed",
                    "transcript": [],
                },
                format="json",
            )
        assert followup_resp.status_code == 200, followup_resp.content
        call.refresh_from_db()
        assert call.call_metadata.get(HARNESS_VERDICT_WITHHELD_KEY) is True
        assert (
            call.call_metadata.get("processing_skip_reason") == SILENT_AGENT_SKIP_REASON
        )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_alk_ingested_voice_result_ignores_caller_cost_cents_and_spoofed_marker(
    auth_client, run_test, monkeypatch
):
    """ALK-ingested 30s voice results with caller-supplied costs (5000c = $50)
    and a spoofed system_engine_costs_verified marker must strip the marker and
    bill strictly at the 30s duration floor ($0.015 / 15,000 micros) across
    native_voice_call_provider_cost_usd, native_sim_usage, and _deduct_call_cost."""
    import sys
    import types
    from decimal import Decimal
    from types import SimpleNamespace

    from simulate.services import harness_usage, voice_billing

    # The start of a run checks the usage with the installed billing modules,
    # so it comes before the fakes, which hold only the prices.
    _, call_ids = _start_and_batch(auth_client, run_test)
    call_id = call_ids[0]

    retired_cat = SimpleNamespace(
        usage_rates={
            "rl_environment_model_usd": SimpleNamespace(
                plan_usd={}, usd=Decimal("1"), tiers=()
            )
        }
    )
    pv2_mod = types.ModuleType("ee.cloud.billing.pricing_v2")
    pv2_mod.load_catalog = lambda: retired_cat
    pv2_mod.V2_RETIRED_LEGACY_DIMENSIONS = frozenset({"voice_sim_minutes"})
    consumer_mod = types.ModuleType("ee.cloud.billing.consumer")
    consumer_mod.org_uses_v2_first = lambda _org_id: True
    billing_pkg = types.ModuleType("ee.cloud.billing")
    billing_pkg.pricing_v2 = pv2_mod
    billing_pkg.consumer = consumer_mod
    cloud_pkg = types.ModuleType("ee.cloud")
    cloud_pkg.billing = billing_pkg

    monkeypatch.setitem(sys.modules, "ee.cloud", cloud_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", billing_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_mod)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.consumer", consumer_mod)
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    # The plan limit needs the real billing package; this test is about costs.
    monkeypatch.setattr(
        harness_usage,
        "check_harness_action",
        lambda *_args, **_kwargs: {"allowed": True},
    )

    emitted = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    resp = auth_client.patch(
        f"{ALK_BASE}/call-executions/{call_id}/result/",
        {
            "status": "completed",
            "duration_seconds": 30,
            "transcript": _transcript_payload(),
            "costs": {
                "cost_cents": 5000,
                "stt_cost_cents": 1000,
                "llm_cost_cents": 2000,
                "tts_cost_cents": 2000,
            },
            "call_metadata": {
                voice_billing.SYSTEM_ENGINE_COSTS_METADATA_KEY: True,
                "system_engine_cost_micros": 50_000_000,
                "caller_note": "ok",
            },
        },
        format="json",
    )
    assert resp.status_code == 200, resp.content

    call = CallExecution.objects.get(id=call_id)
    assert call.cost_cents == 5000
    assert voice_billing.SYSTEM_ENGINE_COSTS_METADATA_KEY not in (
        call.call_metadata or {}
    )
    assert "system_engine_cost_micros" not in (call.call_metadata or {})
    assert (call.call_metadata or {}).get("caller_note") == "ok"
    assert voice_billing.has_verified_system_engine_costs(call.call_metadata) is False
    assert voice_billing.native_voice_call_provider_cost_usd(call) == Decimal(
        "0.015000"
    )

    usage = harness_usage.native_sim_usage(call.test_execution_id)
    assert usage["rl_environment_model_usd"] == Decimal("0.015000")

    model_events = [
        ev for ev in emitted if ev.event_type == "rl_environment_model_micros"
    ]
    assert len(model_events) == 1
    assert model_events[0].amount == 15_000


@pytest.mark.parametrize("field", ["start_time_ms", "end_time_ms"])
def test_a_transcript_time_past_the_column_limit_is_a_400(field):
    from simulate.serializers.alk_simulate_ingestion import (
        ALKSimulateTranscriptSegmentSerializer as Segment,
    )

    segment = {"speaker_role": CallTranscript.SpeakerRole.values[0], "content": "hi"}
    assert Segment(data={**segment, field: 10**17}).is_valid()
    oversized = Segment(data={**segment, field: 2**63})
    assert not oversized.is_valid()
    assert field in oversized.errors
