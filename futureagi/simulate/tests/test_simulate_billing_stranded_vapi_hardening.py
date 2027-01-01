"""Regression tests for simulate billing idempotency, stranded launch cleanup, and Vapi key scrubbing."""

from __future__ import annotations

import ast
import asyncio
import sys
import uuid
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pandas as pd
import pytest
from django.utils import timezone
from rest_framework import status
from temporalio.testing import ActivityEnvironment

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition, RunTest, TestExecution
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.branch_deviation_analyzer import BranchDeviationAnalyzer
from simulate.services.stranded_runs_sweep import (
    REASON_TEST_EXEC_NOT_SCHEDULED,
    REASON_TEST_EXEC_WORKER_LOST,
    sweep_stranded_test_executions,
)
from simulate.views.run_test import RunTestExecutionView
from tfc.temporal.simulate import activities
from tfc.temporal.simulate.types import (
    GenerateCasesForIntentInput,
    GenerateColumnDataInput,
    GenerateSyntheticDataInput,
    ProcessBranchesInput,
)


async def _run_activity(
    fn, activity_input, *, run_id: str, activity_id: str, attempt: int = 1
):
    env = ActivityEnvironment()
    env.info = replace(
        env.info,
        workflow_run_id=run_id,
        activity_id=activity_id,
        attempt=attempt,
    )
    return await env.run(fn, activity_input)


def _install_fake_usage_modules(monkeypatch):
    events: list[dict] = []
    modules = {
        "ee.usage.schemas.event_types": {
            "BillingEventType": SimpleNamespace(
                SYNTHETIC_DATA_GENERATION="synthetic_data_generation"
            ),
        },
        "ee.usage.schemas.events": {
            "UsageEvent": lambda **kwargs: kwargs,
        },
        "ee.usage.services.metering": {
            "check_usage": lambda *args, **kwargs: SimpleNamespace(
                allowed=True, reason=""
            ),
        },
        "ee.usage.services.config": {
            "BillingConfig": SimpleNamespace(
                get=lambda: SimpleNamespace(calculate_ai_credits=lambda amount: 2.5),
            ),
        },
        "ee.usage.services.emitter": {
            "emit": events.append,
        },
        "ee.usage.utils.event_properties": {
            "llm_usage_properties": lambda _obj: {},
        },
    }
    for mod_name, attrs in modules.items():
        mod = ModuleType(mod_name)
        vars(mod).update(attrs)
        monkeypatch.setitem(sys.modules, mod_name, mod)
    monkeypatch.setattr(activities, "token_usage_properties", lambda _u: {})
    monkeypatch.setattr("django.db.close_old_connections", Mock())
    return events


@pytest.mark.unit
def test_generate_synthetic_data_activity_emits_idempotent_event_id_on_retry(
    monkeypatch,
):
    events = _install_fake_usage_modules(monkeypatch)

    class _FakeAgent:
        def __init__(self):
            self.llm = SimpleNamespace(cost={"total_cost": 0.05}, token_usage={})

        def generate_and_validate(self, *_args, **_kwargs):
            return pd.DataFrame([{"prompt": "hi"}])

    fake_sda_mod = ModuleType("ee.agenthub.synthetic_data_agent.synthetic_data_agent")
    fake_sda_mod.SyntheticDataAgent = _FakeAgent
    monkeypatch.setitem(
        sys.modules,
        "ee.agenthub.synthetic_data_agent.synthetic_data_agent",
        fake_sda_mod,
    )

    payload = GenerateSyntheticDataInput(
        generation_payload={"rows": 1},
        branch_metadata=[],
        organization_id=str(uuid.uuid4()),
    )

    first = asyncio.run(
        _run_activity(
            activities.generate_synthetic_data_activity,
            payload,
            run_id="run-1",
            activity_id="act-1",
            attempt=1,
        )
    )
    retry = asyncio.run(
        _run_activity(
            activities.generate_synthetic_data_activity,
            payload,
            run_id="run-1",
            activity_id="act-1",
            attempt=2,
        )
    )
    new_run = asyncio.run(
        _run_activity(
            activities.generate_synthetic_data_activity,
            payload,
            run_id="run-2",
            activity_id="act-1",
            attempt=1,
        )
    )

    assert first.status == retry.status == new_run.status == "COMPLETED"
    assert len(events) == 3
    assert events[0]["event_id"] is not None
    assert events[0]["event_id"] == events[1]["event_id"]
    assert events[2]["event_id"] != events[0]["event_id"]


@pytest.mark.unit
def test_generate_column_data_activity_emits_idempotent_event_id_on_retry(
    monkeypatch,
):
    events = _install_fake_usage_modules(monkeypatch)

    class _FakeAgent:
        def __init__(self):
            self.llm = SimpleNamespace(cost={"total_cost": 0.03}, token_usage={})

        generate_column_data = AsyncMock(
            return_value=pd.DataFrame({"col_a": ["v1"]}, index=["row-1"])
        )

    fake_sda_mod = ModuleType("ee.agenthub.synthetic_data_agent.synthetic_data_agent")
    fake_sda_mod.SyntheticDataAgent = _FakeAgent
    monkeypatch.setitem(
        sys.modules,
        "ee.agenthub.synthetic_data_agent.synthetic_data_agent",
        fake_sda_mod,
    )

    payload = GenerateColumnDataInput(
        generation_payload={"columns": ["col_a"]},
        organization_id=str(uuid.uuid4()),
    )

    first = asyncio.run(
        _run_activity(
            activities.generate_column_data_activity,
            payload,
            run_id="col-run-1",
            activity_id="col-act-1",
            attempt=1,
        )
    )
    retry = asyncio.run(
        _run_activity(
            activities.generate_column_data_activity,
            payload,
            run_id="col-run-1",
            activity_id="col-act-1",
            attempt=2,
        )
    )
    new_run = asyncio.run(
        _run_activity(
            activities.generate_column_data_activity,
            payload,
            run_id="col-run-2",
            activity_id="col-act-1",
            attempt=1,
        )
    )

    assert first.status == retry.status == new_run.status == "COMPLETED"
    assert len(events) == 3
    assert events[0]["event_id"] is not None
    assert events[0]["event_id"] == events[1]["event_id"]
    assert events[2]["event_id"] != events[0]["event_id"]


@pytest.mark.unit
def test_process_branches_activity_emits_idempotent_event_id_on_retry(monkeypatch):
    events = _install_fake_usage_modules(monkeypatch)
    org_id = str(uuid.uuid4())

    class _FakeEnhancedAgent:
        def __init__(self, **_kwargs):
            self.llm = SimpleNamespace(cost={"total_cost": 0.04}, token_usage={})

        @classmethod
        def from_serialized_agent_definition(cls, *_args, **_kwargs):
            return cls()

        def process_branches(self, **_kwargs):
            return ([{"branch": "b1"}], {"b1": {"path": ["start"]}})

    from simulate.models.scenario_graph import ScenarioGraph

    monkeypatch.setattr(
        ScenarioGraph.objects,
        "get",
        Mock(
            return_value=SimpleNamespace(
                organization=SimpleNamespace(id=org_id),
                scenario=SimpleNamespace(workspace_id="ws-1"),
            )
        ),
    )

    fake_mod = ModuleType("ee.agenthub.scenario_graph.enhanced_scenarios_agent")
    fake_mod.EnhancedScenariosAgent = _FakeEnhancedAgent
    monkeypatch.setitem(
        sys.modules, "ee.agenthub.scenario_graph.enhanced_scenarios_agent", fake_mod
    )

    payload = ProcessBranchesInput(
        graph_id="graph-123",
        agent_definition_data={"organization_id": org_id},
        no_of_rows=5,
        mode="voice",
    )

    first = asyncio.run(
        _run_activity(
            activities.process_branches_activity,
            payload,
            run_id="pb-run-1",
            activity_id="pb-act-1",
            attempt=1,
        )
    )
    retry = asyncio.run(
        _run_activity(
            activities.process_branches_activity,
            payload,
            run_id="pb-run-1",
            activity_id="pb-act-1",
            attempt=2,
        )
    )
    new_run = asyncio.run(
        _run_activity(
            activities.process_branches_activity,
            payload,
            run_id="pb-run-2",
            activity_id="pb-act-1",
            attempt=1,
        )
    )

    assert first.status == retry.status == new_run.status == "COMPLETED"
    assert len(events) == 3
    assert events[0]["event_id"] is not None
    assert events[0]["event_id"] == events[1]["event_id"]
    assert events[2]["event_id"] != events[0]["event_id"]
    assert all(event["properties"]["workspace_id"] == "ws-1" for event in events)


@pytest.mark.unit
def test_generate_cases_for_intent_activity_emits_idempotent_event_id_on_retry(
    monkeypatch,
):
    events = _install_fake_usage_modules(monkeypatch)
    org_id = str(uuid.uuid4())

    class _FakeEnhancedAgent:
        def __init__(self, **_kwargs):
            self.llm = SimpleNamespace(cost={"total_cost": 0.02}, token_usage={})

        @classmethod
        def from_serialized_agent_definition(cls, *_args, **_kwargs):
            return cls()

        def generate_cases_for_single_intent(self, **_kwargs):
            return [{"case": "c1", "branch": "b1"}]

    fake_mod = ModuleType("ee.agenthub.scenario_graph.enhanced_scenarios_agent")
    fake_mod.EnhancedScenariosAgent = _FakeEnhancedAgent
    monkeypatch.setitem(
        sys.modules, "ee.agenthub.scenario_graph.enhanced_scenarios_agent", fake_mod
    )

    payload = GenerateCasesForIntentInput(
        intent_id="intent-1",
        intent_value="billing",
        branches_metadata=[{"branch": "b1"}],
        agent_definition_data={"organization_id": org_id},
        batch_size=1,
        property_list=[],
        custom_columns=[],
        mode="voice",
        graph_id="graph-1",
        agent_context=None,
    )

    first = asyncio.run(
        _run_activity(
            activities.generate_cases_for_intent_activity,
            payload,
            run_id="gc-run-1",
            activity_id="gc-act-1",
            attempt=1,
        )
    )
    retry = asyncio.run(
        _run_activity(
            activities.generate_cases_for_intent_activity,
            payload,
            run_id="gc-run-1",
            activity_id="gc-act-1",
            attempt=2,
        )
    )
    other_intent = asyncio.run(
        _run_activity(
            activities.generate_cases_for_intent_activity,
            replace(payload, intent_id="intent-2"),
            run_id="gc-run-1",
            activity_id="gc-act-1",
            attempt=1,
        )
    )

    assert first.status == retry.status == other_intent.status == "COMPLETED"
    assert len(events) == 3
    assert events[0]["event_id"] is not None
    assert events[0]["event_id"] == events[1]["event_id"]
    assert events[2]["event_id"] != events[0]["event_id"]


@pytest.mark.unit
def test_branch_deviation_analyzer_usage_event_id_is_deterministic_per_fingerprint(
    monkeypatch,
):
    events = _install_fake_usage_modules(monkeypatch)
    org_id = str(uuid.uuid4())
    call_exec = SimpleNamespace(id=uuid.uuid4())

    analyzer = BranchDeviationAnalyzer(org_id=org_id)
    analyzer._sda = SimpleNamespace(llm=SimpleNamespace(cost={"total_cost": 0.12}))

    analyzer._record_ai_credit_usage(
        org_id, call_exec, 0.02, input_fingerprint="fp-abc"
    )
    analyzer._record_ai_credit_usage(
        org_id, call_exec, 0.02, input_fingerprint="fp-abc"
    )
    analyzer._record_ai_credit_usage(
        org_id, call_exec, 0.02, input_fingerprint="fp-def"
    )

    assert len(events) == 3
    assert events[0]["event_id"] is not None
    assert events[0]["event_id"] == events[1]["event_id"]
    assert events[2]["event_id"] != events[0]["event_id"]


@pytest.mark.unit
def test_all_simulate_usage_event_calls_pass_event_id():
    backend_root = Path(__file__).resolve().parents[2]
    unkeyed: list[str] = []
    for rel in ("simulate", "tfc/temporal/simulate"):
        for py_file in sorted((backend_root / rel).rglob("*.py")):
            if "tests" in py_file.parts:
                continue
            src = py_file.read_text(encoding="utf-8")
            if "UsageEvent" not in src:
                continue
            tree = ast.parse(src, str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    name = (
                        fn.id
                        if isinstance(fn, ast.Name)
                        else (fn.attr if isinstance(fn, ast.Attribute) else "")
                    )
                    if name == "UsageEvent":
                        kw_names = [kw.arg for kw in node.keywords]
                        if "event_id" not in kw_names and None not in kw_names:
                            unkeyed.append(
                                f"{py_file.relative_to(backend_root)}:{node.lineno}"
                            )
    assert unkeyed == [], f"UsageEvent calls missing event_id: {unkeyed}"


@pytest.mark.django_db
class TestStrandedLaunchAndSweepLivePg16:
    def _make_run_test(self) -> RunTest:
        org = Organization.objects.create(name="Stranded Launch Org")
        workspace = Workspace.objects.create(organization=org, name="Default")
        agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Voice Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+15551234567",
            inbound=True,
            provider="vapi",
            organization=org,
            workspace=workspace,
        )
        version = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        return RunTest.no_workspace_objects.create(
            name="Stranded Test Run",
            organization=org,
            workspace=workspace,
            agent_definition=agent,
            agent_version=version,
        )

    def test_native_launch_failure_fails_execution_instead_of_stranding_pending(self):
        run_test = self._make_run_test()
        view = RunTestExecutionView()

        with patch(
            "simulate.temporal.client.start_test_execution_workflow",
            side_effect=RuntimeError("temporal unavailable"),
        ):
            result = view._execute_with_temporal(
                run_test=run_test,
                scenario_ids=[str(uuid.uuid4())],
                simulator_id=None,
            )

        assert result["success"] is False
        execution = TestExecution.no_workspace_objects.get(run_test=run_test)
        assert execution.status == TestExecution.ExecutionStatus.FAILED
        assert execution.picked_up_by_executor is False
        assert execution.error_reason == REASON_TEST_EXEC_NOT_SCHEDULED
        assert execution.completed_at is not None

    def test_native_launch_ignores_a_saved_row_selection_with_no_row_left(self):
        run_test = self._make_run_test()
        run_test.dataset_row_ids = [str(uuid.uuid4()), "not-a-row-id"]
        run_test.save(update_fields=["dataset_row_ids"])

        with patch(
            "simulate.temporal.client.start_test_execution_workflow",
            return_value="wf-native-rows-1",
        ) as start:
            result = RunTestExecutionView()._execute_with_temporal(
                run_test=run_test,
                scenario_ids=[str(uuid.uuid4())],
                simulator_id=None,
            )

        # The workflow runs every live row, so nothing was skipped either.
        assert result["success"] is True, result
        start.assert_called_once()
        execution = TestExecution.no_workspace_objects.get(id=result["execution_id"])
        assert "skipped_dataset_row_count" not in execution.execution_metadata
        assert not result.get("skipped_dataset_row_count")

    def test_hosted_launch_failure_fails_execution_instead_of_stranding_pending(self):
        run_test = self._make_run_test()
        view = RunTestExecutionView()

        with (
            patch(
                "simulate.services.alk_simulate_ingestion.precreate_alk_sim_call_executions",
                return_value=[],
            ),
            patch(
                "simulate.temporal.client.start_simulation_runner_workflow",
                side_effect=RuntimeError("temporal unavailable"),
            ),
        ):
            result = view._execute_with_hosted_runner(
                run_test=run_test,
                scenario_ids=[str(uuid.uuid4())],
                simulator_id=None,
            )

        assert result["success"] is False
        execution = TestExecution.no_workspace_objects.get(run_test=run_test)
        assert execution.status == TestExecution.ExecutionStatus.FAILED
        assert execution.picked_up_by_executor is False
        assert execution.error_reason == REASON_TEST_EXEC_NOT_SCHEDULED
        assert execution.completed_at is not None

    def test_pending_native_launch_is_swept_while_sdk_pending_runs_stay_untouched(
        self,
    ):
        from simulate.services.alk_simulate_ingestion import (
            NATIVE_TEMPORAL_RESULT_SINK,
            SDK_RESULT_SINK,
            is_sdk_owned_execution,
            with_result_sink,
        )

        run_test = self._make_run_test()
        view = RunTestExecutionView()

        with patch(
            "simulate.temporal.client.start_test_execution_workflow",
            return_value="wf-native-pending-1",
        ):
            pre_setup_result = view._execute_with_temporal(
                run_test=run_test,
                scenario_ids=[str(uuid.uuid4())],
                simulator_id=None,
            )
        with patch(
            "simulate.temporal.client.start_test_execution_workflow",
            return_value="wf-native-pending-2",
        ):
            post_setup_result = view._execute_with_temporal(
                run_test=run_test,
                scenario_ids=[str(uuid.uuid4())],
                simulator_id=None,
            )

        assert pre_setup_result["success"] is True
        assert post_setup_result["success"] is True

        native_pre_setup = TestExecution.no_workspace_objects.get(
            id=pre_setup_result["execution_id"]
        )
        assert native_pre_setup.status == TestExecution.ExecutionStatus.PENDING
        assert native_pre_setup.picked_up_by_executor is False
        assert (
            native_pre_setup.execution_metadata["result_sink"]
            == NATIVE_TEMPORAL_RESULT_SINK
        )
        assert is_sdk_owned_execution(native_pre_setup) is False

        # Native run picked up by setup_test_execution while still PENDING with 0 calls.
        native_post_setup = TestExecution.no_workspace_objects.get(
            id=post_setup_result["execution_id"]
        )
        TestExecution.no_workspace_objects.filter(id=native_post_setup.id).update(
            picked_up_by_executor=True,
        )
        native_post_setup.refresh_from_db()
        assert is_sdk_owned_execution(native_post_setup) is False

        # Explicit SDK-owned PENDING run and legacy pre-allocation SDK PENDING run.
        sdk_explicit = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.PENDING,
            picked_up_by_executor=True,
            total_calls=0,
            execution_metadata=with_result_sink({}, SDK_RESULT_SINK),
        )
        sdk_legacy = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.PENDING,
            picked_up_by_executor=True,
            total_calls=0,
            execution_metadata={},
        )
        assert is_sdk_owned_execution(sdk_explicit) is True
        assert is_sdk_owned_execution(sdk_legacy) is True

        stale_time = timezone.now() - timedelta(minutes=20)
        TestExecution.no_workspace_objects.filter(
            id__in=[
                native_pre_setup.id,
                native_post_setup.id,
                sdk_explicit.id,
                sdk_legacy.id,
            ]
        ).update(
            created_at=stale_time,
            started_at=stale_time,
            updated_at=stale_time,
        )

        with patch(
            "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
            return_value=False,
        ):
            counts = sweep_stranded_test_executions()

        assert counts["failed"] >= 2
        for native_exec in (native_pre_setup, native_post_setup):
            native_exec.refresh_from_db()
            assert native_exec.status == TestExecution.ExecutionStatus.FAILED
            assert native_exec.picked_up_by_executor is False
            assert native_exec.error_reason == REASON_TEST_EXEC_NOT_SCHEDULED
            assert native_exec.completed_at is not None

        for sdk_exec in (sdk_explicit, sdk_legacy):
            sdk_exec.refresh_from_db()
            assert sdk_exec.status == TestExecution.ExecutionStatus.PENDING
            assert sdk_exec.picked_up_by_executor is True
            assert sdk_exec.error_reason is None
            assert sdk_exec.completed_at is None

    def test_native_running_sweep_clears_picked_up_flag_when_workflow_lost(
        self,
    ):
        run_test = self._make_run_test()
        view = RunTestExecutionView()

        with patch(
            "simulate.temporal.client.start_test_execution_workflow",
            return_value="wf-native-running-1",
        ):
            result = view._execute_with_temporal(
                run_test=run_test,
                scenario_ids=[str(uuid.uuid4())],
                simulator_id=None,
            )

        assert result["success"] is True
        execution = TestExecution.no_workspace_objects.get(id=result["execution_id"])
        assert execution.picked_up_by_executor is False

        stale_time = timezone.now() - timedelta(minutes=20)
        TestExecution.no_workspace_objects.filter(id=execution.id).update(
            status=TestExecution.ExecutionStatus.RUNNING,
            picked_up_by_executor=True,
            created_at=stale_time,
            started_at=stale_time,
            updated_at=stale_time,
        )

        with patch(
            "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
            return_value=False,
        ):
            counts = sweep_stranded_test_executions()

        assert counts["failed"] >= 1
        execution.refresh_from_db()
        assert execution.status == TestExecution.ExecutionStatus.FAILED
        assert execution.picked_up_by_executor is False
        assert execution.error_reason == REASON_TEST_EXEC_WORKER_LOST
        assert execution.completed_at is not None


@pytest.mark.django_db
def test_saving_vapi_public_key_scrubs_legacy_plaintext_config_json(
    auth_client, organization, workspace
):
    org = organization
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name="Legacy Vapi Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+15557654321",
        inbound=True,
        provider="vapi",
        organization=org,
        workspace=workspace,
    )
    version = agent.create_version(
        description="v1", commit_message="v1", status="active"
    )
    creds = ProviderCredentials.objects.create(
        agent_definition=agent,
        agent_version=version,
        provider_type="vapi",
        api_key="made-up-vapi-private-key",
        assistant_id="made-up-assistant",
        config_json={"public_api_key": "legacy-plaintext-vapi-key", "keep": "yes"},
    )

    new_public_key = "rotated-vapi-public-key-0001"
    response = auth_client.patch(
        f"/simulate/api/agent-definition-operations/{agent.pk}/",
        {"vapi_public_key": new_public_key},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.content.decode()
    assert new_public_key not in body
    assert "legacy-plaintext-vapi-key" not in body
    assert response.json()["has_vapi_public_key"] is True

    creds.refresh_from_db()
    assert creds.api_secret.startswith("enc::")
    assert creds.get_api_secret() == new_public_key
    assert "public_api_key" not in creds.config_json
    assert creds.config_json.get("keep") == "yes"
    assert creds.config_json["monitorPlan"]["controlAuthenticationEnabled"] is True
