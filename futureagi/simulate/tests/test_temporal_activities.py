"""
Tests for Temporal workflow activities and client API.

Comprehensive tests covering:
1. Client API tests (start_test_execution_workflow, cancel, query, rerun)
2. Integration tests for activity database operations
3. CreateCallExecution integration with Temporal workflows

Run with: pytest simulate/tests/test_temporal_activities.py -v

Environment variables:
- VAPI_PHONE_NUMBER_ID: VAPI phone number ID for test fixtures (default: phone-test-id-12345)
- VAPI_API_KEY: VAPI API key for test fixtures (default: test-api-key-for-testing)
"""

import asyncio
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.utils import timezone
from requests import HTTPError, ReadTimeout, Response
from temporalio import workflow
from temporalio.common import RetryPolicy

from model_hub.models.choices import DatasetSourceChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from simulate.models import AgentDefinition, Scenarios
from simulate.models.agent_version import AgentVersion
from simulate.models.run_test import CreateCallExecution, RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.semantics import CallType
from simulate.temporal.retry_policies import (
    DB_RETRY_POLICY,
    PROVIDER_RETRY_POLICY,
    RESULT_READ_RETRY_POLICY,
)
from simulate.temporal.types.activities import FetchAndPersistCallResultInput
from tracer.models.observability_provider import ProviderChoices

# Environment variables for sensitive test data
VAPI_PHONE_NUMBER_ID = os.environ.get("VAPI_PHONE_NUMBER_ID", "phone-test-id-12345")
VAPI_API_KEY = os.environ.get("VAPI_API_KEY", "test-api-key-for-testing")

# ============================================================================
# Fixtures
# ============================================================================


def _voice_minutes_are_retired(org_id: str) -> bool:
    """The rule the billed event follows. It reads the plan from the database, and
    these tests ask from inside an event loop."""
    from simulate.services.voice_billing import is_voice_per_minute_retired

    with patch.dict(os.environ, {"DJANGO_ALLOW_ASYNC_UNSAFE": "true"}):
        return is_voice_per_minute_retired(org_id)


def _ee_voice_large():
    return pytest.importorskip("ee.voice.temporal.activities.voice_large")


def _ee_processing_gating():
    return pytest.importorskip("ee.voice.utils.processing_gating")


def _ee_call_execution_workflow():
    return pytest.importorskip("ee.voice.temporal.workflows.call_execution_workflow")


@pytest.fixture
def agent_definition(db, organization, workspace):
    """Create a test agent definition."""
    return AgentDefinition.objects.create(
        agent_name="Test Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="Test agent for simulation",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    """Create a test simulator agent."""
    return SimulatorAgent.objects.create(
        name="Test Simulator Agent",
        prompt="You are a test simulator agent.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
        conversation_speed=1.0,
        interrupt_sensitivity=0.5,
        finished_speaking_sensitivity=0.5,
        max_call_duration_in_minutes=15,
        initial_message_delay=0,
        initial_message="Hello",
    )


@pytest.fixture
def agent_version(db, agent_definition, organization, workspace):
    """Create an agent version with configuration snapshot."""
    return AgentVersion.objects.create(
        agent_definition=agent_definition,
        organization=organization,
        workspace=workspace,
        version_number=1,
        version_name="v1",
        configuration_snapshot={
            "contact_number": "+15551234567",
            "assistant_id": "test-assistant-id",
            "api_key": VAPI_API_KEY,
            "workspace_id": str(agent_definition.workspace_id),
        },
    )


@pytest.fixture
def dataset_for_scenario(db, organization, user, workspace):
    """Create a dataset for scenarios."""
    dataset = Dataset.no_workspace_objects.create(
        name="Test Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    col = Column.objects.create(
        dataset=dataset,
        name="situation",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save()

    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=col, row=row, value="Test situation")

    return dataset


@pytest.fixture
def scenario(
    db, organization, workspace, dataset_for_scenario, agent_definition, simulator_agent
):
    """Create a test scenario."""
    return Scenarios.objects.create(
        name="Test Scenario",
        description="Test scenario description",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset_for_scenario,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, scenario, simulator_agent):
    """Create a test RunTest."""
    rt = RunTest.objects.create(
        name="Test Run",
        description="Test run description",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.fixture
def test_execution(db, run_test, simulator_agent, agent_definition, agent_version):
    """Create a test execution."""
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.PENDING,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
        agent_version=agent_version,
    )


@pytest.fixture
def call_execution(db, test_execution, scenario, agent_version):
    """Create a call execution."""
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+1234567890",
        status=CallExecution.CallStatus.PENDING,
        agent_version=agent_version,
    )


# ============================================================================
# Client API Tests
# ============================================================================


@pytest.mark.unit
class TestTemporalClientAPI:
    """Tests for Temporal client API functions."""

    @patch("simulate.temporal.client._start_test_execution_workflow_async")
    def test_start_test_execution_workflow(
        self, mock_start_async, db, test_execution, scenario
    ):
        """Test start_test_execution_workflow calls async implementation."""
        from simulate.temporal.client import start_test_execution_workflow

        mock_start_async.return_value = f"test-exec-{test_execution.id}"

        workflow_id = start_test_execution_workflow(
            test_execution_id=str(test_execution.id),
            run_test_id=str(test_execution.run_test_id),
            org_id=str(test_execution.run_test.organization_id),
            scenario_ids=[str(scenario.id)],
            simulator_id=str(test_execution.simulator_agent_id),
        )

        assert workflow_id == f"test-exec-{test_execution.id}"
        mock_start_async.assert_called_once()

    @patch("simulate.temporal.client._get_test_execution_status_async")
    def test_get_test_execution_status(self, mock_get_async, db, test_execution):
        """Test get_test_execution_status returns workflow status."""
        from simulate.temporal.client import get_test_execution_status

        mock_get_async.return_value = {
            "source": "temporal",
            "workflow_id": f"test-exec-{test_execution.id}",
            "status": "RUNNING",
            "total_calls": 10,
            "completed_calls": 5,
        }

        status = get_test_execution_status(str(test_execution.id))

        assert status["source"] == "temporal"
        assert status["status"] == "RUNNING"
        assert status["completed_calls"] == 5

    @patch("simulate.temporal.client._cancel_test_execution_async")
    def test_cancel_test_execution(self, mock_cancel_async, db, test_execution):
        """Test cancel_test_execution sends cancel signal."""
        from simulate.temporal.client import cancel_test_execution

        mock_cancel_async.return_value = True

        result = cancel_test_execution(str(test_execution.id))

        assert result is True
        mock_cancel_async.assert_called_once_with(str(test_execution.id))

    @patch("simulate.temporal.client._cancel_test_execution_async")
    def test_cancel_test_execution_returns_false_on_error(
        self, mock_cancel_async, db, test_execution
    ):
        """Test cancel_test_execution returns False when workflow not found."""
        from simulate.temporal.client import cancel_test_execution

        mock_cancel_async.return_value = False

        result = cancel_test_execution(str(test_execution.id))

        assert result is False

    @patch("simulate.temporal.client._cancel_simulation_runner_workflow_async")
    def test_cancel_simulation_runner_workflow(
        self, mock_cancel_async, db, test_execution
    ):
        from simulate.temporal.client import cancel_simulation_runner_workflow

        mock_cancel_async.return_value = True

        result = cancel_simulation_runner_workflow(str(test_execution.id))

        assert result is True
        mock_cancel_async.assert_called_once_with(str(test_execution.id))

    @patch("simulate.temporal.client._rerun_call_executions_async")
    def test_rerun_call_executions(
        self,
        mock_rerun_async,
        db,
        test_execution,
        call_execution,
        organization,
        workspace,
    ):
        """Test rerun_call_executions launches individual workflows."""
        from simulate.temporal.client import rerun_call_executions

        mock_rerun_async.return_value = {
            "successful": [str(call_execution.id)],
            "failed": [],
            "total": 1,
        }

        result = rerun_call_executions(
            test_execution_id=str(test_execution.id),
            call_execution_ids=[str(call_execution.id)],
            org_id=str(organization.id),
            workspace_id=str(workspace.id),
        )

        assert len(result["successful"]) == 1
        assert len(result["failed"]) == 0
        assert result["total"] == 1

    @patch("simulate.temporal.client._rerun_call_executions_async")
    def test_rerun_evaluations_only(
        self,
        mock_rerun_async,
        db,
        call_execution,
        test_execution,
        organization,
        workspace,
    ):
        """Test rerun_evaluations_only calls rerun_call_executions with eval_only=True."""
        from simulate.temporal.client import rerun_evaluations_only

        mock_rerun_async.return_value = {
            "workflow_id": "rerun-eval-test",
            "rerun_id": "123456",
            "successful": [str(call_execution.id)],
            "failed": [],
            "total": 1,
            "eval_only": True,
            "merged": False,
        }

        result = rerun_evaluations_only(
            test_execution_id=str(test_execution.id),
            call_execution_ids=[str(call_execution.id)],
            org_id=str(organization.id),
            workspace_id=str(workspace.id),
        )

        assert len(result["successful"]) == 1
        assert str(call_execution.id) in result["successful"]
        assert result["eval_only"] is True


@pytest.mark.integration
class TestTemporalClientAPIIntegration:
    """Integration tests for Temporal client API with mocked Temporal client."""

    @patch("tfc.temporal.common.client.get_client")
    @pytest.mark.asyncio
    async def test_start_workflow_creates_correct_workflow_id(
        self, mock_get_client, db, test_execution, scenario
    ):
        """Test that workflow ID is generated correctly."""
        from simulate.temporal.client import _start_test_execution_workflow_async
        from simulate.temporal.constants import TEST_EXECUTION_WORKFLOW_ID_PREFIX

        mock_client = AsyncMock()
        mock_get_client.return_value = mock_client

        workflow_id = await _start_test_execution_workflow_async(
            test_execution_id=str(test_execution.id),
            run_test_id=str(test_execution.run_test_id),
            org_id=str(test_execution.run_test.organization_id),
            scenario_ids=[str(scenario.id)],
        )

        expected_id = f"{TEST_EXECUTION_WORKFLOW_ID_PREFIX}-{test_execution.id}"
        assert workflow_id == expected_id
        mock_client.start_workflow.assert_called_once()

    @patch("tfc.temporal.common.client.get_client")
    @pytest.mark.asyncio
    async def test_get_status_handles_workflow_not_found(
        self, mock_get_client, db, test_execution
    ):
        """Test get_status returns error when workflow not found."""
        from simulate.temporal.client import _get_test_execution_status_async

        # get_workflow_handle is sync, query is async
        mock_handle = MagicMock()
        mock_handle.query = AsyncMock(side_effect=Exception("Workflow not found"))
        mock_client = MagicMock()
        mock_client.get_workflow_handle.return_value = mock_handle
        mock_get_client.return_value = mock_client

        status = await _get_test_execution_status_async(str(test_execution.id))

        assert "error" in status
        assert "Workflow not found" in status["error"]

    @patch("tfc.temporal.common.client.get_client")
    @pytest.mark.asyncio
    async def test_cancel_workflow_sends_cancel(
        self, mock_get_client, db, test_execution
    ):
        """Test cancel sends cancel to workflow."""
        from simulate.temporal.client import _cancel_test_execution_async

        # get_workflow_handle is sync, cancel is async
        mock_handle = MagicMock()
        mock_handle.cancel = AsyncMock()
        mock_client = MagicMock()
        mock_client.get_workflow_handle.return_value = mock_handle
        mock_get_client.return_value = mock_client

        result = await _cancel_test_execution_async(str(test_execution.id))

        assert result is True
        mock_handle.cancel.assert_called_once()

    @patch("tfc.temporal.common.client.get_client")
    @pytest.mark.asyncio
    async def test_cancel_simulation_runner_workflow_uses_hosted_id(
        self, mock_get_client, db, test_execution
    ):
        from simulate.temporal.client import _cancel_simulation_runner_workflow_async

        mock_handle = MagicMock()
        mock_handle.cancel = AsyncMock()
        mock_client = MagicMock()
        mock_client.get_workflow_handle.return_value = mock_handle
        mock_get_client.return_value = mock_client

        result = await _cancel_simulation_runner_workflow_async(str(test_execution.id))

        assert result is True
        mock_client.get_workflow_handle.assert_called_once_with(
            f"sim-runner-{test_execution.id}"
        )
        mock_handle.cancel.assert_called_once()


# ============================================================================
# Activity Integration Tests - setup_test_execution
# ============================================================================


@pytest.mark.integration
class TestSetupTestExecutionActivity:
    """Integration tests for setup_test_execution activity."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_setup_test_execution_updates_status_to_running(
        self, test_execution, scenario
    ):
        """Test that setup_test_execution updates TestExecution status to RUNNING."""
        from simulate.temporal.activities.test_execution import setup_test_execution
        from simulate.temporal.types.activities import SetupTestInput

        # Mock the activity context
        with patch("temporalio.activity.info"):
            result = await setup_test_execution(
                SetupTestInput(
                    test_execution_id=str(test_execution.id),
                    run_test_id=str(test_execution.run_test_id),
                    scenario_ids=[str(scenario.id)],
                )
            )

        assert result.success is True

        # Verify picked_up_by_executor updated in database
        # Note: status remains PENDING until first call slot is granted
        await sync_to_async(test_execution.refresh_from_db)()
        assert test_execution.picked_up_by_executor is True

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_setup_test_execution_loads_scenarios(
        self, test_execution, scenario, dataset_for_scenario
    ):
        """Test that setup_test_execution loads scenario data correctly."""
        from simulate.temporal.activities.test_execution import setup_test_execution
        from simulate.temporal.types.activities import SetupTestInput

        with patch("temporalio.activity.info"):
            result = await setup_test_execution(
                SetupTestInput(
                    test_execution_id=str(test_execution.id),
                    run_test_id=str(test_execution.run_test_id),
                    scenario_ids=[str(scenario.id)],
                )
            )

        assert result.success is True
        assert len(result.scenarios) == 1
        assert result.scenarios[0]["id"] == str(scenario.id)
        assert result.scenarios[0]["name"] == scenario.name

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_setup_test_execution_returns_the_snapshot_without_the_endpoint_url(
        self, test_execution, scenario, agent_version
    ):
        """The version snapshot is returned as stored, except the endpoint URL."""
        from simulate.temporal.activities.test_execution import setup_test_execution
        from simulate.temporal.types.activities import SetupTestInput

        url = "https://agent.example.com/v1/chat?key=example-value"
        stored = {**agent_version.configuration_snapshot, "websocket_url": url}
        await AgentVersion.objects.filter(id=agent_version.id).aupdate(
            configuration_snapshot=stored
        )
        with patch("temporalio.activity.info"):
            result = await setup_test_execution(
                SetupTestInput(
                    test_execution_id=str(test_execution.id),
                    run_test_id=str(test_execution.run_test_id),
                    scenario_ids=[str(scenario.id)],
                )
            )

        assert result.success is True, result.error
        assert result.agent_version["configuration_snapshot"] == {
            key: value for key, value in stored.items() if key != "websocket_url"
        }
        await sync_to_async(agent_version.refresh_from_db)()
        assert agent_version.configuration_snapshot == stored

    @pytest.mark.asyncio
    async def test_setup_test_execution_returns_error_for_invalid_id(self, db):
        """Test that setup_test_execution returns error for non-existent TestExecution."""
        from simulate.temporal.activities.test_execution import setup_test_execution
        from simulate.temporal.types.activities import SetupTestInput

        fake_id = str(uuid.uuid4())

        with patch("temporalio.activity.info"):
            result = await setup_test_execution(
                SetupTestInput(
                    test_execution_id=fake_id,
                    run_test_id=fake_id,
                    scenario_ids=[fake_id],
                )
            )

        assert result.success is False
        assert "not found" in result.error.lower()


# ============================================================================
# Activity Integration Tests - create_call_execution_records
# ============================================================================


@pytest.mark.integration
@pytest.mark.requires_ee
class TestCreateCallExecutionRecordsActivity:
    """Integration tests for create_call_execution_records activity."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_creates_call_execution_records(
        self, test_execution, scenario, simulator_agent
    ):
        """Test that activity creates CallExecution records."""
        from simulate.temporal.activities.test_execution import (
            create_call_execution_records,
        )
        from simulate.temporal.types.activities import CreateCallRecordsInput
        from tfc.temporal.common.heartbeat import Heartbeater

        # Get row IDs from scenario dataset
        row_ids = await sync_to_async(list)(
            Row.objects.filter(dataset=scenario.dataset).values_list("id", flat=True)
        )

        scenarios_data = [
            {
                "id": str(scenario.id),
                "name": scenario.name,
                "dataset_id": str(scenario.dataset_id),
                "row_ids": [str(rid) for rid in row_ids],
            }
        ]

        with (
            patch("temporalio.activity.info"),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch(
                "ee.voice.constants.voice_mapper.select_voice_id",
                return_value="test-voice",
            ),
        ):
            result = await create_call_execution_records(
                CreateCallRecordsInput(
                    test_execution_id=str(test_execution.id),
                    scenarios=scenarios_data,
                    simulator_agent={"id": str(simulator_agent.id)},
                )
            )

        assert result.error is None
        assert result.total_created >= 1
        assert len(result.call_ids) >= 1

        # Verify CallExecution created in database
        call_count = await sync_to_async(
            CallExecution.objects.filter(test_execution=test_execution).count
        )()
        assert call_count >= 1

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_creates_create_call_execution_with_ongoing_status(
        self, test_execution, scenario, simulator_agent
    ):
        """Test that activity creates CreateCallExecution with ONGOING status."""
        from simulate.models import ProviderCredentials
        from simulate.temporal.activities.test_execution import (
            create_call_execution_records,
        )
        from simulate.temporal.types.activities import CreateCallRecordsInput
        from tfc.temporal.common.heartbeat import Heartbeater

        await ProviderCredentials.objects.acreate(
            agent_version_id=test_execution.agent_version_id,
            provider_type="vapi",
            api_key="fixture-provider-key",
        )
        row_ids = await sync_to_async(list)(
            Row.objects.filter(dataset=scenario.dataset).values_list("id", flat=True)
        )

        scenarios_data = [
            {
                "id": str(scenario.id),
                "name": scenario.name,
                "dataset_id": str(scenario.dataset_id),
                "row_ids": [str(rid) for rid in row_ids],
            }
        ]

        with (
            patch("temporalio.activity.info"),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch(
                "ee.voice.constants.voice_mapper.select_voice_id",
                return_value="test-voice",
            ),
        ):
            result = await create_call_execution_records(
                CreateCallRecordsInput(
                    test_execution_id=str(test_execution.id),
                    scenarios=scenarios_data,
                    simulator_agent={"id": str(simulator_agent.id)},
                )
            )

        assert result.error is None

        queued_call = await CreateCallExecution.objects.aget(
            call_execution_id=result.call_ids[0],
            status=CreateCallExecution.CallStatus.ONGOING,
        )
        assert queued_call.metadata["user_assistant_id"] == "test-assistant-id"
        assert "user_api_key" not in queued_call.metadata

        # Verify NO CreateCallExecution with REGISTERED status
        registered_count = await sync_to_async(
            CreateCallExecution.objects.filter(
                call_execution__test_execution=test_execution,
                status=CreateCallExecution.CallStatus.REGISTERED,
            ).count
        )()
        assert registered_count == 0

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_updates_test_execution_total_calls(
        self, test_execution, scenario, simulator_agent
    ):
        """Test that activity updates TestExecution.total_calls."""
        from simulate.temporal.activities.test_execution import (
            create_call_execution_records,
        )
        from simulate.temporal.types.activities import CreateCallRecordsInput
        from tfc.temporal.common.heartbeat import Heartbeater

        row_ids = await sync_to_async(list)(
            Row.objects.filter(dataset=scenario.dataset).values_list("id", flat=True)
        )

        scenarios_data = [
            {
                "id": str(scenario.id),
                "name": scenario.name,
                "dataset_id": str(scenario.dataset_id),
                "row_ids": [str(rid) for rid in row_ids],
            }
        ]

        with (
            patch("temporalio.activity.info"),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch(
                "ee.voice.constants.voice_mapper.select_voice_id",
                return_value="test-voice",
            ),
        ):
            result = await create_call_execution_records(
                CreateCallRecordsInput(
                    test_execution_id=str(test_execution.id),
                    scenarios=scenarios_data,
                    simulator_agent={"id": str(simulator_agent.id)},
                )
            )

        # Verify total_calls updated
        await sync_to_async(test_execution.refresh_from_db)()
        assert test_execution.total_calls == result.total_created

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_bounded_run_lists_its_calls_in_the_order_of_the_rows(
        self, test_execution, scenario
    ):
        from simulate.temporal.activities.test_execution import (
            create_call_execution_records_bounded,
        )
        from simulate.temporal.types.activities import CreateCallRecordsInput
        from tfc.temporal.common.heartbeat import Heartbeater

        dataset_id = scenario.dataset_id
        await Row.objects.filter(dataset_id=dataset_id).adelete()
        # Ids that sort differently from the order in which the rows were added.
        row_ids = [uuid.UUID(int=n) for n in (3, 1, 4, 2)]
        added = timezone.now()
        for number, row_id in enumerate(row_ids):
            await Row.objects.acreate(id=row_id, dataset_id=dataset_id, order=number)
            await Row.objects.filter(id=row_id).aupdate(
                created_at=added + timedelta(seconds=number)
            )

        with (
            patch("temporalio.activity.info"),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        ):
            result = await create_call_execution_records_bounded(
                CreateCallRecordsInput(
                    test_execution_id=str(test_execution.id),
                    scenarios=[{"id": str(scenario.id), "row_ids": [], "row_count": 4}],
                )
            )

        assert result.error is None
        # The run table and the CSV export sort the calls this way.
        calls = CallExecution.objects.filter(test_execution=test_execution)
        listed = [
            row_id
            async for row_id in calls.order_by("-created_at", "-id").values_list(
                "row_id", flat=True
            )
        ]
        assert listed == row_ids


# ============================================================================
# Activity Integration Tests - finalize_test_execution
# ============================================================================


@pytest.mark.integration
class TestFinalizeTestExecutionActivity:
    """Integration tests for finalize_test_execution activity."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_finalize_test_execution_updates_status(self, test_execution):
        """Test that finalize updates status and counts."""
        from simulate.temporal.activities.test_execution import finalize_test_execution
        from simulate.temporal.types.activities import FinalizeInput

        with (
            patch("temporalio.activity.info"),
            patch("simulate.tasks.eval_summary_tasks.run_eval_summary_task"),
        ):
            await finalize_test_execution(
                FinalizeInput(
                    test_execution_id=str(test_execution.id),
                    status="COMPLETED",
                    completed_calls=8,
                    failed_calls=2,
                )
            )

        await sync_to_async(test_execution.refresh_from_db)()
        assert test_execution.status == "COMPLETED"
        assert test_execution.completed_calls == 8
        assert test_execution.failed_calls == 2
        assert test_execution.completed_at is not None

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_finalize_test_execution_queues_no_eval_summary(self, test_execution):
        """Finalize completes the run and queues no summary: the summary is
        made only when a person asks for it."""
        from simulate.temporal.activities.test_execution import finalize_test_execution
        from simulate.temporal.types.activities import FinalizeInput

        with (
            patch("temporalio.activity.info"),
            patch(
                "simulate.tasks.eval_summary_tasks.run_eval_summary_task"
            ) as mock_task,
        ):
            mock_task.apply_async = MagicMock()

            await finalize_test_execution(
                FinalizeInput(
                    test_execution_id=str(test_execution.id),
                    status="COMPLETED",
                    completed_calls=10,
                    failed_calls=0,
                )
            )

            mock_task.apply_async.assert_not_called()
            mock_task.assert_not_called()


# ============================================================================
# CreateCallExecution Integration Tests
# ============================================================================


@pytest.mark.integration
class TestCreateCallExecutionIntegration:
    """Integration tests for CreateCallExecution lifecycle in Temporal workflows."""

    def test_create_call_execution_ongoing_not_picked_up_by_test_monitor_query(
        self, db, call_execution
    ):
        """Test that ONGOING CreateCallExecution is not picked up by test_monitor query pattern."""
        # Create with ONGOING status (Temporal workflow behavior)
        CreateCallExecution.objects.create(
            phone_number_id=VAPI_PHONE_NUMBER_ID,
            to_number="+1234567890",
            system_prompt="Test prompt",
            metadata={},
            voice_settings={},
            call_execution=call_execution,
            status=CreateCallExecution.CallStatus.ONGOING,
        )

        # Simulate test_monitor query - it filters by REGISTERED status
        registered_records = CreateCallExecution.objects.filter(
            status=CreateCallExecution.CallStatus.REGISTERED
        )

        assert registered_records.count() == 0

    def test_full_temporal_lifecycle_call_execution_and_create_call_execution(
        self, db, test_execution, scenario, agent_version
    ):
        """Test full lifecycle: create both records -> execute -> finalize."""
        # Step 1: Create CallExecution (simulating create_call_execution_records activity)
        call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1234567890",
            status=CallExecution.CallStatus.PENDING,
            agent_version=agent_version,
        )

        # Step 2: Create CreateCallExecution with ONGOING
        create_call = CreateCallExecution.objects.create(
            phone_number_id=VAPI_PHONE_NUMBER_ID,
            to_number="+1234567890",
            system_prompt="Test prompt",
            metadata={"scenario_id": str(scenario.id)},
            voice_settings={"voice_id": "test-voice"},
            call_execution=call,
            status=CreateCallExecution.CallStatus.ONGOING,
        )

        # Verify initial state
        assert call.status == CallExecution.CallStatus.PENDING
        assert create_call.status == CreateCallExecution.CallStatus.ONGOING

        # Step 3: Simulate call execution phases (update_call_status activity)
        call.status = CallExecution.CallStatus.REGISTERED
        call.save()

        call.status = CallExecution.CallStatus.ONGOING
        call.save()

        # CreateCallExecution should still be ONGOING (not updated by update_call_status)
        create_call.refresh_from_db()
        assert create_call.status == CreateCallExecution.CallStatus.ONGOING

        # Step 4: Simulate persist_call_result activity
        call.status = CallExecution.CallStatus.COMPLETED
        call.duration_seconds = 120
        call.save()

        # Update CreateCallExecution final status
        CreateCallExecution.objects.filter(call_execution_id=call.id).update(
            status=CreateCallExecution.CallStatus.COMPLETED
        )

        # Verify final state
        create_call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.COMPLETED
        assert create_call.status == CreateCallExecution.CallStatus.COMPLETED

    def test_batch_create_call_executions_all_have_ongoing_status(
        self, db, test_execution, scenario, agent_version
    ):
        """Test creating multiple records - all should have ONGOING status."""
        calls_data = []

        for i in range(5):
            call = CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+123456789{i}",
                status=CallExecution.CallStatus.PENDING,
                agent_version=agent_version,
            )

            CreateCallExecution.objects.create(
                phone_number_id=f"phone-{i}",
                to_number=f"+123456789{i}",
                system_prompt=f"Test prompt {i}",
                metadata={},
                voice_settings={},
                call_execution=call,
                status=CreateCallExecution.CallStatus.ONGOING,
            )

            calls_data.append(call)

        # Verify all CreateCallExecution have ONGOING status
        ongoing_count = CreateCallExecution.objects.filter(
            call_execution__test_execution=test_execution,
            status=CreateCallExecution.CallStatus.ONGOING,
        ).count()

        registered_count = CreateCallExecution.objects.filter(
            call_execution__test_execution=test_execution,
            status=CreateCallExecution.CallStatus.REGISTERED,
        ).count()

        assert ongoing_count == 5
        assert registered_count == 0

    def test_outbound_executor_omits_key_from_call_records(
        self, test_execution, scenario, agent_version
    ):
        from simulate.services.test_executor import TestExecutor

        run_test = test_execution.run_test
        run_test.agent_version = agent_version
        agent_version.configuration_snapshot["inbound"] = False
        executor = TestExecutor(initialize_voice_service=False)
        with (
            patch.object(
                executor, "_check_call_balance", return_value=(True, 1, 0, None)
            ),
            patch(
                "simulate.services.test_executor.select_voice_id", return_value="voice"
            ),
        ):
            result = executor._execute_call(
                run_test,
                scenario,
                {"metadata": {"user_api_key": "legacy-fixture-key", "label": "sample"}},
                test_execution,
                "system",
            )

        assert result["success"], result["error"]
        call = CallExecution.objects.get(pk=result["call_execution_id"])
        queued_call = CreateCallExecution.objects.get(call_execution=call)
        for metadata in (call.call_metadata, queued_call.metadata):
            assert metadata["user_assistant_id"] == "test-assistant-id"
            assert metadata["label"] == "sample"
            assert "user_api_key" not in metadata

    def test_rerun_omits_key_from_legacy_call_metadata(self, call_execution):
        from simulate.views.run_test import _create_rerun_call_execution

        call_execution.call_metadata = {
            "user_api_key": "legacy-fixture-key",
            "user_assistant_id": "original-assistant",
            "call_direction": "outbound",
        }
        call_execution.save(update_fields=["call_metadata"])
        _create_rerun_call_execution(call_execution)

        queued_call = CreateCallExecution.objects.get(call_execution=call_execution)
        assert queued_call.metadata["user_assistant_id"] == "original-assistant"
        assert queued_call.metadata["call_direction"] == "outbound"
        assert "user_api_key" not in queued_call.metadata

    def test_create_call_execution_stores_metadata_for_ui(self, db, call_execution):
        """Test that CreateCallExecution stores all metadata needed for call logs UI."""
        metadata = {
            "run_test_id": str(uuid.uuid4()),
            "scenario_id": str(uuid.uuid4()),
            "scenario_name": "Test Scenario",
            "agent_definition_id": str(uuid.uuid4()),
            "organization_id": str(uuid.uuid4()),
            "row_id": str(uuid.uuid4()),
            "row_data": {"situation": "Customer needs help with billing"},
            "dataset_id": str(uuid.uuid4()),
            "call_direction": "outbound",
            "user_assistant_id": "asst_123",
            "user_phone_number": "+1234567890",
        }

        voice_settings = {
            "voice_id": "voice-123",
            "speed": 1.0,
            "interrupt_sensitivity": 0.5,
            "finished_speaking_sensitivity": 0.5,
            "max_call_duration_in_minutes": 15,
            "language": "en",
            "initial_message": "Hello",
            "background_sound": "off",
        }

        create_call = CreateCallExecution.objects.create(
            phone_number_id=VAPI_PHONE_NUMBER_ID,
            to_number="+1234567890",
            system_prompt="You are a helpful customer service agent.",
            metadata=metadata,
            voice_settings=voice_settings,
            call_execution=call_execution,
            status=CreateCallExecution.CallStatus.ONGOING,
        )

        create_call.refresh_from_db()

        # Verify all fields accessible for UI
        assert create_call.metadata["scenario_name"] == "Test Scenario"
        assert create_call.metadata["call_direction"] == "outbound"
        assert create_call.voice_settings["voice_id"] == "voice-123"
        assert create_call.system_prompt is not None
        assert len(create_call.system_prompt) > 0


# ============================================================================
# Activity Integration Tests - fetch_and_persist_call_result
# ============================================================================


def _http_error(status_code: int) -> HTTPError:
    response = Response()
    response.status_code = status_code
    return HTTPError("Provider response", response=response)


@workflow.defn
class VapiCallReadWorkflow:
    @workflow.run
    async def run(self, arg: FetchAndPersistCallResultInput) -> None:
        await workflow.execute_activity(
            "fetch_and_persist_call_result",
            arg,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=PROVIDER_RETRY_POLICY,
        )


@workflow.defn
class VapiResultReadWorkflow:
    """Schedules one result read with the options the call workflow uses."""

    @workflow.run
    async def run(self, arg: FetchAndPersistCallResultInput) -> None:
        cleanup = arg.allow_missing_provider_data
        await workflow.execute_activity(
            "fetch_and_persist_call_result",
            arg,
            start_to_close_timeout=timedelta(seconds=120 if cleanup else 90),
            schedule_to_close_timeout=timedelta(seconds=240 if cleanup else 360),
            heartbeat_timeout=timedelta(minutes=1),
            retry_policy=RESULT_READ_RETRY_POLICY,
        )


VAPI_TEST_ENV = {
    "VAPI_API_KEY": "system-key",
    "VAPI_API_BASE_URL": "https://vapi.example",
}


def _result_read_env(
    *,
    attempt: int = 1,
    scheduled_ago: float = 0.0,
    started_ago: float = 0.0,
    start_to_close: float | None = 90.0,
    schedule_to_close: float | None = 360.0,
    retry_policy: RetryPolicy | None = RESULT_READ_RETRY_POLICY,
    workflow_run_id: str = "run-1",
) -> Any:
    """An activity environment whose timing is relative to the wall clock."""
    from temporalio.testing import ActivityEnvironment

    now = datetime.now(UTC)
    env = ActivityEnvironment()
    env.info = replace(
        env.info,
        attempt=attempt,
        scheduled_time=now - timedelta(seconds=scheduled_ago),
        current_attempt_scheduled_time=now - timedelta(seconds=started_ago),
        started_time=now - timedelta(seconds=started_ago),
        start_to_close_timeout=(
            timedelta(seconds=start_to_close) if start_to_close else None
        ),
        schedule_to_close_timeout=(
            timedelta(seconds=schedule_to_close) if schedule_to_close else None
        ),
        retry_policy=retry_policy,
        workflow_run_id=workflow_run_id,
    )
    return env


def _vapi_call(call_id: str, **extra: Any) -> dict[str, Any]:
    """A call payload as Vapi answers GET /call/{id}."""
    payload: dict[str, Any] = {
        "id": call_id,
        "status": "ended",
        "type": "inboundPhoneCall",
        "startedAt": "2026-01-01T00:00:00Z",
        "endedAt": "2026-01-01T00:02:00Z",
        "endedReason": "customer-ended-call",
        "cost": 0.05,
        "costBreakdown": {"tts": 0.05},
        "artifact": {
            "messages": [
                {"role": "bot", "message": "Hello", "time": 1, "endTime": 2},
                {"role": "user", "message": "Hi there", "time": 3, "endTime": 4},
            ],
            "recording": {"mono": {"combinedUrl": f"https://r.example/{call_id}.wav"}},
        },
    }
    payload.update(extra)
    return payload


def _vapi_response(
    status: int, body: Any = None, *, location: str | None = None
) -> Response:
    response = Response()
    response.status_code = status
    response._content = b"" if body is None else json.dumps(body).encode()
    if location:
        response.headers["Location"] = location
    return response


class _VapiHttp:
    """Answers HTTPAdapter.send in order (the last answer repeats) and records."""

    def __init__(self, *answers: Response | Exception, delay: float = 0.0) -> None:
        self.answers = list(answers)
        self.requests: list[Any] = []
        self.delay = delay

    def __call__(self, _adapter: Any, request: Any, **_kwargs: Any) -> Response:
        self.requests.append(request)
        if self.delay:
            time.sleep(self.delay)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        answer.request = request
        answer.url = request.url
        return answer

    @property
    def urls(self) -> list[str]:
        return [request.url for request in self.requests]


def _serve_vapi(http: _VapiHttp) -> Any:
    return patch("requests.adapters.HTTPAdapter.send", autospec=True, side_effect=http)


_REHOST_TARGET = (
    "simulate.temporal.utils.async_storage.convert_audio_url_to_s3_async_with_size"
)


def _rehost_stub() -> Any:
    """Rehost every recording to a deterministic URL without any download."""
    return patch(
        _REHOST_TARGET,
        new=AsyncMock(side_effect=lambda *args, **kwargs: (f"s3://{args[2]}", 10)),
    )


def _storage_event_id(call_execution_id: Any, call_id: str, url_type: str) -> str:
    name = f"futureagi:simulate-recording:{call_execution_id}:{call_id}:{url_type}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


def _read_input(
    call_execution: CallExecution, provider_call_id: str = "vapi-call", **kwargs: Any
) -> FetchAndPersistCallResultInput:
    values: dict[str, Any] = {
        "call_id": str(call_execution.pk),
        "provider_call_id": provider_call_id,
        "provider": "vapi",
        "call_type": CallType.INBOUND,
        "status": CallExecution.CallStatus.ANALYZING,
        "duration_seconds": 120,
    }
    values.update(kwargs)
    return FetchAndPersistCallResultInput(**values)


@pytest.mark.integration
class TestFetchAndPersistCallResultActivity:
    """Integration tests for fetch_and_persist_call_result activity."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("usage", "keep_existing"),
        [
            pytest.param(
                {"tts": {"characters": 200}, "stt": {"duration": 120}},
                False,
                id="updated-usage",
            ),
            pytest.param({}, True, id="removed-usage"),
            pytest.param({"stt": {"duration": 120}}, True, id="missing-stage"),
            pytest.param({"tts": {"model": "test-tts"}}, True, id="missing-quantity"),
            pytest.param({"tts": {"characters": 0}}, False, id="observed-zero"),
        ],
    )
    async def test_livekit_breakdown_uses_priced_usage(
        self, call_execution, usage, keep_existing
    ):
        from temporalio.testing import ActivityEnvironment

        from ee.voice.services.livekit import LivekitService
        from ee.voice.services.livekit.config import LiveKitConfig
        from ee.voice.services.livekit.pricing import calculate_call_costs
        from ee.voice.temporal.activities.voice_large import (
            fetch_and_persist_call_result,
        )
        from simulate.temporal.types.activities import FetchAndPersistCallResultInput

        row = CallExecution.objects.filter(pk=call_execution.pk)

        async def store_usage(snapshot):
            await row.aupdate(provider_call_data={"livekit": {"usage": snapshot}})

        initial = {"tts": {"characters": 100}}
        initial_cost = float(calculate_call_costs(initial)["tts"])
        existing = {"tts": {**initial["tts"], "cost": initial_cost}}
        await row.aupdate(
            provider_call_data={"livekit": {"usage": initial}},
            customer_cost_breakdown=existing,
        )
        extract_costs = LivekitService.extract_costs

        async def interleave_usage_updates(engine, call_id):
            # Recording extraction has finished. Only the cost read sees this usage.
            await store_usage(usage)
            costs = await extract_costs(engine, call_id)
            await store_usage({"tts": {"characters": 300}})
            return costs

        with (
            patch.object(LiveKitConfig, "from_env"),
            patch.object(LivekitService, "extract_costs", interleave_usage_updates),
        ):
            result = await ActivityEnvironment().run(
                fetch_and_persist_call_result,
                FetchAndPersistCallResultInput(
                    call_id=str(call_execution.pk),
                    provider_call_id="livekit-call",
                    status="COMPLETED",
                    provider="livekit",
                    call_type=CallType.INBOUND,
                ),
            )

        assert result.success, result.error
        await call_execution.arefresh_from_db()
        expected = calculate_call_costs(usage)
        breakdown = {
            stage: {**quantities, "cost": float(expected[stage])}
            for stage, quantities in usage.items()
        }
        assert call_execution.customer_cost_breakdown == (
            existing if keep_existing else breakdown
        )
        total_cents = round(float(expected["total"]) * 100)
        assert call_execution.cost_cents == total_cents
        assert call_execution.customer_cost_cents == total_cents
        for stage in ("stt", "tts", "llm"):
            assert getattr(call_execution, f"{stage}_cost_cents") == round(
                float(expected[stage]) * 100
            )
        assert call_execution.vapi_cost_cents == 0
        storage_cents = round(float(expected["storage"]) * 100, 4)
        assert call_execution.storage_cost_cents == storage_cents

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize("bulk_reset", [False, True], ids=["save", "bulk"])
    @pytest.mark.parametrize(
        ("usage", "status"),
        [
            pytest.param({}, CallExecution.CallStatus.FAILED, id="empty-usage"),
            pytest.param(
                {"stt": {"duration": 120}},
                CallExecution.CallStatus.CANCELLED,
                id="fewer-stages",
            ),
        ],
    )
    async def test_livekit_rerun_breakdown_is_attempt_scoped(
        self, call_execution, bulk_reset, usage, status
    ):
        from temporalio.testing import ActivityEnvironment

        from ee.voice.services.livekit import LivekitService
        from ee.voice.services.livekit.config import LiveKitConfig
        from ee.voice.services.livekit.pricing import calculate_call_costs
        from ee.voice.temporal.activities.voice_large import (
            fetch_and_persist_call_result,
        )
        from simulate.services.call_rerun import clear_call_for_rerun
        from simulate.temporal.types.activities import FetchAndPersistCallResultInput

        prior_usage = {
            "stt": {"duration": 60},
            "llm": {"prompt_tokens": 100, "completion_tokens": 50},
            "tts": {"characters": 200},
        }
        prior_costs = calculate_call_costs(prior_usage)
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.provider_call_data = {"livekit": {"usage": prior_usage}}
        call_execution.customer_cost_breakdown = {
            stage: {**quantities, "cost": float(prior_costs[stage])}
            for stage, quantities in prior_usage.items()
        }
        call_execution.customer_cost_cents = round(float(prior_costs["total"]) * 100)
        await call_execution.asave()

        if bulk_reset:
            call_execution.reset_to_default(save=False)
            await CallExecution.objects.abulk_update(
                [call_execution], [*CallExecution.RESET_FIELDS, "call_metadata"]
            )
        else:
            await sync_to_async(clear_call_for_rerun)(call_execution)
        await call_execution.arefresh_from_db()
        customer_cost_cents_after_reset = call_execution.customer_cost_cents
        await CallExecution.objects.filter(pk=call_execution.pk).aupdate(
            provider_call_data={"livekit": {"usage": usage}}
        )

        with (
            patch.object(LiveKitConfig, "from_env"),
            patch.object(LivekitService, "_create_api", return_value=AsyncMock()),
        ):
            result = await ActivityEnvironment().run(
                fetch_and_persist_call_result,
                FetchAndPersistCallResultInput(
                    call_id=str(call_execution.pk),
                    provider_call_id="livekit-rerun",
                    status=status,
                    provider="livekit",
                    call_type=CallType.INBOUND,
                ),
            )

        assert result.success, result.error
        await call_execution.arefresh_from_db()
        costs = calculate_call_costs(usage)
        assert call_execution.customer_cost_breakdown == (
            {
                stage: {**quantities, "cost": float(costs[stage])}
                for stage, quantities in usage.items()
            }
            or None
        )
        assert customer_cost_cents_after_reset is None

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_fetch_and_persist_call_result_updates_call_execution(
        self, call_execution
    ):
        """VAPI still reports the provider's own cost entries."""
        activity = _ee_voice_large().fetch_and_persist_call_result
        from ee.voice.services.types.voice import RecordingUrls
        from ee.voice.services.vapi_service import VapiService
        from simulate.temporal.types.activities import FetchAndPersistCallResultInput

        call_execution.provider_call_data = {
            "vapi": {
                # Costs come only from the stored payload of the requested call.
                "id": "vapi-call-123",
                "cost": 0.05,
                "costBreakdown": {"tts": 0.05},
                "costs": [{"type": "voice", "characters": 100, "cost": 0.05}],
            }
        }
        await call_execution.asave(update_fields=["provider_call_data"])
        with (
            patch.dict(os.environ, {"VAPI_API_KEY": "test-key"}),
            patch.object(
                VapiService, "fetch_and_store_call_data", return_value=(1, True, True)
            ),
            patch.object(
                VapiService,
                "extract_and_persist_recordings",
                return_value=RecordingUrls(),
            ),
        ):
            result = await _result_read_env().run(
                activity,
                FetchAndPersistCallResultInput(
                    call_id=str(call_execution.id),
                    provider_call_id="vapi-call-123",
                    status="COMPLETED",
                    provider="vapi",
                    call_type=CallType.INBOUND,
                ),
            )

        assert result.success, result.error
        assert result.message_count == 1
        assert result.has_agent_message is True
        assert result.has_customer_message is True
        assert result.verified_provider_call_id == "vapi-call-123"
        await call_execution.arefresh_from_db()
        assert call_execution.customer_cost_breakdown == {
            "tts": {"characters": 100, "cost": 0.05}
        }
        assert call_execution.customer_cost_cents == call_execution.tts_cost_cents == 5

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("read_result", "attempts"),
        [
            (401, 1),
            (403, 1),
            (404, 1),
            (408, 3),
            (500, 3),
            pytest.param(302, 1, id="redirect"),
            pytest.param(_http_error(403), 1, id="http-403"),
            pytest.param(_http_error(429), 3, id="http-429"),
            pytest.param(ReadTimeout(), 3, id="read-timeout"),
            pytest.param(OSError("TLS CA bundle not found"), 3, id="tls-ca"),
            pytest.param(b"{", 1, id="malformed-json"),
            pytest.param(b"[]", 1, id="malformed-shape"),
            pytest.param(b'{"status":"ended"}', 1, id="missing-call-id"),
            pytest.param(b'{"id":"other-call"}', 1, id="other-call-id"),
            pytest.param(
                b'{"id":"vapi-call",'
                b'"artifact":{"messages":[{"role":"user","message":{"text":"hi"}}]}}',
                1,
                id="non-string-message",
            ),
            pytest.param(KeyError("call"), 1, id="malformed-missing-key"),
            pytest.param(TypeError("bad type"), 1, id="malformed-wrong-type"),
            pytest.param(AttributeError("no attr"), 1, id="malformed-no-attr"),
        ],
    )
    async def test_failed_vapi_read_raises_before_storing_artifacts(
        self, call_execution, read_result, attempts, temporal_test_server_options
    ):
        from temporalio.client import WorkflowFailureError
        from temporalio.exceptions import ActivityError, ApplicationError
        from temporalio.testing import WorkflowEnvironment
        from temporalio.worker import UnsandboxedWorkflowRunner, Worker

        activity = _ee_voice_large().fetch_and_persist_call_result
        from ee.voice.services.vapi_service import VapiService

        response = Response()
        response.status_code = read_result if isinstance(read_result, int) else 200
        response._content = (
            read_result if isinstance(read_result, bytes) else b"Provider response"
        )
        error = read_result if isinstance(read_result, Exception) else None
        original_status = call_execution.status
        queue = f"vapi-read-{uuid.uuid4()}"
        async with await WorkflowEnvironment.start_time_skipping(
            **temporal_test_server_options
        ) as env:
            async with Worker(
                env.client,
                task_queue=queue,
                workflows=[VapiCallReadWorkflow],
                activities=[activity],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                with (
                    patch.dict(os.environ, {"VAPI_API_KEY": "test-key"}),
                    patch.object(
                        VapiService,
                        "_make_api_request_with_retry",
                        return_value=response,
                        side_effect=error,
                    ) as read,
                    pytest.raises(WorkflowFailureError) as failed,
                ):
                    await env.client.execute_workflow(
                        VapiCallReadWorkflow.run,
                        FetchAndPersistCallResultInput(
                            call_id=str(call_execution.pk),
                            provider_call_id="vapi-call",
                            provider="vapi",
                            call_type=CallType.INBOUND,
                            status=CallExecution.CallStatus.ANALYZING,
                            duration_seconds=120,
                        ),
                        id=queue,
                        task_queue=queue,
                    )

        assert read.call_count == attempts
        assert isinstance(failed.value.cause, ActivityError)
        cause = failed.value.cause.cause
        assert isinstance(cause, ApplicationError)
        assert cause.type == "VapiCallDataFetchError"
        assert cause.non_retryable is (attempts == 1)
        assert cause.message == "VAPI call data unavailable."
        assert cause.cause is None
        await call_execution.arefresh_from_db()
        # A failed read writes nothing; the workflow stores the monitored
        # duration at ANALYZING, before the read.
        assert call_execution.status == original_status
        assert call_execution.duration_seconds is None
        assert call_execution.provider_call_data is None
        assert call_execution.service_provider_call_id is None
        assert not await call_execution.transcripts.aexists()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_incomplete_recordings_are_recorded_and_the_call_still_persists(
        self, call_execution
    ):
        """LiveKit tracks that ffmpeg could not cut: the activity saves the
        stereo recording and the recording_error the engine stored, returns
        the error, and still persists costs and the call status."""
        fetch_and_persist_call_result = _ee_voice_large().fetch_and_persist_call_result
        from ee.voice.services.types.voice import RecordingUrls
        from simulate.temporal.types.activities import FetchAndPersistCallResultInput
        from tfc.temporal.common.heartbeat import Heartbeater

        error = {
            "code": "ffmpeg_unavailable",
            "message": "ffmpeg is not installed in this backend image, so call "
            "recording channel split is unavailable.",
            "tracks": ["assistant", "customer", "mono"],
        }
        stereo = "https://media/call-recordings/c/t_stereo_recording.mp3"
        # What the engine stored on the call while this activity held an
        # older copy of it.
        engine_data = {
            "livekit": {
                "egress_id": "EG_1",
                "recording": {"stereo": stereo},
                "recording_error": error,
            }
        }
        create_call = await sync_to_async(CreateCallExecution.objects.create)(
            phone_number_id=VAPI_PHONE_NUMBER_ID,
            to_number="+1234567890",
            system_prompt="prompt",
            metadata={},
            voice_settings={},
            call_execution=call_execution,
            status=CreateCallExecution.CallStatus.ONGOING,
        )

        async def extract_recordings(call_id):
            await CallExecution.objects.filter(pk=call_id).aupdate(
                stereo_recording_url=stereo,
                recording_available=True,
                provider_call_data=engine_data,
            )
            return RecordingUrls(
                stereo_recording_url=stereo,
                provider_call_data=engine_data,
                recording_fields_persisted=True,
                error=error,
            )

        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.heartbeat"),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch(
                "ee.voice.services.voice_service_manager.VoiceServiceManager"
            ) as mock_vsm_class,
        ):
            mock_vsm = MagicMock()
            mock_vsm.fetch_and_store_call_data = AsyncMock(return_value=(2, True, True))
            mock_vsm.extract_and_persist_recordings = extract_recordings
            mock_vsm.extract_costs = AsyncMock(
                return_value=MagicMock(
                    total=0.25,
                    stt=None,
                    llm=None,
                    tts=None,
                    transport=None,
                    storage=None,
                )
            )
            mock_vsm_class.return_value = mock_vsm

            result = await fetch_and_persist_call_result(
                FetchAndPersistCallResultInput(
                    call_id=str(call_execution.id),
                    provider_call_id="lk-call-1",
                    status="COMPLETED",
                    provider="livekit",
                    call_type=CallType.INBOUND,
                )
            )

        assert result.success is True
        assert result.recording_error == error
        await sync_to_async(call_execution.refresh_from_db)()
        assert call_execution.stereo_recording_url == stereo
        assert call_execution.recording_available is True
        assert call_execution.recording_url in (None, "")
        assert call_execution.provider_call_data["livekit"]["recording_error"] == error
        assert call_execution.cost_cents == 25
        await sync_to_async(create_call.refresh_from_db)()
        assert create_call.status == CreateCallExecution.CallStatus.COMPLETED

    @pytest.mark.parametrize(
        "phase",
        [
            "cleanup_wait",
            "split_wait",
            "split_cas",
            "retry",
            "retry_detached",
            "preexisting_mono_failure",
        ],
    )
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_alk_upload_keeps_playback_through_recording_activity(
        self, call_execution, auth_client, phase
    ):
        import hashlib

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.db.models.query import QuerySet

        activity_module = _ee_voice_large()
        from livekit.protocol.egress import EgressStatus

        from ee.voice.services.livekit.service import LivekitService
        from ee.voice.services.types.voice import CostBreakdown
        from simulate.serializers.test_execution import CallExecutionDetailSerializer
        from simulate.temporal.types.activities import FetchAndPersistCallResultInput
        from tfc.temporal.common.heartbeat import Heartbeater

        call_id = str(call_execution.pk)
        room = f"call_{call_id}"
        source = {"call_id": call_id, "egress_id": "EG_1"}
        tracks = {
            k: f"https://media/{k}"
            for k in ("stereo", "combined", "assistant", "customer")
        }
        partial_first = phase in ("retry", "retry_detached")
        retrying = False
        cleanup_only = phase == "cleanup_wait"
        lk = {"egress_id": "EG_1", "recording_files": ["raw/one.ogg"]}
        lk.update(
            recording_source=source,
            recording=tracks if cleanup_only else {"stereo": tracks["stereo"]},
        )
        preexisting = phase == "preexisting_mono_failure"
        if preexisting:
            del lk["recording"], lk["recording_source"]
        await CallExecution.objects.filter(pk=call_id).aupdate(
            provider_call_data={"livekit": lk},
            call_metadata={"external_runner": "alk"},
            recording_url=tracks["combined"] if cleanup_only else None,
            stereo_recording_url=None if preexisting else tracks["stereo"],
            recording_available=not preexisting,
        )
        objects = {"raw/one.ogg": b"A"}
        audio = b"RIFF-independent-upload-B"
        url_b = "https://media/alk/B.wav"

        def put_object(*, object_name, data, **_kwargs):
            objects[object_name] = data.read()

        @sync_to_async
        def upload_b():
            response = auth_client.post(
                f"/simulate/api/alk-simulate/call-executions/{call_id}/recording/",
                {"file": SimpleUploadedFile("B.wav", audio, content_type="audio/wav")},
                format="multipart",
            )
            assert response.status_code == 200, response.content
            assert response.json()["result"]["recording_url"] == url_b

        info = MagicMock(
            room_name=room,
            egress_id="EG_1",
            status=EgressStatus.EGRESS_COMPLETE,
            file_results=[MagicMock(filename="raw/one.ogg")],
        )

        async def poll(*_args):
            if phase == "split_wait" or (partial_first and not retrying):
                await upload_b()
            return info

        async def list_egress(_request):
            await upload_b()
            return MagicMock(items=[info])

        def split(_config, _key, destination, _args):
            if partial_first and not retrying and "_customer_" in destination:
                raise OSError("customer track unavailable")
            for k in ("stereo", "assistant", "customer"):
                if f"_{k}_" in destination:
                    return tracks[k]
            if preexisting:
                raise OSError("mono unavailable")
            return tracks["combined"]

        writes = []
        real_update = QuerySet.aupdate

        async def at_predicate(query, **changes):
            # The queryset already contains the service's WHERE clause. Let
            # the endpoint commit B, then execute the actual conditional SQL.
            if query.model is not CallExecution or "provider_call_data" not in changes:
                return await real_update(query, **changes)
            if phase == "split_cas" and not writes:
                await upload_b()
            count = await real_update(query, **changes)
            writes.append((set(changes), count))
            return count

        api = AsyncMock()
        api.egress.list_egress.side_effect = list_egress
        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.heartbeat"),
            patch.object(Heartbeater, "__aenter__", new=AsyncMock()),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client"
            ) as storage,
            patch(
                "simulate.services.alk_simulate_ingestion.get_object_url",
                return_value=url_b,
            ),
            patch("ee.voice.services.livekit.service.LiveKitConfig.from_env"),
            patch.object(LivekitService, "_create_api", return_value=api),
            patch(
                "ee.voice.services.livekit.recording.poll_egress_completion", new=poll
            ),
            patch(
                "ee.voice.services.livekit.recording.stream_egress_to_s3",
                side_effect=split,
            ) as stream,
            patch(
                "ee.voice.services.livekit.recording.delete_egress_recording",
                side_effect=lambda _config, key: objects.pop(key),
            ) as delete,
            patch.object(QuerySet, "aupdate", new=at_predicate),
            patch(
                "ee.voice.services.voice_service_manager.VoiceServiceManager"
            ) as manager,
        ):
            storage.return_value.put_object.side_effect = put_object
            service = LivekitService()
            voice = manager.return_value
            voice.fetch_and_store_call_data = AsyncMock(return_value=(2, True, True))
            voice.extract_and_persist_recordings = (
                service.extract_and_persist_recordings
            )
            voice.extract_costs = AsyncMock(return_value=CostBreakdown(total=0.25))
            request = FetchAndPersistCallResultInput(
                call_id=call_id,
                provider_call_id=room,
                status="COMPLETED",
                provider="livekit",
                call_type=CallType.INBOUND,
            )
            if preexisting:
                await upload_b()
            result = await activity_module.fetch_and_persist_call_result(request)
            if preexisting:
                assert result.success and result.recording_error["tracks"] == ["mono"]
                await call_execution.arefresh_from_db()
                stored = call_execution.provider_call_data["livekit"]
                assert stored.get("recording") == {
                    k: v for k, v in tracks.items() if k != "combined"
                }
                assert stored.get("recording_error") == result.recording_error
                assert stored["verified_recording_tracks"] == {
                    k: {**source, "url": v} for k, v in stored["recording"].items()
                }
                receipt = call_execution.call_metadata["alk_recording_artifacts"][
                    "combined"
                ]
                assert receipt["recording_url"] == call_execution.recording_url == url_b
                assert call_execution.stereo_recording_url == tracks["stereo"]
                assert call_execution.recording_available
                assert objects == {"raw/one.ogg": b"A", receipt["object_key"]: audio}
                delete.assert_not_called()
                return
            if partial_first:
                assert result.success
                assert result.recording_error["tracks"] == ["customer"]
                delete.assert_not_called()
                await call_execution.arefresh_from_db()
                partial = call_execution.provider_call_data["livekit"]
                assert partial["recording_source"] == source
                assert partial["recording"] == {
                    k: v for k, v in tracks.items() if k != "customer"
                }
                assert call_execution.recording_url == url_b
                receipt = call_execution.call_metadata["alk_recording_artifacts"][
                    "combined"
                ]
                if phase == "retry_detached":
                    # The receipt for B does not own another column value.
                    await CallExecution.objects.filter(pk=call_id).aupdate(
                        recording_url="https://media/other"
                    )
                stream.reset_mock()
                retrying = True
                result = await activity_module.fetch_and_persist_call_result(request)
                stream.assert_called_once()
                assert "_customer_" in stream.call_args.args[2]

        assert result.success and result.recording_error is None
        delete.assert_called_once_with(service.config, "raw/one.ogg")
        assert writes[-1] == ({"provider_call_data"}, 1)
        if cleanup_only:
            assert writes == [({"provider_call_data"}, 1)] * 2  # intent, confirmation
        elif partial_first:
            assert [count for _, count in writes] == [1, 1, 1]
        else:
            counts = [count for _, count in writes]
            assert counts == ([0, 1, 1] if phase == "split_cas" else [1, 1])
            assert "recording_url" not in writes[-2][0]
        await call_execution.arefresh_from_db()
        stored = call_execution.provider_call_data["livekit"]
        assert stored["egress_id"] == "EG_1" and stored["recording_source"] == source
        assert stored["recording"] == tracks and stored["recording_cleanup_success"]
        assert stored["recording_files"] == ["raw/one.ogg"]
        playback = "https://media/other" if phase == "retry_detached" else url_b
        assert call_execution.recording_url == playback
        assert call_execution.recording_available
        assert call_execution.stereo_recording_url == tracks["stereo"]
        artifact = call_execution.call_metadata["alk_recording_artifacts"]["combined"]
        if partial_first:
            assert artifact == receipt
        assert artifact["recording_url"] == url_b
        assert artifact["sha256"] == hashlib.sha256(audio).hexdigest()
        assert objects == {artifact["object_key"]: audio}
        serialize = sync_to_async(CallExecutionDetailSerializer().get_recordings)
        recordings = await serialize(call_execution)
        assert recordings["combined"] == playback
        assert recordings["stereo"] == tracks["stereo"]

    @pytest.fixture
    def recording_activity(self, call_execution):
        """Real row and activity writes; replace the provider and object-store I/O."""
        from types import SimpleNamespace

        activity_module = _ee_voice_large()
        from livekit.protocol.egress import EgressStatus

        from ee.voice.services.livekit.service import LivekitService
        from ee.voice.services.types.voice import CostBreakdown
        from simulate.temporal.types.activities import FetchAndPersistCallResultInput
        from tfc.temporal.common.heartbeat import Heartbeater

        call_id = str(call_execution.pk)
        room = f"call_{call_id}"
        call_execution.service_provider_call_id = room
        call_execution.provider_call_data = {"livekit": {"egress_id": "EG_1"}}
        call_execution.save(
            update_fields=["service_provider_call_id", "provider_call_data"]
        )
        info = MagicMock(
            room_name=room,
            egress_id="EG_1",
            status=EgressStatus.EGRESS_COMPLETE,
            file_results=[MagicMock(filename="raw/one.ogg")],
        )
        api = AsyncMock()
        api.egress.list_egress.return_value = MagicMock(items=[info])
        request = FetchAndPersistCallResultInput(
            call_id=call_id,
            provider_call_id=room,
            status="COMPLETED",
            provider="livekit",
            call_type=CallType.INBOUND,
        )
        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.heartbeat"),
            patch.object(Heartbeater, "__aenter__", new=AsyncMock()),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch("ee.voice.services.livekit.service.LiveKitConfig.from_env"),
            patch.object(LivekitService, "_create_api", return_value=api),
            patch(
                "ee.voice.services.livekit.recording.poll_egress_completion",
                new_callable=AsyncMock,
                return_value=info,
            ) as poll,
            patch(
                "ee.voice.services.livekit.recording.stream_egress_to_s3",
                side_effect=lambda _c, _k, dest, _a: f"https://media/{dest}",
            ) as stream,
            patch(
                "ee.voice.services.livekit.recording.delete_egress_recording"
            ) as delete,
            patch(
                "ee.voice.services.voice_service_manager.VoiceServiceManager"
            ) as manager,
        ):
            voice = manager.return_value
            service = LivekitService()
            voice.engine = service
            voice.fetch_and_store_call_data = AsyncMock(return_value=(2, True, True))
            voice.extract_and_persist_recordings = (
                service.extract_and_persist_recordings
            )
            voice.extract_costs = AsyncMock(return_value=CostBreakdown())
            yield SimpleNamespace(
                run=lambda: activity_module.fetch_and_persist_call_result(request),
                voice=voice,
                api=api,
                info=info,
                poll=poll,
                stream=stream,
                delete=delete,
            )

    async def _roll_to_second_egress(self, call, io):
        assert (await io.run()).recording_error is None
        await call.arefresh_from_db()
        lk = call.provider_call_data["livekit"]
        first = dict(lk["recording"])
        # Simulate the upgrade from a valid single map. Its recorded source,
        # not the egress currently advertised by the webhook, identifies E1.
        lk.pop("recording_history", None)
        lk.pop("recording_scope", None)
        lk["egress_id"] = io.info.egress_id = "EG_2"
        io.info.file_results[0].filename = "raw/two.ogg"
        await call.asave(update_fields=["provider_call_data"])
        io.delete.reset_mock()
        return first

    @pytest.mark.parametrize("timeout", [False, True])
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_rollover_preserves_unreplaced_tracks(
        self, call_execution, recording_activity, timeout, organization, workspace
    ):
        from simulate.serializers.test_execution import CallExecutionDetailSerializer
        from simulate.temporal.activities.xl import _build_transcript_data

        io = recording_activity
        first = await self._roll_to_second_egress(call_execution, io)
        if timeout:
            io.poll.return_value = None
        io.stream.side_effect = lambda _c, _key, dest, _args: (
            "https://media/stereo-two" if "_stereo_" in dest else None
        )
        result = await io.run()
        assert result.success and result.recording_error["tracks"] == (
            ["assistant", "customer", "mono", "stereo"]
            if timeout
            else ["assistant", "customer", "mono"]
        )
        io.delete.assert_not_called()
        await call_execution.arefresh_from_db()
        lk = call_execution.provider_call_data["livekit"]
        second = {} if timeout else {"stereo": "https://media/stereo-two"}
        assert lk["recording"] == {**first, **second}
        history = lk["recording_history"]
        assert history["EG_1"]["tracks"] == first
        for egress, entry in history.items():
            assert entry["source"] == {
                "organization_id": str(organization.pk),
                "workspace_id": str(workspace.pk),
                "call_id": str(call_execution.pk),
                "egress_id": egress,
            }
        assert history.get("EG_2", {}).get("tracks", {}) == second
        detail = await sync_to_async(CallExecutionDetailSerializer().get_recordings)(
            call_execution
        )
        inputs = await sync_to_async(_build_transcript_data)(call_execution)
        for kind in first:
            url = lk["recording"][kind]
            receipt = lk["verified_recording_tracks"][kind]
            assert receipt == {
                "call_id": str(call_execution.pk),
                "egress_id": "EG_2" if kind in second else "EG_1",
                "url": url,
            }
            assert detail[kind] == url
            if kind in ("assistant", "customer"):
                assert lk[f"{kind}_recording_url"] == inputs[f"{kind}_recording"] == url

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_rollover_success_retries_cas_after_failed_peer(
        self, call_execution, recording_activity
    ):
        from django.db.models.query import QuerySet

        io = recording_activity
        first = await self._roll_to_second_egress(call_execution, io)
        update = QuerySet.aupdate
        produced = {}

        async def interleave(query, **changes):
            lk = (changes.get("provider_call_data") or {}).get("livekit", {})
            if (
                not produced
                and (lk.get("recording_source") or {}).get("egress_id") == "EG_2"
            ):
                produced.update(lk["recording"])
                io.poll.return_value = None
                failed = await io.run()
                assert failed.success and len(failed.recording_error["tracks"]) == 4
                matched = await update(query, **changes)
                assert matched == 0
                return matched
            return await update(query, **changes)

        with patch.object(QuerySet, "aupdate", new=interleave):
            result = await io.run()
        assert result.success and result.recording_error is None
        await call_execution.arefresh_from_db()
        lk = call_execution.provider_call_data["livekit"]
        assert len(produced) == 4 and lk["recording"] == produced
        assert lk["recording_history"]["EG_1"]["tracks"] == first
        assert lk["recording_history"]["EG_2"]["tracks"] == produced
        assert lk["recording_cleanup_success"]["recording"] == produced
        io.delete.assert_called_once()
        assert io.delete.call_args.args[1] == "raw/two.ogg"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_preupgrade_json_only_handoff_repairs_empty_playback(
        self, call_execution, recording_activity
    ):
        from simulate.serializers.test_execution import CallExecutionDetailSerializer

        io = recording_activity
        legacy = {
            k: f"https://legacy/{k}"
            for k in ("combined", "stereo", "assistant", "customer")
        }
        lk = call_execution.provider_call_data["livekit"]
        lk.update(recording=legacy, recording_files=["untrusted/file.ogg"])
        await CallExecution.objects.filter(pk=call_execution.pk).aupdate(
            provider_call_data=call_execution.provider_call_data,
            recording_url=None,
            stereo_recording_url=None,
            recording_available=False,
        )
        result = await io.run()
        assert result.success and result.recording_error is None
        io.poll.assert_awaited_once()
        assert io.stream.call_count == 4
        assert {c.args[1] for c in io.stream.call_args_list} == {"raw/one.ogg"}
        await call_execution.arefresh_from_db()
        lk = call_execution.provider_call_data["livekit"]
        tracks = lk["recording_history"]["EG_1"]["tracks"]
        assert tracks == lk["recording"] and not set(legacy.values()).intersection(
            tracks.values()
        )
        assert call_execution.recording_available
        assert call_execution.recording_url == tracks["combined"]
        assert call_execution.stereo_recording_url == tracks["stereo"]
        serializer = CallExecutionDetailSerializer()
        detail = await sync_to_async(serializer.get_recordings)(call_execution)
        assert all(detail[k] == v for k, v in tracks.items())
        assert (
            serializer.fields["audio_url"].get_attribute(call_execution)
            == tracks["combined"]
        )

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_acknowledged_delete_replays_without_listing(
        self, call_execution, recording_activity
    ):
        import asyncio

        from django.db.models.query import QuerySet

        io = recording_activity
        objects = {"raw/one.ogg"}
        io.delete.side_effect = lambda _config, key: objects.discard(key)
        update = QuerySet.aupdate

        async def stop_before_confirmation(query, **changes):
            lk = (changes.get("provider_call_data") or {}).get("livekit", {})
            if lk.get("recording_cleanup_success"):
                assert not objects
                raise asyncio.CancelledError
            return await update(query, **changes)

        with patch.object(QuerySet, "aupdate", new=stop_before_confirmation):
            with pytest.raises(asyncio.CancelledError):
                await io.run()
        await call_execution.arefresh_from_db()
        before = call_execution.provider_call_data["livekit"]
        assert not before.get("recording_cleanup_success")
        playback = (call_execution.recording_url, call_execution.stereo_recording_url)
        io.api.egress.list_egress.return_value = MagicMock(items=[])
        replay = await io.run()
        assert replay.success and replay.recording_error is None
        io.api.egress.list_egress.assert_not_awaited()
        assert [c.args[1] for c in io.delete.call_args_list] == ["raw/one.ogg"] * 2
        await call_execution.arefresh_from_db()
        after = call_execution.provider_call_data["livekit"]
        assert (
            after["recording_cleanup_success"]["recording"]
            == before["recording"]
            == after["recording"]
        )
        assert playback == (
            call_execution.recording_url,
            call_execution.stereo_recording_url,
        )
        assert call_execution.recording_available

    @pytest.mark.parametrize(
        "outcome",
        ["empty", "lookup_error", "error_cas", "contention", "changed_map", "unsigned"],
    )
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_pending_listing_rechecks_peer_intent(
        self, call_execution, recording_activity, outcome
    ):
        import asyncio

        from django.db.models.query import QuerySet

        io = recording_activity
        tracks = {
            k: f"https://media/{k}"
            for k in ("combined", "stereo", "assistant", "customer")
        }
        lk = call_execution.provider_call_data["livekit"]
        lk.update(
            recording=tracks,
            recording_source={"call_id": str(call_execution.pk), "egress_id": "EG_1"},
        )
        await call_execution.asave(update_fields=["provider_call_data"])
        objects = {"raw/one.ogg"}
        io.delete.side_effect = lambda _config, key: objects.discard(key)
        update = QuerySet.aupdate

        async def interrupt_confirmation(query, **changes):
            if (
                changes.get("provider_call_data", {})
                .get("livekit", {})
                .get("recording_cleanup_success")
            ):
                assert not objects
                raise asyncio.CancelledError
            return await update(query, **changes)

        async def install_peer_intent():
            # B lists successfully, installs its intent and deletes the object,
            # then loses the acknowledgement before the real ORM confirmation.
            io.api.egress.list_egress.side_effect = None
            with patch.object(QuerySet, "aupdate", new=interrupt_confirmation):
                with pytest.raises(asyncio.CancelledError):
                    await io.run()
            await call_execution.arefresh_from_db()
            pending = call_execution.provider_call_data["livekit"]
            assert pending["recording_cleanup_intent"] and not pending.get(
                "recording_cleanup_success"
            )
            if outcome == "changed_map":
                pending["recording"]["customer"] = "https://media/replacement"
            elif outcome == "unsigned":
                pending["recording_cleanup_intent"] = "unsigned-example"
            if outcome in ("changed_map", "unsigned"):
                await call_execution.asave(update_fields=["provider_call_data"])

        async def peer_during_listing(_request):
            if outcome not in ("error_cas", "contention"):
                await install_peer_intent()
            if outcome == "lookup_error":
                raise TimeoutError
            return MagicMock(items=[])

        misses = 0

        async def peer_at_error_write(query, **changes):
            nonlocal misses
            pending = changes.get("provider_call_data", {}).get("livekit", {})
            if outcome == "contention" and pending.get("recording_error"):
                misses += 1
                assert misses <= 3
                await call_execution.arefresh_from_db()
                call_execution.provider_call_data["peer_revision"] = misses
                await call_execution.asave(update_fields=["provider_call_data"])
                matched = await update(query, **changes)
                assert matched == 0
                return matched
            if outcome == "error_cas" and pending.get("recording_error"):
                await install_peer_intent()
                matched = await update(query, **changes)
                assert matched == 0
                return matched
            return await update(query, **changes)

        io.api.egress.list_egress.side_effect = peer_during_listing
        with patch.object(QuerySet, "aupdate", new=peer_at_error_write):
            result = await io.run()
        assert result.success
        await call_execution.arefresh_from_db()
        stored = call_execution.provider_call_data["livekit"]
        if outcome == "contention":
            assert misses == 3 and io.api.egress.list_egress.await_count == 1
            io.delete.assert_not_called()
            assert result.recording_error["code"] == "recording_source_changed"
            assert not stored.get("recording_error") and not stored.get(
                "recording_cleanup_success"
            )
            return
        assert io.api.egress.list_egress.await_count == 2
        if outcome in ("changed_map", "unsigned"):
            io.delete.assert_called_once()
            assert not stored.get("recording_cleanup_success")
            if outcome == "changed_map":
                assert result.recording_error["code"] == "recording_source_changed"
                assert stored["recording"]["customer"] == "https://media/replacement"
                assert not stored.get("recording_error")
            else:
                assert result.recording_error == stored["recording_error"]
                assert result.recording_error["code"] == "recording_cleanup_failed"
        else:
            assert [c.args[1] for c in io.delete.call_args_list] == ["raw/one.ogg"] * 2
            assert result.recording_error is None and not stored.get("recording_error")
            assert stored["recording_cleanup_success"]["recording"] == tracks

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_delete_ack_cannot_confirm_a_changed_map(
        self, call_execution, recording_activity
    ):
        io = recording_activity

        def replace_customer_before_ack(_config, _key):
            current = CallExecution.objects.get(pk=call_execution.pk)
            lk = current.provider_call_data["livekit"]
            assert lk["recording_cleanup_intent"] and not lk.get(
                "recording_cleanup_success"
            )
            url = "https://media/peer-customer"
            lk["recording"]["customer"] = lk["customer_recording_url"] = url
            lk["verified_recording_tracks"]["customer"]["url"] = url
            lk["recording_history"]["EG_1"]["tracks"]["customer"] = url
            current.save(update_fields=["provider_call_data"])

        io.delete.side_effect = replace_customer_before_ack
        result = await io.run()
        io.delete.assert_called_once()
        assert (
            result.success
            and result.recording_error["code"] == "recording_source_changed"
        )
        await call_execution.arefresh_from_db()
        lk = call_execution.provider_call_data["livekit"]
        assert "recording_cleanup_success" not in lk
        assert lk["recording"]["customer"] == "https://media/peer-customer"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_sip_vapi_combined_survives_stereo_only_retry(
        self, call_execution, recording_activity
    ):
        from ee.voice.services.types.voice import CustomerMetrics
        from ee.voice.temporal.activities.voice_xl import fetch_client_call_data
        from simulate.serializers.test_execution import CallExecutionDetailSerializer
        from simulate.temporal.types.activities import FetchClientCallInput

        io = recording_activity
        stereo, client = "https://media/stereo", "https://media/vapi-combined"
        io.stream.side_effect = lambda _c, _k, dest, _a: (
            stereo if "_stereo_" in dest else None
        )
        first = await io.run()
        assert first.success and first.recording_error["tracks"] == [
            "assistant",
            "customer",
            "mono",
        ]
        raw = {"artifact": {"recording": {"mono": {"combinedUrl": client}}}}
        io.voice.find_client_call.return_value = "vapi-inbound-call"
        io.voice.get_customer_metrics.return_value = CustomerMetrics()
        io.voice.get_recording_urls.return_value = {}
        io.voice.get_call_async = AsyncMock(
            return_value=MagicMock(
                raw_log={"vapi": raw},
                recording_url=client,
                recording_available=True,
                analysis_data=None,
                summary=None,
                ended_reason=None,
                log_url=None,
                transcript_available=False,
            )
        )
        fetched = await fetch_client_call_data(
            FetchClientCallInput(call_id=str(call_execution.pk))
        )
        assert fetched.success, fetched.error
        retry = await io.run()
        assert retry.success and retry.recording_error == first.recording_error
        await call_execution.arefresh_from_db()
        assert (
            call_execution.recording_url == client
            and call_execution.recording_available
        )
        recordings = await sync_to_async(
            CallExecutionDetailSerializer().get_recordings
        )(call_execution)
        assert recordings["combined"] == client and recordings["stereo"] == stereo
        assert call_execution.provider_call_data["livekit"]["recording"] == {
            "stereo": stereo
        }
        io.delete.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_empty_map_keeps_direct_speaker_refs(
        self, call_execution, recording_activity
    ):
        io = recording_activity
        speakers = {
            f"{kind}_recording_url": f"https://legacy/{kind}"
            for kind in ("assistant", "customer")
        }
        call_execution.provider_call_data["livekit"].update(recording={}, **speakers)
        await call_execution.asave(update_fields=["provider_call_data"])
        io.stream.side_effect = FileNotFoundError
        result = await io.run()
        assert result.success and len(result.recording_error["tracks"]) == 4
        await call_execution.arefresh_from_db()
        stored = call_execution.provider_call_data["livekit"]
        assert all(stored.get(k) == v for k, v in speakers.items())
        assert not stored["recording"] and not stored.get("verified_recording_tracks")
        assert not stored.get("recording_source")
        io.delete.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_split_adopts_confirmed_peer_and_empty_listing_replay(
        self, call_execution, recording_activity
    ):
        io = recording_activity
        peer = []

        async def finish_peer(*_args):
            io.poll.side_effect = None
            result = await io.run()
            assert result.success and result.recording_error is None
            await call_execution.arefresh_from_db()
            peer.append(call_execution.provider_call_data["livekit"].copy())
            io.stream.side_effect = FileNotFoundError
            io.delete.side_effect = TimeoutError
            return io.info

        io.poll.side_effect = finish_peer
        outer = await io.run()
        assert outer.success and outer.recording_error is None
        io.api.egress.list_egress.return_value = MagicMock(items=[])
        replay = await io.run()
        assert replay.success and replay.recording_error is None
        io.api.egress.list_egress.assert_not_awaited()
        io.delete.assert_called_once()
        await call_execution.arefresh_from_db()
        stored = call_execution.provider_call_data["livekit"]
        assert stored == peer[0] and stored["recording_cleanup_success"]
        assert "recording_error" not in stored and len(stored["recording"]) == 4

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_successful_split_persists_after_peer_records_only_failures(
        self, call_execution, recording_activity
    ):
        from django.db.models.query import QuerySet

        io = recording_activity
        source = {"call_id": str(call_execution.pk), "egress_id": "EG_1"}
        expected = {}
        real_update = QuerySet.aupdate

        async def finish_peer_before_split_write(queryset, **changes):
            lk = (changes.get("provider_call_data") or {}).get("livekit", {})
            if (
                queryset.model is CallExecution
                and not expected
                and lk.get("recording_source") == source
            ):
                expected.update(lk["recording"])
                assert set(expected) == {"combined", "stereo", "assistant", "customer"}
                # The outer uploads have finished but their first CAS has not run.
                # A peer poll timeout commits an empty map and no track claims.
                io.poll.return_value = None
                peer = await io.run()
                assert peer.success and peer.recording_error["tracks"] == [
                    "assistant",
                    "customer",
                    "mono",
                    "stereo",
                ]
                await call_execution.arefresh_from_db()
                failed = call_execution.provider_call_data["livekit"]
                assert (
                    failed["egress_id"] == source["egress_id"]
                    and failed["recording"] == {}
                )
                assert failed["recording_error"] == peer.recording_error
                assert (
                    "verified_recording_tracks" not in failed
                    and "recording_source" not in failed
                )
                io.delete.assert_not_called()
                matched = await real_update(queryset, **changes)
                assert matched == 0
                return matched
            return await real_update(queryset, **changes)

        with patch.object(QuerySet, "aupdate", new=finish_peer_before_split_write):
            outer = await io.run()
        assert outer.success and outer.recording_error is None
        await call_execution.arefresh_from_db()
        stored = call_execution.provider_call_data["livekit"]
        assert (
            expected
            and stored["recording"] == expected
            and stored["recording_source"] == source
        )
        assert stored["verified_recording_tracks"] == {
            kind: {**source, "url": url} for kind, url in expected.items()
        }
        assert "recording_error" not in stored
        io.delete.assert_called_once()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_changed_complete_map_cannot_reuse_cleanup_confirmation(
        self, call_execution, recording_activity
    ):
        io = recording_activity
        assert (await io.run()).success
        await call_execution.arefresh_from_db()
        lk = call_execution.provider_call_data["livekit"]
        assert lk["recording_cleanup_success"]
        replacement = "https://media/replaced-customer"
        lk["recording"]["customer"] = replacement
        lk["verified_recording_tracks"]["customer"]["url"] = replacement
        lk["customer_recording_url"] = replacement
        await call_execution.asave(update_fields=["provider_call_data"])
        io.api.egress.list_egress.return_value = MagicMock(items=[])
        result = await io.run()
        assert (
            result.success
            and result.recording_error["code"] == "recording_cleanup_failed"
        )
        io.api.egress.list_egress.assert_awaited_once()
        io.delete.assert_called_once()  # initial deletion only
        await call_execution.arefresh_from_db()
        stored = call_execution.provider_call_data["livekit"]
        assert stored["recording_error"] == result.recording_error
        assert "recording_cleanup_success" not in stored

    @pytest.mark.parametrize(
        "owner", ["matching", "unrecorded", "foreign_call", "foreign_egress"]
    )
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_only_proven_livekit_playback_accepts_verified_replacement(
        self, call_execution, recording_activity, owner
    ):
        io = recording_activity
        assert (await io.run()).success
        await call_execution.arefresh_from_db()
        before = call_execution.recording_url
        lk = call_execution.provider_call_data["livekit"]
        writes = lk["recording_playback_writes"]
        if owner == "unrecorded":
            del writes["combined"]
        elif owner == "foreign_call":
            writes["combined"]["call_id"] = "another-call"
        elif owner == "foreign_egress":
            writes["combined"]["egress_id"] = "another-egress"
        lk["egress_id"] = io.info.egress_id = "EG_2"
        await call_execution.asave(update_fields=["provider_call_data"])
        result = await io.run()
        assert result.success and result.recording_error is None
        await call_execution.arefresh_from_db()
        lk = call_execution.provider_call_data["livekit"]
        replacement = lk["recording"]["combined"]
        assert replacement != before
        assert call_execution.recording_url == (
            replacement if owner == "matching" else before
        )
        assert io.delete.call_count == 2  # different egress cannot inherit confirmation

    @pytest.mark.parametrize("peer_succeeds", [True, False])
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_overlapping_cleanup_keeps_confirmed_delete(
        self, call_execution, peer_succeeds
    ):
        _ee_voice_large()
        from livekit.protocol.egress import EgressStatus

        from ee.voice.services.livekit.service import LivekitService

        call_id = str(call_execution.pk)
        source = {"call_id": call_id, "egress_id": "EG_1"}
        tracks = {
            k: f"https://media/{k}"
            for k in ("combined", "stereo", "assistant", "customer")
        }
        await CallExecution.objects.filter(pk=call_id).aupdate(
            recording_url=tracks["combined"],
            stereo_recording_url=tracks["stereo"],
            recording_available=True,
            provider_call_data={
                "livekit": {
                    "egress_id": "EG_1",
                    "recording_source": source,
                    "recording": tracks,
                }
            },
        )
        info = MagicMock(
            room_name=f"call_{call_id}",
            egress_id="EG_1",
            status=EgressStatus.EGRESS_COMPLETE,
            file_results=[MagicMock(filename="raw/one.ogg")],
        )
        response = MagicMock(items=[info])
        outer, peer = AsyncMock(), AsyncMock()
        peer.egress.list_egress.return_value = response
        intermediate = []

        async def finish_peer_before_outer(_request):
            result = await service.extract_and_persist_recordings(call_id)
            intermediate.append(result.error)
            return response

        outer.egress.list_egress.side_effect = finish_peer_before_outer
        with (
            patch("ee.voice.services.livekit.service.LiveKitConfig.from_env"),
            patch.object(LivekitService, "_create_api", side_effect=[outer, peer]),
            patch(
                "ee.voice.services.livekit.recording.delete_egress_recording",
                side_effect=(
                    [None, TimeoutError()] if peer_succeeds else [TimeoutError(), None]
                ),
            ) as delete,
        ):
            service = LivekitService()
            result = await service.extract_and_persist_recordings(call_id)

        assert len(intermediate) == 1
        if peer_succeeds:
            assert intermediate[0] is None
        else:
            assert intermediate[0]["code"] == "recording_cleanup_failed"
        assert delete.call_args_list == [((service.config, "raw/one.ogg"), {})] * (
            1 if peer_succeeds else 2
        )
        await call_execution.arefresh_from_db()
        stored = call_execution.provider_call_data["livekit"]
        assert stored["recording_source"] == source and stored["recording"] == tracks
        assert "recording_error" not in stored and result.error is None
        assert stored.get("recording_cleanup_success")
        assert call_execution.recording_url == tracks["combined"]
        assert call_execution.stereo_recording_url == tracks["stereo"]
        assert call_execution.recording_available

    @pytest.mark.parametrize(
        ("phase", "split", "delete_fails"),
        [
            ("cleanup", None, False),
            ("cleanup", None, True),
            ("handoff", None, False),
            ("handoff", None, True),
            ("upload", "complete", False),
            ("upload", "initial", False),
            ("upload", "partial", False),
            ("handoff", "partial", False),
            ("same-source", "partial", False),
        ],
    )
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_recording_writers_preserve_current_egress_through_activity_save(
        self, call_execution, phase, split, delete_fails
    ):
        activity_module = _ee_voice_large()
        from livekit.protocol.egress import EgressStatus

        from ee.voice.services.livekit.service import LivekitService
        from ee.voice.services.types.voice import CostBreakdown
        from simulate.temporal.types.activities import FetchAndPersistCallResultInput
        from tfc.temporal.common.heartbeat import Heartbeater

        call_id = str(call_execution.id)
        room = f"call_{call_id}"
        tracks = ("combined", "stereo", "assistant", "customer")
        old = {k: f"https://media/EG_1/{k}" for k in tracks}
        new = {k: f"https://media/EG_2/{k}" for k in tracks}
        lk = {
            "egress_id": "EG_1",
            "recording_files": ["raw/one.ogg"],
            "recording_source": {"call_id": call_id, "egress_id": "EG_1"},
            "recording": {k: old[k] for k in ("combined", "stereo")} if split else old,
        }
        if split == "initial":
            del lk["recording_source"], lk["recording"]
        if not delete_fails:
            lk["recording_error"] = {"code": "recording_cleanup_failed"}
        await CallExecution.objects.filter(pk=call_id).aupdate(
            provider_call_data={"livekit": lk}, cost_cents=71
        )

        async def publish_new_recording():
            # A newer dispatch binds EG_2 and a second recording writer
            # publishes its tracks concurrently with the in-flight EG_1 save.
            current = await CallExecution.objects.aget(pk=call_id)
            current_lk = current.provider_call_data["livekit"]
            current_lk.update(
                egress_id="EG_2",
                recording_files=["raw/two.ogg"],
                recording_source={"call_id": call_id, "egress_id": "EG_2"},
                recording=new,
                assistant_recording_url=new["assistant"],
                customer_recording_url=new["customer"],
                webhook_metadata="preserve",
            )
            current_lk.pop("recording_error", None)
            await CallExecution.objects.filter(pk=call_id).aupdate(
                provider_call_data=current.provider_call_data,
                recording_url=new["combined"],
                stereo_recording_url=new["stereo"],
                recording_available=True,
            )

        async def publish_customer():
            current = await CallExecution.objects.aget(pk=call_id)
            current_lk = current.provider_call_data["livekit"]
            current_lk["recording"]["customer"] = "https://peer/customer"
            current_lk["webhook_metadata"] = "preserve"
            await current.asave(update_fields=["provider_call_data"])

        loop = asyncio.get_running_loop()

        def upload(_config, _source, destination, _ffargs):
            if "_assistant_" in destination:
                if phase in ("upload", "same-source"):
                    write = (
                        publish_customer
                        if phase == "same-source"
                        else publish_new_recording
                    )
                    asyncio.run_coroutine_threadsafe(write(), loop).result(timeout=30)
                return "https://upload/assistant"
            if split == "initial":
                return f"https://upload/{destination}"
            assert "_customer_" in destination
            if split == "partial":
                raise OSError("Incomplete customer track")
            return "https://upload/customer"

        info = MagicMock(
            room_name=room,
            egress_id="EG_1",
            status=EgressStatus.EGRESS_COMPLETE,
            file_results=[MagicMock(filename="raw/one.ogg")],
        )

        async def list_egress(_request):
            if phase == "cleanup":
                await publish_new_recording()
            return MagicMock(items=[info])

        async def fetch_costs(_call_id):
            before_costs = await CallExecution.objects.aget(pk=call_id)
            assert before_costs.cost_cents == 71
            assert before_costs.status == CallExecution.CallStatus.PENDING
            if phase == "handoff":
                await publish_new_recording()
            return CostBreakdown(total=0.25)

        api = AsyncMock()
        api.egress.list_egress.side_effect = list_egress
        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.heartbeat"),
            patch.object(Heartbeater, "__aenter__", new=AsyncMock()),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch("ee.voice.services.livekit.service.LiveKitConfig.from_env"),
            patch(
                "ee.voice.services.livekit.recording.stream_egress_to_s3",
                side_effect=upload,
            ),
            patch(
                "ee.voice.services.livekit.recording.poll_egress_completion",
                new=AsyncMock(return_value=info),
            ),
            patch.object(LivekitService, "_create_api", return_value=api),
            patch(
                "ee.voice.services.livekit.recording.delete_egress_recording",
                side_effect=TimeoutError if delete_fails else None,
            ) as delete,
            patch(
                "ee.voice.services.voice_service_manager.VoiceServiceManager"
            ) as manager,
        ):
            service = LivekitService()
            manager.return_value.fetch_and_store_call_data = AsyncMock(
                return_value=(2, True, True)
            )
            manager.return_value.extract_and_persist_recordings = (
                service.extract_and_persist_recordings
            )
            manager.return_value.extract_costs = fetch_costs
            result = await activity_module.fetch_and_persist_call_result(
                FetchAndPersistCallResultInput(
                    call_id=call_id,
                    provider_call_id=room,
                    status="COMPLETED",
                    provider="livekit",
                    call_type=CallType.INBOUND,
                )
            )

        if phase in ("upload", "cleanup") or (
            phase == "handoff" and split == "partial"
        ):
            delete.assert_not_called()
        else:
            delete.assert_called_once_with(service.config, "raw/one.ogg")
        assert result.success
        if phase in ("cleanup", "upload"):
            assert result.recording_error["code"] == "recording_source_changed"
        elif delete_fails:
            assert result.recording_error["code"] == "recording_cleanup_failed"
        elif phase == "handoff" and split == "partial":
            assert result.recording_error["tracks"] == ["customer"]
        else:
            assert result.recording_error is None
        await call_execution.arefresh_from_db()
        stored = call_execution.provider_call_data["livekit"]
        if phase == "cleanup":
            assert "recording_cleanup_success" not in stored
        if phase == "same-source":
            expected = {
                **old,
                "customer": "https://peer/customer",
                "assistant": "https://upload/assistant",
            }
            expected_id, raw = "EG_1", "raw/one.ogg"
        else:
            expected = new
            expected_id, raw = "EG_2", "raw/two.ogg"
        assert stored["recording_source"] == {
            "call_id": call_id,
            "egress_id": expected_id,
        }
        assert stored["egress_id"] == expected_id and stored["recording_files"] == [raw]
        assert stored["recording"] == expected and "recording_error" not in stored
        assert stored["assistant_recording_url"] == expected["assistant"]
        assert stored["customer_recording_url"] == expected["customer"]
        assert stored["webhook_metadata"] == "preserve"
        assert call_execution.recording_available
        assert call_execution.recording_url == expected["combined"]
        assert call_execution.stereo_recording_url == expected["stereo"]
        assert call_execution.cost_cents == 25
        assert call_execution.status == CallExecution.CallStatus.PENDING

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_fetch_and_persist_call_result_handles_failed_call(
        self, call_execution
    ):
        """Test that fetch_and_persist_call_result handles failed calls."""
        fetch_and_persist_call_result = _ee_voice_large().fetch_and_persist_call_result
        from simulate.temporal.types.activities import FetchAndPersistCallResultInput
        from tfc.temporal.common.heartbeat import Heartbeater

        mock_call_data = MagicMock()
        mock_call_data.status = "failed"
        mock_call_data.call_id = "vapi-call-456"
        mock_call_data.duration_seconds = 0
        mock_call_data.cost = 0
        mock_call_data.ended_reason = "assistant-error"
        mock_call_data.transcript_available = False
        mock_call_data.recording_available = False
        mock_call_data.recording_url = None
        mock_call_data.summary = None
        mock_call_data.messages = []
        mock_call_data.raw_log = {}
        mock_call_data.cost_breakdown = {}
        mock_call_data.performance_metrics = {}
        mock_call_data.analysis_data = {}
        mock_call_data.assistant_id = None
        mock_call_data.customer_phone_number = None
        mock_call_data.call_type = None
        mock_call_data.started_at = None
        mock_call_data.ended_at = None
        mock_call_data.transcript = {}

        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.heartbeat"),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch(
                "ee.voice.services.voice_service_manager.VoiceServiceManager"
            ) as mock_vsm_class,
        ):
            mock_vsm = MagicMock()
            mock_vsm.get_call_async = AsyncMock(return_value=mock_call_data)
            mock_vsm.get_recording_urls = MagicMock(return_value={})
            # Production now calls fetch_and_store_call_data which returns
            # a (message_count, has_agent_message, has_customer_message) tuple.
            mock_vsm.fetch_and_store_call_data = AsyncMock(
                return_value=(0, False, False)
            )
            mock_recordings = MagicMock(
                recording_url=None,
                stereo_recording_url=None,
                customer_recording_url=None,
                assistant_recording_url=None,
                provider_call_data=None,
            )
            mock_vsm.extract_and_persist_recordings = AsyncMock(
                return_value=mock_recordings
            )
            mock_costs = MagicMock(
                total=None,
                stt=None,
                llm=None,
                tts=None,
                transport=None,
                storage=None,
            )
            mock_vsm.extract_costs = AsyncMock(return_value=mock_costs)
            mock_vsm_class.return_value = mock_vsm

            result = await fetch_and_persist_call_result(
                FetchAndPersistCallResultInput(
                    call_id=str(call_execution.id),
                    provider_call_id="vapi-call-456",
                    status="FAILED",
                    provider="vapi",
                    call_type=CallType.INBOUND,
                )
            )

        assert result.success is True
        assert result.message_count == 0
        assert result.has_agent_message is False
        assert result.has_customer_message is False

        # Activity persists call data (transcript, recordings, costs); the
        # CallExecution.status transition itself is handled by the workflow,
        # not by this activity.
        await sync_to_async(call_execution.refresh_from_db)()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("call_type", "expect_marker", "expected_usd_str", "expected_micros"),
        [
            pytest.param(
                CallType.OUTBOUND,
                False,
                "0.060000",
                60_000,
                id="sip-outbound-customer-account-uses-duration-floor",
            ),
            pytest.param(
                CallType.INBOUND,
                True,
                "0.230000",
                230_000,
                id="system-engine-step4-uses-verified-cents",
            ),
        ],
    )
    async def test_step4_cost_trust_marker_outbound_vs_system_engine(
        self,
        call_execution,
        monkeypatch,
        call_type,
        expect_marker,
        expected_usd_str,
        expected_micros,
    ):
        """SIP outbound (use_customer_account=True) populates cost columns from
        the customer's provider account and must NOT set the system-engine marker,
        so billing and native_sim_usage use the 120s duration floor ($0.06)
        instead of the customer's $0.23. System-engine step-4 extraction
        (use_customer_account=False) sets the marker and bills max(cents, floor)."""
        import sys
        import types
        from datetime import UTC, datetime
        from decimal import Decimal
        from types import SimpleNamespace

        expected_usd = Decimal(expected_usd_str)

        from temporalio.testing import ActivityEnvironment

        from ee.voice.services.types.voice import CostBreakdown, RecordingUrls
        from ee.voice.temporal.activities import voice_large
        from simulate.services import harness_usage, test_executor, voice_billing
        from simulate.temporal.types.activities import (
            DeductCostInput,
            FetchAndPersistCallResultInput,
        )

        call_execution.duration_seconds = 120
        call_execution.started_at = datetime(2026, 4, 2, 12, 0, 0, tzinfo=UTC)
        call_execution.simulation_call_type = CallExecution.SimulationCallType.VOICE
        call_execution.call_metadata = {}
        await sync_to_async(call_execution.save)(
            update_fields=[
                "duration_seconds",
                "started_at",
                "simulation_call_type",
                "call_metadata",
            ]
        )

        mock_vsm = MagicMock()
        mock_vsm.engine = MagicMock()
        mock_vsm.fetch_and_store_call_data = AsyncMock(return_value=(4, True, True))
        mock_vsm.extract_and_persist_recordings = AsyncMock(
            return_value=RecordingUrls()
        )
        mock_vsm.extract_costs = AsyncMock(
            return_value=CostBreakdown(
                total=0.23,
                stt=0.05,
                llm=0.10,
                tts=0.08,
                transport=0.0,
                storage=0.0,
            )
        )

        with patch(
            "ee.voice.services.voice_service_manager.VoiceServiceManager",
            return_value=mock_vsm,
        ):
            result = await ActivityEnvironment().run(
                voice_large.fetch_and_persist_call_result,
                FetchAndPersistCallResultInput(
                    call_id=str(call_execution.id),
                    provider_call_id="provider-call-120s",
                    status="COMPLETED",
                    provider="vapi",
                    client_provider="vapi",
                    call_type=call_type,
                    provider_config={"api_key": "customer-key"},
                ),
            )

        assert result.success is True, result.error
        await sync_to_async(call_execution.refresh_from_db)()
        assert call_execution.cost_cents == 23
        assert call_execution.stt_cost_cents == 5
        assert call_execution.llm_cost_cents == 10
        assert call_execution.tts_cost_cents == 8
        assert (
            voice_billing.has_verified_system_engine_costs(call_execution.call_metadata)
            is expect_marker
        )
        assert (
            voice_billing.native_voice_call_provider_cost_usd(call_execution)
            == expected_usd
        )

        usage = await sync_to_async(harness_usage.native_sim_usage)(
            call_execution.test_execution_id
        )
        assert usage["rl_environment_model_usd"] == expected_usd

        # Verify deduct_call_cost emits the exact expected model-credit micros under V2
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
        monkeypatch.setattr(test_executor, "claim_voice_call_charge", lambda _c: True)

        emitted = []
        monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

        org_id = str(
            await sync_to_async(
                lambda: call_execution.test_execution.run_test.organization_id
            )()
        )
        await ActivityEnvironment().run(
            voice_large.deduct_call_cost,
            DeductCostInput(call_id=str(call_execution.id), org_id=org_id, cost=0),
        )
        model_events = [
            ev for ev in emitted if ev.event_type == "rl_environment_model_micros"
        ]
        assert len(model_events) == 1
        assert model_events[0].amount == expected_micros

    @pytest.mark.asyncio
    async def test_fetch_and_persist_call_result_returns_error_for_missing_call(
        self, db
    ):
        """Test that fetch_and_persist_call_result returns error for non-existent call."""
        fetch_and_persist_call_result = _ee_voice_large().fetch_and_persist_call_result
        from simulate.temporal.types.activities import FetchAndPersistCallResultInput
        from tfc.temporal.common.heartbeat import Heartbeater

        fake_id = str(uuid.uuid4())

        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.heartbeat"),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        ):
            result = await fetch_and_persist_call_result(
                FetchAndPersistCallResultInput(
                    call_id=fake_id,
                    provider_call_id="vapi-call-123",
                    status="COMPLETED",
                    provider="vapi",
                    call_type=CallType.INBOUND,
                )
            )

        assert result.success is False
        assert (
            "not found" in result.error.lower()
            or "does not exist" in result.error.lower()
        )


# ============================================================================
# Activity Integration Tests - run_simulate_evaluations
# ============================================================================


@pytest.mark.integration
class TestRunSimulateEvaluationsActivity:
    """Integration tests for run_simulate_evaluations activity (standalone, no TestExecutor)."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_run_simulate_evaluations_success(self, call_execution):
        """Test that run_simulate_evaluations runs evaluations successfully."""
        from simulate.temporal.activities.xl import run_simulate_evaluations
        from simulate.temporal.types.activities import RunSimulateEvaluationsInput
        from tfc.temporal.common.heartbeat import Heartbeater

        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.is_cancelled", return_value=False),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch(
                "simulate.temporal.activities.xl._run_evaluations_standalone"
            ) as mock_run_evals,
        ):
            result = await run_simulate_evaluations(
                RunSimulateEvaluationsInput(
                    call_execution_id=str(call_execution.id),
                )
            )

        assert result.success is True
        assert result.error is None
        mock_run_evals.assert_called_once()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_run_simulate_evaluations_with_eval_config_ids(self, call_execution):
        """Test that run_simulate_evaluations passes eval_config_ids correctly."""
        from simulate.temporal.activities.xl import run_simulate_evaluations
        from simulate.temporal.types.activities import RunSimulateEvaluationsInput
        from tfc.temporal.common.heartbeat import Heartbeater

        eval_config_ids = [str(uuid.uuid4()), str(uuid.uuid4())]

        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.is_cancelled", return_value=False),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch(
                "simulate.temporal.activities.xl._run_evaluations_standalone"
            ) as mock_run_evals,
        ):
            result = await run_simulate_evaluations(
                RunSimulateEvaluationsInput(
                    call_execution_id=str(call_execution.id),
                    eval_config_ids=eval_config_ids,
                    skip_existing=True,
                )
            )

        assert result.success is True
        # Verify standalone function was called with correct parameters
        mock_run_evals.assert_called_once()
        call_args = mock_run_evals.call_args
        assert call_args[1]["eval_config_ids"] == eval_config_ids
        assert call_args[1]["skip_existing"] is True

    @pytest.mark.asyncio
    async def test_run_simulate_evaluations_returns_error_for_missing_call(self, db):
        """Test that run_simulate_evaluations returns error for non-existent call."""
        from simulate.temporal.activities.xl import run_simulate_evaluations
        from simulate.temporal.types.activities import RunSimulateEvaluationsInput
        from tfc.temporal.common.heartbeat import Heartbeater

        fake_id = str(uuid.uuid4())

        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.is_cancelled", return_value=False),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        ):
            result = await run_simulate_evaluations(
                RunSimulateEvaluationsInput(
                    call_execution_id=fake_id,
                )
            )

        assert result.success is False
        assert "not found" in result.error.lower()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_run_simulate_evaluations_handles_exception(self, call_execution):
        """Test that run_simulate_evaluations handles exceptions gracefully."""
        from simulate.temporal.activities.xl import run_simulate_evaluations
        from simulate.temporal.types.activities import RunSimulateEvaluationsInput
        from tfc.temporal.common.heartbeat import Heartbeater

        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.is_cancelled", return_value=False),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch(
                "simulate.temporal.activities.xl._run_evaluations_standalone",
                side_effect=Exception("Evaluation failed"),
            ),
        ):
            result = await run_simulate_evaluations(
                RunSimulateEvaluationsInput(
                    call_execution_id=str(call_execution.id),
                )
            )

        from model_hub.views.utils.evals import EVALUATION_FAILED_REASON

        assert result.success is False
        assert result.error == EVALUATION_FAILED_REASON
        assert "Evaluation failed" not in result.error

    @pytest.mark.asyncio
    async def test_run_simulate_evaluations_cancelled_before_starting(
        self, db, call_execution
    ):
        """Test that activity raises CancelledError when cancelled before starting."""
        import asyncio

        from simulate.temporal.activities.xl import run_simulate_evaluations
        from simulate.temporal.types.activities import RunSimulateEvaluationsInput
        from tfc.temporal.common.heartbeat import Heartbeater

        with (
            patch("temporalio.activity.info"),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch("temporalio.activity.is_cancelled", return_value=True),
        ):
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await run_simulate_evaluations(
                    RunSimulateEvaluationsInput(
                        call_execution_id=str(call_execution.id),
                    )
                )

            assert "before starting" in str(exc_info.value)

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_run_simulate_evaluations_cancelled_before_evaluations(
        self, call_execution
    ):
        """Test that activity sets status to CANCELLED when cancelled after fetch but before evals."""
        import asyncio

        from simulate.temporal.activities.xl import run_simulate_evaluations
        from simulate.temporal.types.activities import RunSimulateEvaluationsInput
        from tfc.temporal.common.heartbeat import Heartbeater

        # First call returns False (pass initial check), second returns True (cancel before evals)
        is_cancelled_calls = [False, True]

        def mock_is_cancelled():
            return is_cancelled_calls.pop(0)

        with (
            patch("temporalio.activity.info"),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch("temporalio.activity.is_cancelled", side_effect=mock_is_cancelled),
        ):
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await run_simulate_evaluations(
                    RunSimulateEvaluationsInput(
                        call_execution_id=str(call_execution.id),
                    )
                )

            assert "before evaluations" in str(exc_info.value)

        # Verify call execution status was set to CANCELLED
        await sync_to_async(call_execution.refresh_from_db)()
        assert call_execution.status == CallExecution.CallStatus.CANCELLED

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_run_simulate_evaluations_completed_not_cancelled(
        self, call_execution
    ):
        """Test that evaluations complete successfully without cancellation.

        The activity sets status to ANALYZING before running standalone evals.
        """
        from simulate.temporal.activities.xl import run_simulate_evaluations
        from simulate.temporal.types.activities import RunSimulateEvaluationsInput
        from tfc.temporal.common.heartbeat import Heartbeater

        # Both cancellation checks return False - evaluations should complete
        with (
            patch("temporalio.activity.info"),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch("temporalio.activity.is_cancelled", return_value=False),
            patch("simulate.temporal.activities.xl._run_evaluations_standalone"),
        ):
            result = await run_simulate_evaluations(
                RunSimulateEvaluationsInput(
                    call_execution_id=str(call_execution.id),
                )
            )

        assert result.success is True
        assert result.error is None

        # Activity sets status to ANALYZING before running evals
        await sync_to_async(call_execution.refresh_from_db)()
        assert call_execution.status == CallExecution.CallStatus.ANALYZING


@pytest.mark.unit
@pytest.mark.requires_ee
def test_tool_evaluation_gate_invariant_bland_has_no_adapter():
    """Locks the invariant the tool-eval gate in _run_tool_evaluation_standalone
    relies on: a provider absent from ToolCallingSupportedProviders (e.g. Bland)
    has no tool-call adapter, so get_tool_call_adapter raises. The gate skips
    such providers up front instead of letting that raise into the broad except
    (which silently no-ops tool evaluation). If a Bland adapter is ever added
    this fails — a reminder to also add Bland to the supported list."""
    from ee.agenthub.tool_eval_agent.adapters import get_tool_call_adapter
    from simulate.semantics import ToolCallingSupportedProviders

    assert ProviderChoices.BLAND not in ToolCallingSupportedProviders
    with pytest.raises(ValueError):
        get_tool_call_adapter(ProviderChoices.BLAND)


@pytest.mark.integration
class TestRunToolCallEvaluationActivity:
    """Integration tests for run_tool_call_evaluation activity."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_run_tool_call_evaluation_success(self, call_execution, run_test):
        """Test that run_tool_call_evaluation runs tool evaluation successfully."""
        from simulate.temporal.activities.xl import run_tool_call_evaluation
        from simulate.temporal.types.activities import RunToolCallEvaluationInput
        from tfc.temporal.common.heartbeat import Heartbeater

        # Enable tool evaluation on run_test
        run_test.enable_tool_evaluation = True
        await sync_to_async(run_test.save)(update_fields=["enable_tool_evaluation"])

        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.is_cancelled", return_value=False),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch(
                "simulate.temporal.activities.xl._run_tool_evaluation_standalone"
            ) as mock_run_tool_eval,
        ):
            result = await run_tool_call_evaluation(
                RunToolCallEvaluationInput(
                    call_execution_id=str(call_execution.id),
                )
            )

        assert result.success is True
        assert result.error is None
        mock_run_tool_eval.assert_called_once()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_run_tool_call_evaluation_skips_when_disabled(
        self, call_execution, run_test
    ):
        """Test that run_tool_call_evaluation skips when tool evaluation is disabled."""
        from simulate.temporal.activities.xl import run_tool_call_evaluation
        from simulate.temporal.types.activities import RunToolCallEvaluationInput
        from tfc.temporal.common.heartbeat import Heartbeater

        # Disable tool evaluation (default)
        run_test.enable_tool_evaluation = False
        await sync_to_async(run_test.save)(update_fields=["enable_tool_evaluation"])

        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.is_cancelled", return_value=False),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch(
                "simulate.temporal.activities.xl._run_tool_evaluation_standalone"
            ) as mock_run_tool_eval,
        ):
            result = await run_tool_call_evaluation(
                RunToolCallEvaluationInput(
                    call_execution_id=str(call_execution.id),
                )
            )

        assert result.success is True
        assert result.error is None
        # Should NOT call the standalone function when disabled
        mock_run_tool_eval.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_tool_call_evaluation_returns_error_for_missing_call(self, db):
        """Test that run_tool_call_evaluation returns error for non-existent call."""
        from simulate.temporal.activities.xl import run_tool_call_evaluation
        from simulate.temporal.types.activities import RunToolCallEvaluationInput
        from tfc.temporal.common.heartbeat import Heartbeater

        fake_id = str(uuid.uuid4())

        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.is_cancelled", return_value=False),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        ):
            result = await run_tool_call_evaluation(
                RunToolCallEvaluationInput(
                    call_execution_id=fake_id,
                )
            )

        assert result.success is False
        assert "not found" in result.error.lower()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_run_tool_call_evaluation_handles_exception(
        self, call_execution, run_test
    ):
        """Test that run_tool_call_evaluation handles exceptions gracefully."""
        from simulate.temporal.activities.xl import run_tool_call_evaluation
        from simulate.temporal.types.activities import RunToolCallEvaluationInput
        from tfc.temporal.common.heartbeat import Heartbeater

        run_test.enable_tool_evaluation = True
        await sync_to_async(run_test.save)(update_fields=["enable_tool_evaluation"])

        with (
            patch("temporalio.activity.info"),
            patch("temporalio.activity.is_cancelled", return_value=False),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch(
                "simulate.temporal.activities.xl._run_tool_evaluation_standalone",
                side_effect=Exception("Tool evaluation failed"),
            ),
        ):
            result = await run_tool_call_evaluation(
                RunToolCallEvaluationInput(
                    call_execution_id=str(call_execution.id),
                )
            )

        from model_hub.views.utils.evals import EVALUATION_FAILED_REASON

        assert result.success is False
        assert result.error == EVALUATION_FAILED_REASON
        assert "Tool evaluation failed" not in result.error

    @pytest.mark.asyncio
    async def test_run_tool_call_evaluation_cancelled_before_starting(
        self, db, call_execution
    ):
        """Test that activity raises CancelledError when cancelled before starting."""
        import asyncio

        from simulate.temporal.activities.xl import run_tool_call_evaluation
        from simulate.temporal.types.activities import RunToolCallEvaluationInput
        from tfc.temporal.common.heartbeat import Heartbeater

        with (
            patch("temporalio.activity.info"),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
            patch("temporalio.activity.is_cancelled", return_value=True),
        ):
            with pytest.raises(asyncio.CancelledError):
                await run_tool_call_evaluation(
                    RunToolCallEvaluationInput(
                        call_execution_id=str(call_execution.id),
                    )
                )


@pytest.mark.unit
class TestBuildTranscriptData:
    """Tests for _build_transcript_data helper."""

    @pytest.mark.django_db(transaction=True)
    def test_build_transcript_data_voice_with_transcripts(self, call_execution):
        """Test building transcript data from voice CallTranscript records."""
        from simulate.models import CallTranscript
        from simulate.temporal.activities.xl import _build_transcript_data

        # No provider_call_data ⇒ the resolver falls back to VAPI and defaults
        # to OUTBOUND (its direction default on missing metadata), which maps
        # "user" to the simulator (customer) and "assistant" to the tested agent.
        CallTranscript.objects.create(
            call_execution=call_execution,
            speaker_role=CallTranscript.SpeakerRole.USER,
            content="Hello, how can I help?",
            start_time_ms=0,
            end_time_ms=2000,
        )
        CallTranscript.objects.create(
            call_execution=call_execution,
            speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
            content="I need help with my order.",
            start_time_ms=2000,
            end_time_ms=5000,
        )

        result = _build_transcript_data(call_execution)

        assert "customer: Hello, how can I help?" in result["transcript"]
        assert "agent: I need help with my order." in result["transcript"]

    @pytest.mark.django_db(transaction=True)
    def test_build_transcript_data_no_transcripts(self, call_execution):
        """Test building transcript data when no transcripts exist."""
        from simulate.temporal.activities.xl import _build_transcript_data

        result = _build_transcript_data(call_execution)

        assert result["transcript"] == ""
        assert result["voice_recording"] == ""

    @pytest.mark.django_db(transaction=True)
    def test_build_transcript_data_with_recording_urls(self, call_execution):
        """Test that recording URLs are read from call_execution fields."""
        from simulate.temporal.activities.xl import _build_transcript_data

        call_execution.recording_url = "https://example.com/recording.wav"
        call_execution.stereo_recording_url = "https://example.com/stereo.wav"
        call_execution.save(update_fields=["recording_url", "stereo_recording_url"])

        result = _build_transcript_data(call_execution)

        assert result["voice_recording"] == "https://example.com/recording.wav"
        assert result["stereo_recording"] == "https://example.com/stereo.wav"

    @pytest.mark.django_db(transaction=True)
    def test_build_transcript_data_with_context_info(self, call_execution):
        """Test that call context is included in transcript."""
        from simulate.models import CallTranscript
        from simulate.temporal.activities.xl import _build_transcript_data

        call_execution.call_metadata = {
            "agent_description": "You are a helpful assistant",
            "language": "en",
        }
        call_execution.save(update_fields=["call_metadata"])

        CallTranscript.objects.create(
            call_execution=call_execution,
            speaker_role="agent",
            content="Hello",
            start_time_ms=0,
            end_time_ms=1000,
        )

        result = _build_transcript_data(call_execution)

        assert "AGENT PROMPT: You are a helpful assistant" in result["transcript"]
        assert "LANGUAGE REQUESTED: en" in result["transcript"]
        assert "=== CALL CONTEXT ===" in result["transcript"]


# ============================================================================
# Workflow Integration Tests - CallExecutionWorkflow
# ============================================================================


@pytest.mark.integration
class TestCallExecutionWorkflowIntegration:
    """Integration tests for CallExecutionWorkflow activity orchestration."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.requires_ee
    async def test_workflow_activity_sequence_inbound(self, call_execution):
        """Test that CallExecutionWorkflow calls activities in correct order for inbound calls."""
        from unittest.mock import call

        # Track activity calls in order
        activity_calls = []

        async def mock_execute_activity(activity_name, *args, **kwargs):
            activity_calls.append(activity_name)
            # Return appropriate mock responses based on activity
            if activity_name == "check_call_balance":
                return {"has_balance": True, "remaining_balance": 100.0}
            elif activity_name == "prepare_call":
                return MagicMock(
                    is_outbound=False,
                    to_number="+1234567890",
                    system_prompt="Test prompt",
                    voice_settings={"voice_id": "test"},
                    metadata={},
                    call_data={"call_type": "inbound"},
                    error=None,
                )
            elif activity_name == "initiate_call":
                return {
                    "success": True,
                    "provider_call_id": "vapi-123",
                    "provider_data": {},
                }
            elif activity_name == "monitor_call_until_complete":
                return MagicMock(
                    success=True,
                    status="COMPLETED",
                    duration_seconds=120,
                    end_reason="customer-ended-call",
                )
            elif activity_name == "fetch_and_persist_call_result":
                return MagicMock(success=True, status="COMPLETED", error=None)
            elif activity_name == "update_call_status":
                return None
            elif activity_name == "signal_parent_completion":
                return None
            elif activity_name == "release_call_slot":
                return None
            return MagicMock()

        # The actual workflow test would require Temporal test environment
        # This test validates the expected activity sequence
        expected_sequence = [
            "check_call_balance",
            "prepare_call",
            "initiate_call",
            "monitor_call_until_complete",
            "fetch_and_persist_call_result",
        ]

        # Verify the expected activities exist and are registered
        from tfc.temporal.common.registry import get_all_activities

        all_activities = get_all_activities()
        activity_names = [a.__name__ for a in all_activities]

        for activity_name in expected_sequence:
            # Check activity is registered (either directly or with different casing)
            assert any(
                activity_name == name or activity_name in name
                for name in activity_names
            ), f"Activity {activity_name} should be registered"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.requires_ee
    @pytest.mark.parametrize(
        "non_retryable",
        [None, False, True],
        ids=["result", "retry-limit", "permanent"],
    )
    async def test_failed_fetch_stops_evaluations(self, non_retryable, call_execution):
        from temporalio.exceptions import ActivityError, ApplicationError
        from temporalio.testing import ActivityEnvironment

        from simulate.temporal.activities.small import update_call_status

        mod = _ee_call_execution_workflow()
        status = CallExecution.CallStatus
        linked = await CreateCallExecution.objects.acreate(
            phone_number_id="phone-id",
            to_number="+15555550100",
            system_prompt="",
            metadata={},
            voice_settings={},
            call_execution=call_execution,
            status=CreateCallExecution.CallStatus.ONGOING,
        )
        responses = {
            "check_call_balance": mod.CheckBalanceOutput(sufficient=True),
            "prepare_call": mod.PrepareCallOutput(is_outbound=False, provider="vapi"),
            "initiate_call": {"success": True, "provider_call_id": "vapi-call"},
            "monitor_call_until_complete": mod.MonitorCallOutput(
                success=True, status=status.ANALYZING, duration_seconds=120
            ),
        }
        statuses = []
        fetches = []

        async def execute(name, arg, **kwargs):
            if name == "update_call_status":
                statuses.append(arg.status)
                return await ActivityEnvironment().run(update_call_status, arg)
            if name == "fetch_and_persist_call_result":
                fetches.append(arg)
                assert kwargs["retry_policy"] == RESULT_READ_RETRY_POLICY
                if non_retryable is not None:
                    cause = ApplicationError(
                        "Unavailable",
                        type="VapiCallDataFetchError",
                        non_retryable=non_retryable,
                    )
                    raise ActivityError(
                        "Fetch failed",
                        scheduled_event_id=1,
                        started_event_id=2,
                        identity="worker",
                        activity_type=name,
                        activity_id="fetch",
                        retry_state=None,
                    ) from cause
                return mod.FetchAndPersistCallResultOutput(success=False)
            return responses.get(name)

        with patch.object(mod, "workflow") as runtime:
            runtime.patched.return_value = True
            runtime.info.return_value.workflow_id = "workflow"
            runtime.execute_activity = AsyncMock(side_effect=execute)
            runtime.wait_condition = AsyncMock()
            runtime.start_activity = AsyncMock()
            result = await mod.CallExecutionWorkflow().run(
                mod.CallExecutionInput(
                    call_id=str(call_execution.pk),
                    org_id="org",
                    workspace_id="workspace",
                    test_workflow_id="parent",
                    test_execution_id=str(call_execution.test_execution_id),
                )
            )

        assert len(fetches) == 1
        assert fetches[0].duration_seconds == 120
        assert result.status == statuses[-1] == status.FAILED
        assert status.COMPLETED not in statuses
        runtime.start_activity.assert_not_called()
        calls = runtime.execute_activity.await_args_list
        assert sum(call.args[0] == "deduct_call_cost" for call in calls) == 1
        assert calls[-1].args[0] == "signal_call_completed"
        assert calls[-1].args[1].failed
        await call_execution.arefresh_from_db()
        await linked.arefresh_from_db()
        assert call_execution.status == status.FAILED
        assert call_execution.ended_reason == result.error
        assert result.error == "Could not fetch or store the call result."
        assert linked.status == CreateCallExecution.CallStatus.FAILED

    def test_workflow_input_types_are_valid(self):
        """Test that CallExecutionInput dataclass has all required fields."""
        from simulate.temporal.types.call_execution import CallExecutionInput

        input_data = CallExecutionInput(
            call_id=str(uuid.uuid4()),
            org_id=str(uuid.uuid4()),
            workspace_id=str(uuid.uuid4()),
            test_workflow_id="test-workflow-123",
            test_execution_id=str(uuid.uuid4()),
        )

        assert input_data.call_id is not None
        assert input_data.org_id is not None
        assert input_data.workspace_id is not None
        assert input_data.test_workflow_id is not None
        assert input_data.test_execution_id is not None

    def test_workflow_output_types_are_valid(self):
        """Test that CallExecutionOutput dataclass has all required fields."""
        from simulate.temporal.types.call_execution import CallExecutionOutput

        output = CallExecutionOutput(
            status="COMPLETED",
            call_id=str(uuid.uuid4()),
            provider_call_id="vapi-123",
            duration_seconds=120,
        )

        assert output.status == "COMPLETED"
        assert output.call_id is not None
        assert output.error is None


# ============================================================================
# Workflow Integration Tests - TestExecutionWorkflow
# ============================================================================


@pytest.mark.integration
class TestTestExecutionWorkflowIntegration:
    """Integration tests for TestExecutionWorkflow activity orchestration."""

    def test_workflow_input_types_are_valid(self):
        """Test that TestExecutionInput dataclass has all required fields."""
        from simulate.temporal.types.test_execution import TestExecutionInput

        input_data = TestExecutionInput(
            test_execution_id=str(uuid.uuid4()),
            run_test_id=str(uuid.uuid4()),
            org_id=str(uuid.uuid4()),
            scenario_ids=[str(uuid.uuid4())],
            simulator_id=str(uuid.uuid4()),
        )

        assert input_data.test_execution_id is not None
        assert input_data.run_test_id is not None
        assert input_data.scenario_ids is not None
        assert len(input_data.scenario_ids) == 1

    def test_workflow_output_types_are_valid(self):
        """Test that TestExecutionOutput dataclass has all required fields."""
        from simulate.temporal.types.test_execution import TestExecutionOutput

        output = TestExecutionOutput(
            status="COMPLETED",
            total_calls=10,
            completed_calls=8,
            failed_calls=2,
        )

        assert output.status == "COMPLETED"
        assert output.total_calls == 10
        assert output.completed_calls == 8
        assert output.failed_calls == 2

    def test_workflow_state_types_are_valid(self):
        """Test that TestExecutionState dataclass for continue-as-new is valid."""
        from simulate.temporal.types.test_execution import TestExecutionState

        state = TestExecutionState(
            status="RUNNING",
            total_calls=100,
            completed_calls=50,
            failed_calls=5,
            launched_calls=100,
        )

        assert state.status == "RUNNING"
        assert state.total_calls == 100
        assert state.launched_calls == 100


# ============================================================================
# API Integration Tests - CallExecutionRerunView
# ============================================================================


@pytest.mark.integration
class TestCallExecutionRerunAPI:
    """Integration tests for the CallExecutionRerunView API."""

    @pytest.mark.requires_ee
    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_call_and_eval_with_temporal(
        self, mock_rerun, auth_client, test_execution, call_execution
    ):
        """Test rerun API with call_and_eval type using Temporal."""
        mock_rerun.return_value = {
            "successful": [str(call_execution.id)],
            "failed": [],
            "total": 1,
        }

        # Test execution must be in a terminal status to allow rerun.
        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.save()
        # Set call to completed state for rerun
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.save()

        response = auth_client.post(
            f"/simulate/test-executions/{test_execution.id}/rerun-calls/",
            {
                "rerun_type": "call_and_eval",
                "call_execution_ids": [str(call_execution.id)],
            },
            format="json",
        )

        # API should accept the rerun request
        assert response.status_code in [200, 202]
        data = response.json()
        assert "successful_reruns" in data or "message" in data

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_eval_only(
        self, mock_rerun, auth_client, test_execution, call_execution
    ):
        """Test rerun API with eval_only type."""
        mock_rerun.return_value = {
            "successful": [str(call_execution.id)],
            "failed": [],
            "total": 1,
            "eval_only": True,
        }
        # Test execution must be in a terminal status to allow rerun.
        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.save()
        # Set call to completed state for rerun
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.save()

        response = auth_client.post(
            f"/simulate/test-executions/{test_execution.id}/rerun-calls/",
            {
                "rerun_type": "eval_only",
                "call_execution_ids": [str(call_execution.id)],
            },
            format="json",
        )

        # API should accept the rerun request
        assert response.status_code in [200, 202]

    def test_rerun_requires_call_execution_ids_or_select_all(
        self, auth_client, test_execution
    ):
        """Test that rerun API requires either call_execution_ids or select_all."""
        response = auth_client.post(
            f"/simulate/test-executions/{test_execution.id}/rerun-calls/",
            {
                "rerun_type": "eval_only",
                # Missing both call_execution_ids and select_all
            },
            format="json",
        )

        # Should return validation error
        assert response.status_code == 400

    def test_rerun_with_select_all(self, auth_client, test_execution, call_execution):
        """Test rerun API with select_all=True."""
        # Test execution must be in a terminal status to allow rerun.
        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.save()
        # Set call to completed state for rerun
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.save()

        with patch("simulate.temporal.client.rerun_call_executions") as mock_rerun:
            mock_rerun.return_value = {
                "successful": [str(call_execution.id)],
                "failed": [],
                "total": 1,
                "eval_only": True,
            }
            response = auth_client.post(
                f"/simulate/test-executions/{test_execution.id}/rerun-calls/",
                {
                    "rerun_type": "eval_only",
                    "select_all": True,
                },
                format="json",
            )

        # API should accept the rerun request
        assert response.status_code in [200, 202]


# ============================================================================
# Activity Type Tests - Input/Output Validation
# ============================================================================


@pytest.mark.unit
class TestActivityInputOutputTypes:
    """Tests for Temporal activity input/output type validation."""

    def test_fetch_and_persist_call_result_input_type(self):
        """Verify FetchAndPersistCallResultInput dataclass structure."""
        from simulate.temporal.types.activities import FetchAndPersistCallResultInput

        input_data = FetchAndPersistCallResultInput(
            call_id=str(uuid.uuid4()),
            provider_call_id="vapi-123",
            status="COMPLETED",
            provider="vapi",
            call_type=CallType.INBOUND,
            duration_seconds=120.5,
            end_reason="customer-ended-call",
        )

        assert input_data.call_id is not None
        assert input_data.provider_call_id == "vapi-123"
        assert input_data.status == "COMPLETED"
        assert input_data.call_type == CallType.INBOUND
        assert input_data.duration_seconds == 120.5

    def test_fetch_and_persist_call_result_output_type(self):
        """Verify FetchAndPersistCallResultOutput dataclass structure."""
        from simulate.temporal.types.activities import FetchAndPersistCallResultOutput

        output = FetchAndPersistCallResultOutput(
            success=True,
            message_count=5,
            error=None,
        )

        assert output.success is True
        assert output.message_count == 5
        assert output.error is None

        # Test failed output
        failed_output = FetchAndPersistCallResultOutput(
            success=False,
            message_count=0,
            error="Call not found",
        )
        assert failed_output.success is False
        assert failed_output.error is not None

    def test_run_simulate_evaluations_input_type(self):
        """Verify RunSimulateEvaluationsInput dataclass structure."""
        from simulate.temporal.types.activities import RunSimulateEvaluationsInput

        input_data = RunSimulateEvaluationsInput(
            call_execution_id=str(uuid.uuid4()),
            eval_config_ids=[str(uuid.uuid4())],
            skip_existing=True,
        )

        assert input_data.call_execution_id is not None
        assert len(input_data.eval_config_ids) == 1
        assert input_data.skip_existing is True

        # Test with defaults
        input_default = RunSimulateEvaluationsInput(
            call_execution_id=str(uuid.uuid4()),
        )
        assert input_default.eval_config_ids is None
        assert input_default.skip_existing is False

    def test_run_simulate_evaluations_output_type(self):
        """Verify RunSimulateEvaluationsOutput dataclass structure."""
        from simulate.temporal.types.activities import RunSimulateEvaluationsOutput

        output = RunSimulateEvaluationsOutput(
            success=True,
            error=None,
        )

        assert output.success is True
        assert output.error is None

    def test_initiate_call_input_has_voice_settings(self):
        """Verify InitiateCallInput includes voice_settings field."""
        from simulate.temporal.types.activities import InitiateCallInput

        input_data = InitiateCallInput(
            call_id=str(uuid.uuid4()),
            call_data={"call_type": "inbound"},
            system_prompt="Test prompt",
            voice_settings={
                "voice_id": "test-voice",
                "speed": 1.0,
                "interrupt_sensitivity": 5,
                "finished_speaking_sensitivity": 5,
                "max_call_duration_in_minutes": 15,
            },
            metadata={},
        )

        assert input_data.voice_settings is not None
        assert input_data.voice_settings["voice_id"] == "test-voice"
        assert input_data.voice_settings["max_call_duration_in_minutes"] == 15

    def test_prepare_call_output_includes_voice_settings(self):
        """Verify PrepareCallOutput includes voice_settings field."""
        from simulate.temporal.types.activities import PrepareCallOutput

        output = PrepareCallOutput(
            is_outbound=False,
            to_number="+1234567890",
            system_prompt="Test prompt",
            voice_settings={
                "voice_id": "test-voice",
                "speed": 1.0,
            },
            metadata={},
            provider="vapi",
            provider_config={},
            max_duration_minutes=15,
            call_data={},
        )

        assert output.voice_settings is not None
        assert output.voice_settings["voice_id"] == "test-voice"


@pytest.mark.unit
class TestCallProcessingGatingRules:
    """Tests for conversation-validity gating helper logic."""

    def test_transcript_with_both_roles_allows_processing(self):
        decide_processing_skip = _ee_processing_gating().decide_processing_skip

        decision = decide_processing_skip(
            message_count=4,
            has_agent_message=True,
            has_customer_message=True,
            duration_seconds=3,
        )

        assert decision.processing_skipped is False
        assert decision.processing_skip_reason == ""

    def test_transcript_missing_customer_skips_processing(self):
        decide_processing_skip = _ee_processing_gating().decide_processing_skip

        decision = decide_processing_skip(
            message_count=2,
            has_agent_message=True,
            has_customer_message=False,
            duration_seconds=30,
        )

        assert decision.processing_skipped is True
        assert "customer" in decision.processing_skip_reason.lower()

    def test_no_transcript_short_duration_skips_processing(self):
        decide_processing_skip = _ee_processing_gating().decide_processing_skip

        decision = decide_processing_skip(
            message_count=0,
            has_agent_message=False,
            has_customer_message=False,
            duration_seconds=2,
        )

        assert decision.processing_skipped is True
        assert "too short" in decision.processing_skip_reason.lower()


@pytest.mark.integration
@pytest.mark.django_db
class TestPersistProcessingSkipStateActivity:
    """Integration tests for persist_processing_skip_state activity."""

    def test_persists_processing_state_in_call_metadata(self, call_execution):
        from simulate.temporal.activities.small import persist_processing_skip_state
        from simulate.temporal.types.activities import PersistProcessingSkipStateInput

        async_to_sync(persist_processing_skip_state)(
            PersistProcessingSkipStateInput(
                call_id=str(call_execution.id),
                processing_skipped=True,
                processing_skip_reason="No valid conversation",
            )
        )

        refreshed_call = CallExecution.objects.get(id=call_execution.id)
        assert refreshed_call.call_metadata["processing_skipped"] is True
        assert (
            refreshed_call.call_metadata["processing_skip_reason"]
            == "No valid conversation"
        )


# ============================================================================
# Heartbeat Configuration Tests
# ============================================================================


@pytest.mark.unit
class TestHeartbeatConfiguration:
    """Tests to verify heartbeat_timeout is configured for activities with Heartbeater."""

    def test_workflow_has_heartbeat_timeout_for_fetch_and_persist(self):
        """Verify CallExecutionWorkflow sets heartbeat_timeout for fetch_and_persist_call_result."""
        import ast
        import inspect

        CallExecutionWorkflow = _ee_call_execution_workflow().CallExecutionWorkflow

        source = inspect.getsource(CallExecutionWorkflow.run)

        # Check that heartbeat_timeout is used with fetch_and_persist_call_result
        assert "fetch_and_persist_call_result" in source
        assert "heartbeat_timeout" in source

    def test_workflow_has_heartbeat_timeout_for_run_simulate_evaluations(self):
        """Verify CallExecutionWorkflow sets heartbeat_timeout for run_simulate_evaluations."""
        import inspect

        CallExecutionWorkflow = _ee_call_execution_workflow().CallExecutionWorkflow

        source = inspect.getsource(CallExecutionWorkflow.run)

        # Check that heartbeat_timeout is used with run_simulate_evaluations
        assert "run_simulate_evaluations" in source
        assert "heartbeat_timeout" in source

    def test_workflow_has_heartbeat_timeout_for_run_tool_call_evaluation(self):
        """Verify CallExecutionWorkflow sets heartbeat_timeout for run_tool_call_evaluation."""
        import inspect

        CallExecutionWorkflow = _ee_call_execution_workflow().CallExecutionWorkflow

        source = inspect.getsource(CallExecutionWorkflow.run)

        assert "run_tool_call_evaluation" in source
        assert "heartbeat_timeout" in source

    def test_workflow_has_tool_eval_versioning(self):
        """Verify CallExecutionWorkflow uses workflow.patched for tool-eval-activity.

        The tool-eval-activity patch lives in the eval-only branch (delegated
        from CallExecutionWorkflow.run via _run_eval_only_mode), so inspect the
        whole class source rather than just the run() method.
        """
        import inspect

        CallExecutionWorkflow = _ee_call_execution_workflow().CallExecutionWorkflow

        source = inspect.getsource(CallExecutionWorkflow)
        assert "tool-eval-activity" in source

    def test_eval_only_mode_has_tool_eval_versioning(self):
        """Verify _run_eval_only_mode uses workflow.patched for tool-eval-activity."""
        import inspect

        CallExecutionWorkflow = _ee_call_execution_workflow().CallExecutionWorkflow

        source = inspect.getsource(CallExecutionWorkflow._run_eval_only_mode)
        assert "tool-eval-activity" in source
        assert "run_tool_call_evaluation" in source

    def test_test_execution_workflow_has_heartbeat_timeout_for_create_records(self):
        """Verify TestExecutionWorkflow sets heartbeat_timeout for create_call_execution_records."""
        import inspect

        from simulate.temporal.workflows.test_execution_workflow import (
            TestExecutionWorkflow,
        )

        source = inspect.getsource(TestExecutionWorkflow.run)

        # Check that heartbeat_timeout is used with create_call_execution_records
        assert "create_call_execution_records" in source
        assert "heartbeat_timeout" in source


# ============================================================================
# Type Validation Tests for Tool Call Evaluation
# ============================================================================


@pytest.mark.unit
class TestToolCallEvaluationTypes:
    """Tests for RunToolCallEvaluationInput/Output dataclass types."""

    def test_run_tool_call_evaluation_input_type(self):
        """Verify RunToolCallEvaluationInput dataclass structure."""
        from simulate.temporal.types.activities import RunToolCallEvaluationInput

        input_data = RunToolCallEvaluationInput(
            call_execution_id=str(uuid.uuid4()),
        )

        assert input_data.call_execution_id is not None

    def test_run_tool_call_evaluation_output_type(self):
        """Verify RunToolCallEvaluationOutput dataclass structure."""
        from simulate.temporal.types.activities import RunToolCallEvaluationOutput

        output = RunToolCallEvaluationOutput(success=True, error=None)
        assert output.success is True
        assert output.error is None

        output_error = RunToolCallEvaluationOutput(
            success=False, error="Something failed"
        )
        assert output_error.success is False
        assert output_error.error == "Something failed"


# ============================================================================
# Registry Tests for Tool Call Evaluation
# ============================================================================


@pytest.mark.unit
class TestToolCallEvaluationRegistry:
    """Tests for run_tool_call_evaluation activity registration."""

    def test_run_tool_call_evaluation_is_registered(self):
        """Verify run_tool_call_evaluation is registered on tasks_xl queue."""
        from tfc.temporal.common.registry import get_all_activities

        all_activities = get_all_activities()
        activity_names = [getattr(a, "__name__", str(a)) for a in all_activities]
        assert "run_tool_call_evaluation" in activity_names


# ============================================================================
# Vapi call result: one exact read of the initiated call per attempt
# ============================================================================


def _raw_response(status: int, content: bytes) -> Response:
    response = Response()
    response.status_code = status
    response._content = content
    return response


_PERMANENT_ANSWERS: dict[str, Callable[[], Response]] = {
    "unauthorized": lambda: _vapi_response(401),
    "not-found": lambda: _vapi_response(404),
    "other-call-id": lambda: _vapi_response(200, _vapi_call("other-call")),
    "missing-call-id": lambda: _vapi_response(200, {"status": "ended"}),
    "null-call-id": lambda: _vapi_response(200, {"id": None, "status": "ended"}),
    "integer-call-id": lambda: _vapi_response(200, {"id": 123, "status": "ended"}),
    "empty-call-id": lambda: _vapi_response(200, {"id": "", "status": "ended"}),
    "malformed-json": lambda: _raw_response(200, b"{"),
    "redirect": lambda: _vapi_response(
        302, location="https://elsewhere.example/call/other-call"
    ),
}


class _Clock:
    """Wall clock plus an offset; the last offset repeats."""

    def __init__(self, *offsets: float) -> None:
        self.offsets = list(offsets)

    def __call__(self) -> datetime:
        offset = self.offsets.pop(0) if len(self.offsets) > 1 else self.offsets[0]
        return datetime.now(UTC) + timedelta(seconds=offset)


async def _transcript_rows(call_execution: CallExecution) -> list[tuple[str, str]]:
    return [
        (row.speaker_role, row.content)
        async for row in call_execution.transcripts.order_by("start_time_ms")
    ]


@pytest.mark.integration
@pytest.mark.requires_ee
class TestVapiResultRead:
    """The main read makes one GET of the initiated call and refuses the rest."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", sorted(_PERMANENT_ANSWERS))
    async def test_permanent_answer_is_refused_after_one_get(
        self, call_execution: CallExecution, case: str
    ) -> None:
        from temporalio.exceptions import ApplicationError

        activity = _ee_voice_large().fetch_and_persist_call_result
        http = _VapiHttp(_PERMANENT_ANSWERS[case]())
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch("ee.voice.services.voice_engine.time.sleep") as sleep,
            pytest.raises(ApplicationError) as refused,
        ):
            await _result_read_env().run(activity, _read_input(call_execution))

        assert refused.value.type == "VapiCallDataFetchError"
        assert refused.value.non_retryable
        # Never followed, never retried inside the attempt.
        assert http.urls == ["https://vapi.example/call/vapi-call"]
        sleep.assert_not_called()
        await call_execution.arefresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.PENDING
        assert call_execution.provider_call_data is None
        assert call_execution.service_provider_call_id is None
        assert call_execution.duration_seconds is None
        assert not await call_execution.transcripts.aexists()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_success_body_mentioning_a_limit_is_stored(
        self, call_execution: CallExecution
    ) -> None:
        activity = _ee_voice_large().fetch_and_persist_call_result
        payload = _vapi_call("vapi-call")
        payload["artifact"]["messages"][1]["message"] = "My plan limit exceeded today"
        http = _VapiHttp(_vapi_response(200, payload))
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch("ee.voice.services.voice_engine.time.sleep") as sleep,
            _rehost_stub(),
            patch("ee.usage.services.emitter.emit"),
        ):
            result = await _result_read_env().run(activity, _read_input(call_execution))

        assert result.success, result.error
        assert result.verified_provider_call_id == "vapi-call"
        assert len(http.requests) == 1
        sleep.assert_not_called()
        await call_execution.arefresh_from_db()
        assert call_execution.provider_call_data["vapi"]["id"] == "vapi-call"
        assert ("user", "My plan limit exceeded today") in await _transcript_rows(
            call_execution
        )

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_read_past_its_budget_is_retryable_and_writes_nothing(
        self, call_execution: CallExecution
    ) -> None:
        from ee.voice.exceptions import (
            VapiCallDataFetchError,
            VapiPermanentCallDataFetchError,
        )

        activity = _ee_voice_large().fetch_and_persist_call_result
        http = _VapiHttp(_vapi_response(200, _vapi_call("vapi-call")), delay=0.5)
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch(
                "ee.voice.services.vapi_service.CALL_RESULT_READ_BUDGET_SECONDS", 0.05
            ),
            _rehost_stub() as rehost,
            pytest.raises(VapiCallDataFetchError) as abandoned,
        ):
            await _result_read_env().run(activity, _read_input(call_execution))
        # The abandoned read finishes in its thread; its answer is discarded.
        await asyncio.sleep(1)

        assert not isinstance(abandoned.value, VapiPermanentCallDataFetchError)
        assert len(http.requests) == 1
        rehost.assert_not_awaited()
        await call_execution.arefresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.PENDING
        assert call_execution.provider_call_data is None
        assert not await call_execution.transcripts.aexists()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_attempt_without_time_to_write_makes_no_read(
        self, call_execution: CallExecution
    ) -> None:
        from ee.voice.exceptions import VapiCallDataFetchError

        activity = _ee_voice_large().fetch_and_persist_call_result
        http = _VapiHttp(_vapi_response(200, _vapi_call("vapi-call")))
        # A 90 s attempt that started 80 s ago has 10 s left.
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            pytest.raises(VapiCallDataFetchError),
        ):
            await _result_read_env(started_ago=80).run(
                activity, _read_input(call_execution)
            )

        assert http.requests == []
        await call_execution.arefresh_from_db()
        assert call_execution.provider_call_data is None

    @pytest.mark.parametrize(
        ("env_kwargs", "anchor", "seconds"),
        [
            pytest.param(
                {"schedule_to_close": None, "scheduled_ago": 400},
                "started_time",
                90,
                id="no-schedule-to-close",
            ),
            pytest.param(
                {"attempt": 8, "scheduled_ago": 315},
                "scheduled_time",
                360,
                id="later-attempt",
            ),
            pytest.param({}, "started_time", 90, id="attempt-bound-first"),
        ],
    )
    def test_write_deadline_is_the_earlier_of_attempt_and_window(
        self, env_kwargs: dict[str, Any], anchor: str, seconds: int
    ) -> None:
        voice_large = _ee_voice_large()
        env = _result_read_env(**env_kwargs)
        deadline = env.run(voice_large._activity_write_deadline)
        assert deadline == getattr(env.info, anchor) + timedelta(seconds=seconds)
        if anchor == "scheduled_time":
            # Anchored on the first attempt, not on this attempt's schedule.
            later = env.info.current_attempt_scheduled_time + timedelta(seconds=360)
            assert deadline < later

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_attempt_late_in_the_window_writes_nothing(
        self, call_execution: CallExecution
    ) -> None:
        from ee.voice.exceptions import VapiCallDataFetchError

        activity = _ee_voice_large().fetch_and_persist_call_result
        linked = await CreateCallExecution.objects.acreate(
            phone_number_id="phone-id",
            to_number="+15555550100",
            system_prompt="",
            metadata={},
            voice_settings={},
            call_execution=call_execution,
            status=CreateCallExecution.CallStatus.FAILED,
        )
        call_execution.status = CallExecution.CallStatus.FAILED
        await call_execution.asave(update_fields=["status"])
        http = _VapiHttp(_vapi_response(200, _vapi_call("vapi-call")))
        # The attempt starts 315 s into the 360 s window; the read takes 35 s.
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch("ee.voice.services.vapi_service._utc_now", _Clock(0, 35)),
            _rehost_stub(),
            pytest.raises(VapiCallDataFetchError),
        ):
            await _result_read_env(attempt=8, scheduled_ago=315).run(
                activity, _read_input(call_execution)
            )

        assert len(http.requests) == 1
        await call_execution.arefresh_from_db()
        await linked.arefresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.provider_call_data is None
        assert not await call_execution.transcripts.aexists()
        assert linked.status == CreateCallExecution.CallStatus.FAILED

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_margin_reached_during_the_rehost_saves_nothing_further(
        self, call_execution: CallExecution
    ) -> None:
        from ee.voice.exceptions import VapiCallDataFetchError

        activity = _ee_voice_large().fetch_and_persist_call_result
        linked = await CreateCallExecution.objects.acreate(
            phone_number_id="phone-id",
            to_number="+15555550100",
            system_prompt="",
            metadata={},
            voice_settings={},
            call_execution=call_execution,
            status=CreateCallExecution.CallStatus.FAILED,
        )
        http = _VapiHttp(_vapi_response(200, _vapi_call("vapi-call")))
        # A 90 s attempt: the read ends with time to spare, then the rehost
        # runs to 80 s, inside the 15 s write margin.
        clock = _Clock(0)

        async def slow_rehost(*args: Any, **_kwargs: Any) -> tuple[str, int]:
            clock.offsets = [80.0]
            return f"s3://{args[2]}", 10

        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch("ee.voice.services.vapi_service._utc_now", clock),
            patch(_REHOST_TARGET, new=AsyncMock(side_effect=slow_rehost)) as rehost,
            patch("ee.usage.services.emitter.emit"),
            pytest.raises(VapiCallDataFetchError),
        ):
            await _result_read_env().run(activity, _read_input(call_execution))

        assert len(http.requests) == 1
        rehost.assert_awaited()
        await call_execution.arefresh_from_db()
        await linked.arefresh_from_db()
        # Step 5 saves nothing: no rehosted recording and no linked status.
        assert call_execution.recording_url != "s3://recording"
        assert not call_execution.recording_available
        assert linked.status == CreateCallExecution.CallStatus.FAILED

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_persist_merges_provider_data_written_before_the_lock(
        self, call_execution: CallExecution
    ) -> None:
        activity = _ee_voice_large().fetch_and_persist_call_result
        call_execution.provider_call_data = {"initial": "before"}
        await call_execution.asave(update_fields=["provider_call_data"])

        real_select_for_update = CallExecution.objects.select_for_update
        updated = False

        def commit_before_lock(*args: Any, **kwargs: Any) -> Any:
            nonlocal updated
            if not updated:
                updated = True
                CallExecution.objects.filter(pk=call_execution.pk).update(
                    provider_call_data={"initial": "before", "assistant_id": "a-1"}
                )
            return real_select_for_update(*args, **kwargs)

        http = _VapiHttp(_vapi_response(200, _vapi_call("vapi-call")))
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            _rehost_stub(),
            patch("ee.usage.services.emitter.emit"),
            patch.object(
                CallExecution.objects,
                "select_for_update",
                side_effect=commit_before_lock,
            ),
        ):
            result = await _result_read_env().run(activity, _read_input(call_execution))

        assert result.success, result.error
        assert updated
        await call_execution.arefresh_from_db()
        assert call_execution.provider_call_data["initial"] == "before"
        assert call_execution.provider_call_data["assistant_id"] == "a-1"
        assert call_execution.provider_call_data["vapi"]["id"] == "vapi-call"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_deadline_passing_while_waiting_for_the_lock_writes_nothing(
        self, call_execution: CallExecution
    ) -> None:
        from ee.voice.exceptions import VapiCallDataFetchError

        activity = _ee_voice_large().fetch_and_persist_call_result
        linked = await CreateCallExecution.objects.acreate(
            phone_number_id="phone-id",
            to_number="+15555550100",
            system_prompt="",
            metadata={},
            voice_settings={},
            call_execution=call_execution,
            status=CreateCallExecution.CallStatus.FAILED,
        )
        call_execution.status = CallExecution.CallStatus.FAILED
        await call_execution.asave(update_fields=["status"])
        http = _VapiHttp(_vapi_response(200, _vapi_call("vapi-call")))
        clock = _Clock(0)
        real_select_for_update = CallExecution.objects.select_for_update
        waited_for_lock = False

        def expire_during_lock_wait(*args: Any, **kwargs: Any) -> Any:
            nonlocal waited_for_lock
            waited_for_lock = True
            # The deadline passes while persist() waits for the row lock.
            clock.offsets = [80.0]
            return real_select_for_update(*args, **kwargs)

        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch("ee.voice.services.vapi_service._utc_now", clock),
            patch.object(
                CallExecution.objects,
                "select_for_update",
                side_effect=expire_during_lock_wait,
            ),
            _rehost_stub() as rehost,
            patch("ee.usage.services.emitter.emit") as emit,
            pytest.raises(VapiCallDataFetchError),
        ):
            await _result_read_env().run(activity, _read_input(call_execution))

        assert waited_for_lock
        assert len(http.requests) == 1
        rehost.assert_not_awaited()
        emit.assert_not_called()
        await call_execution.arefresh_from_db()
        await linked.arefresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.provider_call_data is None
        assert not await call_execution.transcripts.aexists()
        assert linked.status == CreateCallExecution.CallStatus.FAILED


_TIMING_PROBES: list[tuple[int, datetime, datetime, datetime, Any]] = []


@workflow.defn
class _AttemptTimingWorkflow:
    @workflow.run
    async def run(self) -> None:
        await workflow.execute_activity(
            "probe_attempt_timing",
            start_to_close_timeout=timedelta(seconds=90),
            schedule_to_close_timeout=timedelta(seconds=360),
            retry_policy=RESULT_READ_RETRY_POLICY,
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_attempt_timing_reported_by_the_sdk(
    temporal_test_server_options: dict[str, str],
) -> None:
    """started_time is this attempt's start; scheduled_time is the first schedule."""
    from temporalio import activity
    from temporalio.exceptions import ApplicationError
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    @activity.defn(name="probe_attempt_timing")
    async def probe() -> None:
        info = activity.info()
        _TIMING_PROBES.append(
            (
                info.attempt,
                info.scheduled_time,
                info.current_attempt_scheduled_time,
                info.started_time,
                info.schedule_to_close_timeout,
            )
        )
        if info.attempt == 1:
            raise ApplicationError("Retry once")

    _TIMING_PROBES.clear()
    queue = f"attempt-timing-{uuid.uuid4()}"
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[_AttemptTimingWorkflow],
            activities=[probe],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            await env.client.execute_workflow(
                _AttemptTimingWorkflow.run, id=queue, task_queue=queue
            )

    (first, second) = _TIMING_PROBES
    assert (first[0], second[0]) == (1, 2)
    # The first attempt's schedule and the whole window, on every attempt.
    assert second[1] == first[1]
    assert first[4] == second[4] == timedelta(seconds=360)
    assert second[2] > first[2]
    # Each attempt reports its own start.
    assert second[3] > first[3]
    assert second[3] >= second[2]


async def _run_result_read(
    temporal_test_server_options: dict[str, str],
    arg: FetchAndPersistCallResultInput,
) -> BaseException | None:
    """Run one result read on a real worker; return the workflow's failure."""
    from temporalio.client import WorkflowFailureError
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    queue = f"vapi-result-{uuid.uuid4()}"
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[VapiResultReadWorkflow],
            activities=[_ee_voice_large().fetch_and_persist_call_result],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            try:
                await env.client.execute_workflow(
                    VapiResultReadWorkflow.run, arg, id=queue, task_queue=queue
                )
            except WorkflowFailureError as failed:
                return failed.cause
    return None


@pytest.mark.integration
@pytest.mark.requires_ee
class TestVapiResultReadRetries:
    """Temporal owns retries: one GET per attempt inside the read's window."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("failures", "case"),
        [
            pytest.param([_vapi_response(503)], "503", id="503-then-200"),
            pytest.param([_vapi_response(429)] * 4, "429", id="429-for-60s"),
        ],
    )
    async def test_transient_answers_are_ridden_out_and_stored_once(
        self,
        call_execution: CallExecution,
        temporal_test_server_options: dict[str, str],
        failures: list[Response],
        case: str,
    ) -> None:
        http = _VapiHttp(*failures, _vapi_response(200, _vapi_call("vapi-call")))
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch("ee.voice.services.voice_engine.time.sleep") as sleep,
            _rehost_stub(),
            patch("ee.usage.services.emitter.emit") as emit,
        ):
            failure = await _run_result_read(
                temporal_test_server_options, _read_input(call_execution)
            )

        assert failure is None, case
        assert len(http.requests) == len(failures) + 1
        sleep.assert_not_called()
        # One usage event: only the attempt that read the call meters it.
        emit.assert_called_once()
        assert emit.call_args.args[0].event_id == _storage_event_id(
            call_execution.pk, "vapi-call", "recording"
        )
        await call_execution.arefresh_from_db()
        assert call_execution.provider_call_data["vapi"]["id"] == "vapi-call"
        assert await _transcript_rows(call_execution) == [
            ("assistant", "Hello"),
            ("user", "Hi there"),
        ]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_rate_limit_for_the_whole_window_ends_unavailable(
        self,
        call_execution: CallExecution,
        temporal_test_server_options: dict[str, str],
    ) -> None:
        from temporalio.exceptions import ActivityError, ApplicationError
        from temporalio.exceptions import TimeoutError as ActivityTimeoutError

        workflow_module = _ee_call_execution_workflow()
        http = _VapiHttp(_vapi_response(429))
        with patch.dict(os.environ, VAPI_TEST_ENV), _serve_vapi(http):
            failure = await _run_result_read(
                temporal_test_server_options, _read_input(call_execution)
            )

        # Attempts at about 0, 5, 15, 35, 75, 135, 195, 255 and 315 s.
        assert len(http.requests) == 9
        assert isinstance(failure, ActivityError)
        assert isinstance(failure.cause, ApplicationError | ActivityTimeoutError)
        assert workflow_module._is_unavailable_result_read(failure)
        await call_execution.arefresh_from_db()
        assert call_execution.provider_call_data is None
        assert not await call_execution.transcripts.aexists()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_cleanup_rides_out_rate_limiting_then_stores_the_call(
        self,
        call_execution: CallExecution,
        temporal_test_server_options: dict[str, str],
    ) -> None:
        from ee.usage.schemas.event_types import BillingEventType

        http = _VapiHttp(
            *[_vapi_response(429)] * 4, _vapi_response(200, _vapi_call("vapi-call"))
        )
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            _rehost_stub(),
            patch("ee.usage.services.emitter.emit") as emit,
        ):
            failure = await _run_result_read(
                temporal_test_server_options,
                _read_input(
                    call_execution,
                    status=CallExecution.CallStatus.FAILED,
                    allow_missing_provider_data=True,
                    duration_seconds=None,
                ),
            )

        assert failure is None
        assert len(http.requests) == 5
        await call_execution.arefresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.provider_call_data["vapi"]["id"] == "vapi-call"
        assert call_execution.recording_url == "s3://recording"
        assert call_execution.cost_cents == 5
        events = [call.args[0] for call in emit.call_args_list]
        assert {event.event_type for event in events} == {
            BillingEventType.VOICE_RECORDING_STORAGE
        }
        assert [event.event_id for event in events] == [
            _storage_event_id(call_execution.pk, "vapi-call", "recording")
        ]


@pytest.mark.integration
@pytest.mark.requires_ee
class TestVapiCleanupRead:
    """The cleanup read stores only the initiated call, else status only."""

    def _cleanup_env(self, attempt: int, scheduled_ago: float) -> Any:
        return _result_read_env(
            attempt=attempt,
            scheduled_ago=scheduled_ago,
            start_to_close=120,
            schedule_to_close=240,
        )

    def _cleanup_input(self, call_execution: CallExecution) -> Any:
        return _read_input(
            call_execution,
            status=CallExecution.CallStatus.FAILED,
            allow_missing_provider_data=True,
            duration_seconds=None,
            end_reason="Call monitoring failed: lost",
        )

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_cleanup_retries_a_timeout_then_stores_the_call(
        self, call_execution: CallExecution
    ) -> None:
        from ee.voice.exceptions import VapiCallDataFetchError

        activity = _ee_voice_large().fetch_and_persist_call_result
        http = _VapiHttp(ReadTimeout(), _vapi_response(200, _vapi_call("vapi-call")))
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            _rehost_stub(),
            patch("ee.usage.services.emitter.emit"),
        ):
            with pytest.raises(VapiCallDataFetchError):
                await self._cleanup_env(1, 0).run(
                    activity, self._cleanup_input(call_execution)
                )
            await call_execution.arefresh_from_db()
            assert call_execution.status == CallExecution.CallStatus.PENDING
            result = await self._cleanup_env(2, 5).run(
                activity, self._cleanup_input(call_execution)
            )

        assert result.success, result.error
        assert len(http.requests) == 2
        await call_execution.arefresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.provider_call_data["vapi"]["id"] == "vapi-call"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("answer", "attempt", "seconds_in"),
        [
            pytest.param(_vapi_response(404), 1, 0, id="permanent"),
            # Attempt 6 at 150 s: 60 s backoff + 45 s read + 15 s margin end at
            # 270 s, past the 240 s window.
            pytest.param(ReadTimeout(), 6, 150, id="last-attempt"),
        ],
    )
    async def test_cleanup_of_another_calls_payload_is_status_only(
        self,
        call_execution: CallExecution,
        answer: Response | Exception,
        attempt: int,
        seconds_in: float,
    ) -> None:
        activity = _ee_voice_large().fetch_and_persist_call_result
        other = _vapi_call("customer-leg", cost=0.9, costBreakdown={"tts": 0.9})
        call_execution.provider_call_data = {"vapi": other}
        await call_execution.asave(update_fields=["provider_call_data"])
        env = self._cleanup_env(attempt, 0)
        frozen = env.info.scheduled_time + timedelta(seconds=seconds_in)
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(_VapiHttp(answer)),
            patch(
                "ee.voice.temporal.activities.voice_large._utc_now",
                return_value=frozen,
            ),
            _rehost_stub() as rehost,
            patch("ee.usage.services.emitter.emit") as emit,
        ):
            result = await env.run(activity, self._cleanup_input(call_execution))

        assert result.success, result.error
        assert result.verified_provider_call_id is None
        # This version says it checked, so the missing id counts as unverified.
        assert result.result_id_checked is True
        rehost.assert_not_awaited()
        emit.assert_not_called()
        await call_execution.arefresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.ended_reason == "Call monitoring failed: lost"
        assert call_execution.provider_call_data == {"vapi": other}
        assert call_execution.cost_cents is None
        assert call_execution.recording_url is None

    @pytest.mark.parametrize(
        ("attempt", "seconds_in", "window", "policy", "remain"),
        [
            # Next attempt at 35 + 40 s, then 45 s read and 15 s margin: 135 s.
            pytest.param(4, 35, 240, RESULT_READ_RETRY_POLICY, True, id="fits"),
            # 180 + 60 + 45 + 15 = 300 s: past the 240 s window.
            pytest.param(6, 180, 240, RESULT_READ_RETRY_POLICY, False, id="last"),
            # 120 + 60 + 45 + 15 = 240 s: still fits, ending at the deadline.
            pytest.param(6, 120, 240, RESULT_READ_RETRY_POLICY, True, id="exact"),
            # No policy in the activity info: the result-read policy applies.
            pytest.param(3, 0, 240, None, True, id="no-policy-info"),
            pytest.param(2, 0, None, DB_RETRY_POLICY, True, id="under-cap"),
            pytest.param(3, 0, 240, DB_RETRY_POLICY, False, id="cap-reached"),
            # Without a window the cap is the only rule; this policy has none.
            pytest.param(50, 9999, None, RESULT_READ_RETRY_POLICY, True, id="no-cap"),
        ],
    )
    def test_last_cleanup_attempt_rule(
        self,
        attempt: int,
        seconds_in: float,
        window: float | None,
        policy: RetryPolicy | None,
        remain: bool,
    ) -> None:
        voice_large = _ee_voice_large()
        env = _result_read_env(
            attempt=attempt,
            start_to_close=120,
            schedule_to_close=window,
            retry_policy=policy,
        )
        frozen = env.info.scheduled_time + timedelta(seconds=seconds_in)
        with patch.object(voice_large, "_utc_now", return_value=frozen):
            assert env.run(voice_large._cleanup_attempts_remain) is remain

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", ["redirect", "not-found", "other-call-id"])
    async def test_cleanup_after_a_refused_poll_is_one_get_then_status_only(
        self, call_execution: CallExecution, case: str
    ) -> None:
        """The failure cleanup reads the refused call once; the guard refuses it again."""
        activity = _ee_voice_large().fetch_and_persist_call_result
        # The monitor stored the duration its polls verified before the refusal.
        call_execution.duration_seconds = 40
        await call_execution.asave(update_fields=["duration_seconds"])
        error = "Call monitoring failed: Failed to get call: Access denied."
        http = _VapiHttp(_PERMANENT_ANSWERS[case]())
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            _rehost_stub() as rehost,
            patch("ee.usage.services.emitter.emit") as emit,
        ):
            result = await self._cleanup_env(1, 0).run(
                activity,
                _read_input(
                    call_execution,
                    status=CallExecution.CallStatus.FAILED,
                    allow_missing_provider_data=True,
                    duration_seconds=None,
                    end_reason=error,
                ),
            )

        assert result.success, result.error
        assert result.verified_provider_call_id is None
        assert http.urls == ["https://vapi.example/call/vapi-call"]
        rehost.assert_not_awaited()
        emit.assert_not_called()
        await call_execution.arefresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.ended_reason == error
        assert call_execution.provider_call_data is None
        assert call_execution.duration_seconds == 40
        assert not await call_execution.transcripts.aexists()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_cleanup_of_the_initiated_call_extracts_artifacts(
        self, call_execution: CallExecution
    ) -> None:
        from ee.usage.schemas.event_types import BillingEventType

        activity = _ee_voice_large().fetch_and_persist_call_result
        call_execution.provider_call_data = {"vapi": _vapi_call("vapi-call")}
        await call_execution.asave(update_fields=["provider_call_data"])
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(_VapiHttp(_vapi_response(404))),
            _rehost_stub(),
            patch("ee.usage.services.emitter.emit") as emit,
        ):
            result = await self._cleanup_env(1, 0).run(
                activity, self._cleanup_input(call_execution)
            )

        assert result.success, result.error
        await call_execution.arefresh_from_db()
        assert call_execution.recording_url == "s3://recording"
        assert call_execution.cost_cents == 5
        events = [call.args[0] for call in emit.call_args_list]
        # The cleanup bills no call cost; storage usage carries the call id.
        assert [(event.event_type, event.event_id) for event in events] == [
            (
                BillingEventType.VOICE_RECORDING_STORAGE,
                _storage_event_id(call_execution.pk, "vapi-call", "recording"),
            )
        ]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_one_storage_event_across_retry_and_cleanup(
        self, call_execution: CallExecution
    ) -> None:
        from ee.voice.exceptions import VapiCallDataFetchError
        from ee.voice.services.vapi_service import VapiService

        activity = _ee_voice_large().fetch_and_persist_call_result
        original = VapiService.extract_verified_costs
        failed_once: list[bool] = []

        async def fail_after_the_emit(service: Any, *args: Any, **kwargs: Any) -> Any:
            if not failed_once:
                failed_once.append(True)
                raise VapiCallDataFetchError("VAPI call data unavailable.")
            return await original(service, *args, **kwargs)

        http = _VapiHttp(_vapi_response(200, _vapi_call("vapi-call")))
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            _rehost_stub(),
            patch.object(VapiService, "extract_verified_costs", fail_after_the_emit),
            patch("ee.usage.services.emitter.emit") as emit,
        ):
            with pytest.raises(VapiCallDataFetchError):
                await _result_read_env().run(activity, _read_input(call_execution))
            retry = await _result_read_env(attempt=2, scheduled_ago=5).run(
                activity, _read_input(call_execution)
            )
            cleanup = await self._cleanup_env(1, 0).run(
                activity, self._cleanup_input(call_execution)
            )

        assert retry.success and cleanup.success
        event_ids = {call.args[0].event_id for call in emit.call_args_list}
        assert emit.call_count == 3
        assert event_ids == {
            _storage_event_id(call_execution.pk, "vapi-call", "recording")
        }
        assert len(await _transcript_rows(call_execution)) == 2

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_transcripts_are_stored_once_per_run(
        self, call_execution: CallExecution
    ) -> None:
        from simulate.models.test_execution import CallTranscript

        activity = _ee_voice_large().fetch_and_persist_call_result
        hung: list[bool] = []

        async def rehost_hangs_once(*args: Any, **kwargs: Any) -> tuple[str, int]:
            if not hung:
                hung.append(True)
                # The attempt is cancelled at its timeout while rehosting.
                raise asyncio.CancelledError
            return f"s3://{args[2]}", 10

        http = _VapiHttp(_vapi_response(200, _vapi_call("vapi-call")))
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch(_REHOST_TARGET, new=AsyncMock(side_effect=rehost_hangs_once)),
            patch("ee.usage.services.emitter.emit"),
        ):
            with pytest.raises(asyncio.CancelledError):
                await _result_read_env().run(activity, _read_input(call_execution))
            # The verified payload and its transcripts stay after the hang.
            assert len(await _transcript_rows(call_execution)) == 2
            await _result_read_env(attempt=2, scheduled_ago=95).run(
                activity, _read_input(call_execution)
            )
            assert len(await _transcript_rows(call_execution)) == 2

            # Enrichment adds the customer's tool calls; the cleanup keeps them.
            await CallTranscript.objects.acreate(
                call_execution=call_execution,
                speaker_role=CallTranscript.SpeakerRole.TOOL_CALLS,
                content="lookup_order",
                start_time_ms=3000,
                end_time_ms=3000,
            )
            cleanup = await self._cleanup_env(1, 0).run(
                activity, self._cleanup_input(call_execution)
            )

        assert cleanup.success, cleanup.error
        rows = await _transcript_rows(call_execution)
        assert len(rows) == 3
        assert (CallTranscript.SpeakerRole.TOOL_CALLS, "lookup_order") in rows


def _enrichment_input(call_execution: CallExecution, **kwargs: Any) -> Any:
    from simulate.temporal.types.activities import FetchClientCallInput

    values: dict[str, Any] = {
        "call_id": str(call_execution.pk),
        "call_type": CallType.INBOUND.value,
        "client_provider": "vapi",
        "client_api_key": "customer-key",
        "client_assistant_id": "customer-assistant",
        "expected_provider_call_id": "vapi-call",
    }
    values.update(kwargs)
    return FetchClientCallInput(**values)


def _customer_leg(call_id: str = "leg", **extra: Any) -> dict[str, Any]:
    leg = _vapi_call(
        call_id,
        analysis={"summary": "Customer summary", "successEvaluation": "true"},
        endedReason="assistant-ended-call",
        costs=[{"type": "voice", "characters": 100, "cost": 0.05}],
    )
    leg["artifact"]["messages"].append(
        {
            "role": "tool_calls",
            "toolCalls": [{"function": {"name": "lookup_order"}}],
            "secondsFromStart": 3,
        }
    )
    leg["artifact"]["recording"] = {
        "mono": {"combinedUrl": "https://r.example/leg.wav"},
        "stereoUrl": "https://r.example/leg-stereo.wav",
    }
    leg.update(extra)
    return leg


@pytest.mark.integration
@pytest.mark.requires_ee
class TestVerifiedClientCallData:
    """The customer leg of a verified result, read by its id."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_sip_outbound_reads_the_initiated_call_with_the_customer_key(
        self, call_execution: CallExecution
    ) -> None:
        from ee.voice.services.vapi_service import VapiService
        from ee.voice.temporal.activities.voice_xl import (
            fetch_verified_client_call_data,
        )

        http = _VapiHttp(_vapi_response(200, _customer_leg("sip-call")))
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch.object(VapiService, "list_calls") as search,
        ):
            result = await _result_read_env().run(
                fetch_verified_client_call_data,
                _enrichment_input(
                    call_execution,
                    call_type=CallType.OUTBOUND.value,
                    expected_provider_call_id="sip-call",
                    read_initiated_call=True,
                ),
            )

        assert result.success, result.error
        search.assert_not_called()
        assert http.urls == ["https://vapi.example/call/sip-call"]
        assert http.requests[0].headers["authorization"] == "Bearer customer-key"
        await call_execution.arefresh_from_db()
        assert call_execution.customer_call_id == "sip-call"
        # The initiated call's own columns are filled where empty.
        assert call_execution.call_summary == "Customer summary"
        assert call_execution.recording_url == "https://r.example/leg-stereo.wav"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stored_id", "carried"),
        [("other-call", False), ("sip-call", True)],
        ids=["stored-other-call", "stored-initiated-call"],
    )
    async def test_recording_carries_over_only_from_the_initiated_call(
        self, call_execution: CallExecution, stored_id: str, carried: bool
    ) -> None:
        from ee.voice.temporal.activities.voice_xl import (
            fetch_verified_client_call_data,
        )

        rehosted = {"combined": f"s3://{stored_id}.wav"}
        call_execution.provider_call_data = {
            "vapi": {"id": stored_id, "recording": rehosted}
        }
        await call_execution.asave(update_fields=["provider_call_data"])
        http = _VapiHttp(_vapi_response(200, _customer_leg("sip-call")))
        with patch.dict(os.environ, VAPI_TEST_ENV), _serve_vapi(http):
            result = await _result_read_env().run(
                fetch_verified_client_call_data,
                _enrichment_input(
                    call_execution,
                    call_type=CallType.OUTBOUND.value,
                    expected_provider_call_id="sip-call",
                    read_initiated_call=True,
                ),
            )

        assert result.success, result.error
        await call_execution.arefresh_from_db()
        stored = call_execution.provider_call_data["vapi"]
        assert stored["id"] == "sip-call"
        assert stored.get("recording") == (rehosted if carried else None)
        assert call_execution.customer_cost_breakdown

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_discovery_needs_the_initiated_call_as_anchor(
        self, call_execution: CallExecution
    ) -> None:
        from ee.voice.services.vapi_service import VapiService
        from ee.voice.temporal.activities.voice_xl import (
            fetch_verified_client_call_data,
        )

        primary = _vapi_call("other-call")
        call_execution.provider_call_data = {"vapi": primary}
        await call_execution.asave(update_fields=["provider_call_data"])
        http = _VapiHttp(_vapi_response(200, _customer_leg()))
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch.object(VapiService, "list_calls") as search,
        ):
            result = await _result_read_env().run(
                fetch_verified_client_call_data, _enrichment_input(call_execution)
            )

        assert not result.success
        assert result.error == "Stored provider call ID must match the initiated call."
        search.assert_not_called()
        assert http.requests == []
        await call_execution.arefresh_from_db()
        assert call_execution.customer_call_id is None
        assert call_execution.provider_call_data == {"vapi": primary}

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "primary_recording",
        [None, {"combined": "s3://primary.wav"}],
        ids=["primary-without-artifacts", "primary-recording-carried"],
    )
    async def test_discovered_leg_writes_customer_fields_only(
        self,
        call_execution: CallExecution,
        primary_recording: dict[str, str] | None,
    ) -> None:
        from ee.voice.services.vapi_service import VapiService
        from ee.voice.temporal.activities.voice_xl import (
            calculate_voice_csat_score,
            fetch_verified_client_call_data,
        )
        from simulate.models.test_execution import CallTranscript
        from simulate.temporal.types.activities import CalculateVoiceCSATInput

        primary = _vapi_call("vapi-call")
        primary["customer"] = {"number": "+15550002222"}
        primary["artifact"]["variableValues"] = {
            "phoneNumber": {"number": "+15550001111"}
        }
        del primary["artifact"]["recording"]
        if primary_recording:
            primary["recording"] = primary_recording
        call_execution.provider_call_data = {"vapi": primary}
        await call_execution.asave(update_fields=["provider_call_data"])
        candidate = {
            "id": "leg",
            "type": "inboundPhoneCall",
            "startedAt": primary["startedAt"],
            "endedAt": primary["endedAt"],
            "customer": {"number": "+15550001111"},
            "artifact": {
                "variableValues": {"phoneNumber": {"number": "+15550002222"}},
                "messages": primary["artifact"]["messages"],
            },
        }
        http = _VapiHttp(_vapi_response(200, _customer_leg()))
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch.object(VapiService, "list_calls", return_value=[candidate]),
        ):
            result = await _result_read_env().run(
                fetch_verified_client_call_data,
                _enrichment_input(
                    call_execution,
                    system_phone_number="+15550001111",
                    customer_phone_number="+15550002222",
                ),
            )
            csat = await _result_read_env().run(
                calculate_voice_csat_score,
                CalculateVoiceCSATInput(call_id=str(call_execution.pk)),
            )

        assert result.success, result.error
        assert http.urls == ["https://vapi.example/call/leg"]
        await call_execution.arefresh_from_db()
        assert call_execution.customer_call_id == "leg"
        assert call_execution.customer_cost_breakdown
        stored = call_execution.provider_call_data["vapi"]
        assert stored["id"] == "leg"
        assert stored.get("recording") == primary_recording
        assert (CallTranscript.SpeakerRole.TOOL_CALLS, "lookup_order") in (
            await _transcript_rows(call_execution)
        )
        # The primary's own columns stay as the verified primary left them.
        assert call_execution.recording_url is None
        assert call_execution.stereo_recording_url is None
        assert call_execution.analysis_data is None
        assert call_execution.call_summary is None
        assert call_execution.ended_reason is None
        assert not call_execution.recording_available
        assert csat.skipped

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [302, 429], ids=["redirect", "rate-limit"])
    async def test_enrichment_read_makes_one_get_and_writes_nothing(
        self, call_execution: CallExecution, status: int
    ) -> None:
        from ee.voice.exceptions import VapiCallDataFetchError
        from ee.voice.temporal.activities.voice_xl import (
            fetch_verified_client_call_data,
        )

        location = "https://elsewhere.example/call/other" if status == 302 else None
        http = _VapiHttp(_vapi_response(status, location=location))
        arg = _enrichment_input(
            call_execution,
            call_type=CallType.OUTBOUND.value,
            expected_provider_call_id="sip-call",
            read_initiated_call=True,
        )
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch("ee.voice.services.voice_engine.time.sleep") as sleep,
        ):
            if status == 429:
                with pytest.raises(VapiCallDataFetchError):
                    await _result_read_env().run(fetch_verified_client_call_data, arg)
            else:
                result = await _result_read_env().run(
                    fetch_verified_client_call_data, arg
                )
                assert not result.success
                assert result.error == "Client call data was refused."

        assert http.urls == ["https://vapi.example/call/sip-call"]
        sleep.assert_not_called()
        await call_execution.arefresh_from_db()
        assert call_execution.customer_call_id is None
        assert call_execution.provider_call_data is None

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_null_artifact_handling_is_unchanged(
        self, call_execution: CallExecution
    ) -> None:
        from ee.voice.semantics import FAGICallData
        from ee.voice.services.vapi_service import VapiService
        from ee.voice.temporal.activities.voice_xl import (
            fetch_verified_client_call_data,
        )

        # Ranking two candidates, one with a null artifact, no longer fails.
        started = "2026-01-01T00:00:00Z"
        candidates = [
            {
                "id": "a",
                "type": "inboundPhoneCall",
                "startedAt": started,
                "phoneNumber": {"number": "+15550000002"},
                "customer": {"number": "+15550000001"},
                # Our "user" is the customer's own assistant, there the "bot".
                "messages": [{"role": "bot", "message": "hello support"}],
            },
            {
                "id": "b",
                "type": "inboundPhoneCall",
                "startedAt": "2026-01-01T00:00:05Z",
                "artifact": None,
                "phoneNumber": {"number": "+15550000002"},
                "customer": {"number": "+15550000001"},
            },
        ]
        ours = FAGICallData(
            call_id="ours",
            call_type="inbound",
            status="completed",
            assistant_id="",
            system_phone_number="+15550000001",
            customer_phone_number="+15550000002",
            system_phone_number_id="",
            transcript_available=False,
            recording_available=False,
            recording_url=None,
            log_url=None,
            created_at=None,
            updated_at=None,
            started_at=started,
            ended_at=None,
            duration_seconds=0.0,
            cost=0.0,
            raw_log={
                "vapi": {
                    "messages": [{"role": "user", "message": "hello support"}],
                }
            },
        )
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            patch.object(VapiService, "list_calls", return_value=candidates),
        ):
            match = VapiService(api_key="customer-key")._find_customer_vapi_call_id(
                "customer-key", "customer-assistant", ours
            )
        # A candidate whose artifact is null is scored like one without an
        # artifact instead of failing the whole search: the best match wins.
        assert match == "a"

        # A leg without an artifact is reported as a failed enrichment.
        http = _VapiHttp(_vapi_response(200, {"id": "sip-call", "artifact": None}))
        with patch.dict(os.environ, VAPI_TEST_ENV), _serve_vapi(http):
            result = await _result_read_env().run(
                fetch_verified_client_call_data,
                _enrichment_input(
                    call_execution,
                    call_type=CallType.OUTBOUND.value,
                    expected_provider_call_id="sip-call",
                    read_initiated_call=True,
                ),
            )
        assert not result.success

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_sip_outbound_enrichment_retry_stores_tool_calls_once(
        self, call_execution: CallExecution
    ) -> None:
        from ee.voice.temporal.activities.voice_xl import (
            fetch_verified_client_call_data,
        )
        from simulate.models.test_execution import CallTranscript

        await CallTranscript.objects.abulk_create(
            [
                CallTranscript(
                    call_execution=call_execution,
                    speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
                    content="Hello",
                    start_time_ms=1000,
                    end_time_ms=1500,
                ),
                CallTranscript(
                    call_execution=call_execution,
                    speaker_role=CallTranscript.SpeakerRole.USER,
                    content="Hi there",
                    start_time_ms=2000,
                    end_time_ms=2500,
                ),
            ]
        )
        leg = _customer_leg("sip-call")
        leg["artifact"]["messages"].append(
            {
                "role": "tool_call_result",
                "result": {"order": "42"},
                "secondsFromStart": 4,
            }
        )
        leg["artifact"]["logUrl"] = "https://r.example/sip-call.log"
        http = _VapiHttp(_vapi_response(200, leg))
        arg = _enrichment_input(
            call_execution,
            call_type=CallType.OUTBOUND.value,
            expected_provider_call_id="sip-call",
            read_initiated_call=True,
        )
        real_select_for_update = CallExecution.objects.select_for_update
        lock_calls = 0

        def track_lock(*args: Any, **kwargs: Any) -> Any:
            nonlocal lock_calls
            lock_calls += 1
            return real_select_for_update(*args, **kwargs)

        interrupted = False

        async def interrupt_first_log_ingest(*_args: Any, **_kwargs: Any) -> None:
            nonlocal interrupted
            if not interrupted:
                interrupted = True
                raise asyncio.CancelledError

        expected_rows = [
            (CallTranscript.SpeakerRole.ASSISTANT, "Hello"),
            (CallTranscript.SpeakerRole.USER, "Hi there"),
            (CallTranscript.SpeakerRole.TOOL_CALLS, "lookup_order"),
            (CallTranscript.SpeakerRole.TOOL_CALL_RESULT, '{"order": "42"}'),
        ]
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch.object(
                CallExecution.objects,
                "select_for_update",
                side_effect=track_lock,
            ),
            patch(
                "ee.voice.temporal.activities.voice_xl._ingest_customer_logs",
                new=AsyncMock(side_effect=interrupt_first_log_ingest),
            ),
        ):
            with pytest.raises(asyncio.CancelledError):
                await _result_read_env().run(fetch_verified_client_call_data, arg)
            assert await _transcript_rows(call_execution) == expected_rows

            result = await _result_read_env(attempt=2).run(
                fetch_verified_client_call_data, arg
            )

        assert result.success, result.error
        assert lock_calls >= 2
        assert await _transcript_rows(call_execution) == expected_rows


@pytest.mark.integration
@pytest.mark.requires_ee
class TestVerifiedDerivations:
    """Metrics, billing and every by-id read use the initiated call only."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stored_id", "written"),
        [("other-call", False), ("vapi-call", True)],
        ids=["stored-other-call", "control"],
    )
    async def test_metrics_come_only_from_the_initiated_calls_payload(
        self, call_execution: CallExecution, stored_id: str, written: bool
    ) -> None:
        from simulate.temporal.types.activities import (
            CalculateConversationMetricsInput,
        )

        activity = _ee_voice_large().calculate_conversation_metrics
        call_execution.provider_call_data = {"vapi": _vapi_call(stored_id)}
        await call_execution.asave(update_fields=["provider_call_data"])
        with patch.dict(os.environ, VAPI_TEST_ENV):
            await _result_read_env().run(
                activity,
                CalculateConversationMetricsInput(
                    call_id=str(call_execution.pk),
                    provider="vapi",
                    expected_provider_call_id="vapi-call",
                ),
            )

        await call_execution.arefresh_from_db()
        assert (call_execution.customer_latency_metrics is not None) is written

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_deduct_retry_reuses_its_event_id(
        self, call_execution: CallExecution
    ) -> None:
        from simulate.temporal.types.activities import DeductCostInput

        deduct = _ee_voice_large().deduct_call_cost
        call_execution.duration_seconds = 120
        await call_execution.asave(update_fields=["duration_seconds"])
        arg = DeductCostInput(call_id=str(call_execution.pk), org_id="org", cost=0)
        with patch("ee.usage.services.emitter.emit") as emit:
            await _result_read_env(workflow_run_id="run-1").run(deduct, arg)
            await _result_read_env(attempt=2, workflow_run_id="run-1").run(deduct, arg)
            await _result_read_env(workflow_run_id="run-2").run(deduct, arg)

        from ee.usage.schemas.event_types import BillingEventType

        events = [call.args[0] for call in emit.call_args_list]
        voice_ids = [
            e.event_id for e in events if e.event_type == BillingEventType.VOICE_CALL
        ]
        model_ids = [
            e.event_id for e in events if e.event_type == "rl_environment_model_micros"
        ]
        first, retry, rerun = voice_ids
        assert first == retry
        assert rerun != first
        org_id = str(events[0].org_id)
        if _voice_minutes_are_retired(org_id):
            m_first, m_retry, m_rerun = model_ids
            assert m_first == m_retry
            assert m_rerun != m_first
            assert m_first != first
        else:
            assert model_ids == []

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("duration_seconds", "minutes"),
        [
            (1, 10 / 60),
            (10, 10 / 60),
            (11, 11 / 60),
            (59, 59 / 60),
            (60, 1.0),
            (61, 61 / 60),
        ],
    )
    async def test_deduct_bills_voice_per_second_with_10s_minimum(
        self, call_execution: CallExecution, duration_seconds: int, minutes: float
    ) -> None:
        """VOICE_CALL carries fractional minutes (per second, 10 s minimum),
        never whole minutes."""
        from simulate.temporal.types.activities import DeductCostInput

        deduct = _ee_voice_large().deduct_call_cost
        call_execution.duration_seconds = duration_seconds
        await call_execution.asave(update_fields=["duration_seconds"])
        arg = DeductCostInput(call_id=str(call_execution.pk), org_id="org", cost=0)
        with patch("ee.usage.services.emitter.emit") as emit:
            await _result_read_env(workflow_run_id="run-1").run(deduct, arg)

        from ee.usage.schemas.event_types import BillingEventType

        events = [c.args[0] for c in emit.call_args_list]
        voice_events = [
            e for e in events if e.event_type == BillingEventType.VOICE_CALL
        ]
        model_events = [
            e for e in events if e.event_type == "rl_environment_model_micros"
        ]
        (event,) = voice_events
        assert event.amount == pytest.approx(minutes, abs=1e-6)
        assert event.properties["duration_seconds"] == duration_seconds
        org_id = str(event.org_id)
        if _voice_minutes_are_retired(org_id):
            (model_event,) = model_events
            assert model_event.amount > 0
            assert model_event.properties["duration_seconds"] == duration_seconds
            assert model_event.properties["call_type"] == "native_voice"
            assert len(events) == 2
        else:
            assert model_events == []
            assert len(events) == 1

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(
                lambda: _vapi_response(200, _vapi_call("other-call")), id="other-id"
            ),
            pytest.param(
                lambda: _vapi_response(302, location="https://elsewhere.example/c"),
                id="redirect",
            ),
        ],
    )
    async def test_every_by_id_read_refuses_another_call(
        self, call_execution: CallExecution, answer: Callable[[], Response]
    ) -> None:
        from temporalio.testing import ActivityEnvironment

        from ee.agenthub.tool_eval_agent.adapters import VapiToolCallAdapter
        from ee.voice.exceptions import VapiApiError
        from ee.voice.services.vapi_service import VapiCallIdentityError, VapiService
        from simulate.temporal.types.activities import MonitorCallInput

        refused = (VapiApiError, VapiCallIdentityError)
        http = _VapiHttp(answer())
        with patch.dict(os.environ, VAPI_TEST_ENV), _serve_vapi(http):
            service = VapiService(api_key="customer-key")
            with pytest.raises(refused):
                service.get_call_recording("vapi-call")
            # Tool evaluation fails closed instead of reading another call.
            with pytest.raises(refused):
                VapiToolCallAdapter().get_tool_call_transcript(
                    call_execution=call_execution,
                    customer_call_id="vapi-call",
                    api_key="customer-key",
                )
            batch = service.get_call_status_batch(["vapi-call"])
            assert batch["vapi-call"]["success"] is False
            monitored = await ActivityEnvironment().run(
                _ee_voice_large().monitor_call_until_complete,
                MonitorCallInput(
                    call_id=str(call_execution.pk),
                    provider_call_id="vapi-call",
                    call_type="inbound",
                    provider="vapi",
                    poll_interval_seconds=0,
                    max_duration_seconds=60,
                ),
            )

        assert not monitored.success and monitored.unreadable
        assert set(http.urls) == {"https://vapi.example/call/vapi-call"}

    @pytest.mark.parametrize(
        ("requested_id", "body"),
        [
            pytest.param("vapi-call", {"id": None, "status": "ended"}, id="null-id"),
            pytest.param("123", {"id": 123, "status": "ended"}, id="integer-id"),
            pytest.param("vapi-call", {"id": "", "status": "ended"}, id="empty-id"),
            pytest.param("", {"id": "", "status": "ended"}, id="empty-requested-id"),
        ],
    )
    def test_fetch_call_refuses_invalid_or_empty_ids(
        self, requested_id: str, body: dict[str, Any]
    ) -> None:
        from ee.voice.services.vapi_service import VapiCallIdentityError, VapiService

        http = _VapiHttp(_vapi_response(200, body))
        with patch.dict(os.environ, VAPI_TEST_ENV), _serve_vapi(http):
            service = VapiService(api_key="customer-key")
            with pytest.raises(VapiCallIdentityError):
                service.fetch_call(requested_id)

        if requested_id:
            assert http.urls == [f"https://vapi.example/call/{requested_id}"]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("answers", "duration"),
        [
            pytest.param(
                [
                    lambda: _vapi_response(
                        200,
                        _vapi_call(
                            "vapi-call",
                            status="in-progress",
                            artifact={
                                "messages": [
                                    {
                                        "role": "bot",
                                        "message": "Hello",
                                        "secondsFromStart": 40,
                                    }
                                ]
                            },
                        ),
                    ),
                    lambda: _vapi_response(404),
                ],
                40,
                id="after-a-verified-poll",
            ),
            pytest.param(
                [lambda: _vapi_response(302, location="https://elsewhere.example/c")],
                0,
                id="first-poll",
            ),
        ],
    )
    async def test_permanent_poll_refusal_ends_monitoring(
        self,
        call_execution: CallExecution,
        answers: list[Callable[[], Response]],
        duration: int,
    ) -> None:
        from temporalio.testing import ActivityEnvironment

        from simulate.temporal.types.activities import MonitorCallInput

        # A rerun reuses the row: an earlier run's duration must not stay.
        call_execution.duration_seconds = 300
        await call_execution.asave(update_fields=["duration_seconds"])
        http = _VapiHttp(*(answer() for answer in answers))
        with patch.dict(os.environ, VAPI_TEST_ENV), _serve_vapi(http):
            result = await ActivityEnvironment().run(
                _ee_voice_large().monitor_call_until_complete,
                MonitorCallInput(
                    call_id=str(call_execution.pk),
                    provider_call_id="vapi-call",
                    call_type="inbound",
                    provider="vapi",
                    poll_interval_seconds=0,
                    max_duration_seconds=14400,
                ),
            )

        assert not result.success
        assert result.unreadable
        assert result.duration_seconds == duration
        assert len(http.requests) == len(answers)
        await call_execution.arefresh_from_db()
        assert call_execution.duration_seconds == duration

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_analyzing_write_replaces_an_earlier_runs_duration(
        self, call_execution: CallExecution
    ) -> None:
        from temporalio.testing import ActivityEnvironment

        from simulate.temporal.activities.small import update_call_status
        from simulate.temporal.types.activities import UpdateCallStatusInput

        call_execution.duration_seconds = 300
        await call_execution.asave(update_fields=["duration_seconds"])
        call_id = str(call_execution.pk)
        await ActivityEnvironment().run(
            update_call_status,
            UpdateCallStatusInput(
                call_id=call_id,
                status=CallExecution.CallStatus.ANALYZING,
                duration_seconds=0,
            ),
        )
        await call_execution.arefresh_from_db()
        assert call_execution.duration_seconds == 0
        await ActivityEnvironment().run(
            update_call_status,
            UpdateCallStatusInput(
                call_id=call_id, status=CallExecution.CallStatus.FAILED
            ),
        )
        await call_execution.arefresh_from_db()
        assert call_execution.duration_seconds == 0


class _StoredObjects:
    """Object storage stand-in: stat, upload and URLs by object key."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def stat_object(self, _bucket: str, key: str) -> Any:
        if key not in self.objects:
            raise FileNotFoundError(key)
        return MagicMock(size=len(self.objects[key]))

    def upload(self, audio_data: dict[str, bytes], *, object_key: str) -> str:
        self.objects[object_key] = audio_data["bytes"]
        return self.url(object_key)

    @staticmethod
    def url(key: str, _bucket: str | None = None) -> str:
        return f"https://store.example/{key}"

    def patches(self) -> list[Any]:
        async def download(_url: Any, **kwargs: Any) -> bytes:
            return f"audio-of-{kwargs.get('call_id')}".encode()

        storage_client = MagicMock()
        storage_client.stat_object.side_effect = self.stat_object
        return [
            patch(
                "simulate.temporal.utils.async_storage._is_fagi_storage_url",
                return_value=False,
            ),
            patch(
                "tfc.utils.storage_client.get_storage_client",
                return_value=storage_client,
            ),
            patch(
                "tfc.utils.storage_client.get_object_url",
                side_effect=lambda bucket, key: self.url(key),
            ),
            patch(
                "simulate.temporal.utils.async_storage.download_audio_from_url_async",
                new=AsyncMock(side_effect=download),
            ),
            patch(
                "simulate.temporal.utils.async_storage._detected_audio_extension",
                return_value="wav",
            ),
            patch("tfc.utils.storage.upload_audio_to_s3", side_effect=self.upload),
        ]


@pytest.mark.integration
@pytest.mark.requires_ee
class TestRecordingIdentityPerRun:
    """The rehost object and its usage event belong to one provider call."""

    def test_only_the_vapi_simulate_key_carries_the_call_id(self) -> None:
        from simulate.temporal.utils.async_storage import (
            _rehost_object_key_base,
            convert_audio_url_to_s3_sync,
        )

        assert _rehost_object_key_base(
            "exec-1", "recording", "project-1", "vapi", "vapi-call"
        ) == ("call-recordings/project-1/vapi/exec-1/vapi-call-recording")
        # The observability (and Retell, Bland) callers pass no call id.
        storage = _StoredObjects()
        response = MagicMock()
        response.content = b"audio"
        response.iter_content.return_value = [b"audio"]
        with ExitStack() as stack:
            for active in storage.patches():
                stack.enter_context(active)
            stack.enter_context(
                patch(
                    "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
                )
            )
            stack.enter_context(
                patch(
                    "simulate.temporal.utils.async_storage.safe_fetch",
                    return_value=response,
                )
            )
            convert_audio_url_to_s3_sync(
                "exec-1",
                "https://r.example/a.wav",
                "recording",
                provider="vapi",
                project_id="project-1",
            )
        assert list(storage.objects) == [
            "call-recordings/project-1/vapi/exec-1/recording.wav"
        ]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_vapi_simulate_caller_keys_by_the_initiated_call(
        self, call_execution: CallExecution
    ) -> None:
        from ee.voice.services.vapi_service import VapiService

        call_execution.provider_call_data = {"vapi": _vapi_call("vapi-call")}
        await call_execution.asave(update_fields=["provider_call_data"])
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _rehost_stub() as rehost,
            patch("ee.usage.services.emitter.emit"),
        ):
            await VapiService(api_key="system-key").extract_and_persist_recordings(
                str(call_execution.pk), expected_provider_call_id="vapi-call"
            )
        assert rehost.await_args.kwargs["provider_call_id"] == "vapi-call"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_rerun_stores_and_meters_its_own_recording(
        self, call_execution: CallExecution
    ) -> None:
        from simulate.services.call_rerun import clear_call_for_rerun

        activity = _ee_voice_large().fetch_and_persist_call_result
        storage = _StoredObjects()
        http = _VapiHttp(
            _vapi_response(200, _vapi_call("run-1-call")),
            _vapi_response(200, _vapi_call("run-2-call")),
        )
        with ExitStack() as stack:
            for active in storage.patches():
                stack.enter_context(active)
            stack.enter_context(patch.dict(os.environ, VAPI_TEST_ENV))
            stack.enter_context(_serve_vapi(http))
            emit = stack.enter_context(patch("ee.usage.services.emitter.emit"))
            await _result_read_env(workflow_run_id="run-1").run(
                activity, _read_input(call_execution, "run-1-call")
            )
            await call_execution.arefresh_from_db()
            first_recording = call_execution.recording_url
            await sync_to_async(clear_call_for_rerun)(call_execution)
            await _result_read_env(workflow_run_id="run-2").run(
                activity, _read_input(call_execution, "run-2-call")
            )

        await call_execution.arefresh_from_db()
        prefix = "call-recordings/unknown-project/vapi"
        run_1_key = f"{prefix}/{call_execution.pk}/run-1-call-recording.wav"
        run_2_key = f"{prefix}/{call_execution.pk}/run-2-call-recording.wav"
        assert first_recording == storage.url(run_1_key)
        # CSAT and evaluation input read this column: run 2's own audio.
        assert call_execution.recording_url == storage.url(run_2_key)
        assert storage.objects[run_2_key] == b"audio-of-run-2-call"
        assert storage.objects[run_1_key] == b"audio-of-run-1-call"
        assert [call.args[0].event_id for call in emit.call_args_list] == [
            _storage_event_id(call_execution.pk, "run-1-call", "recording"),
            _storage_event_id(call_execution.pk, "run-2-call", "recording"),
        ]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_old_worker_attempt_then_verified_attempt(
        self, call_execution: CallExecution
    ) -> None:
        from simulate.models.test_execution import CallTranscript
        from simulate.temporal.utils.async_storage import _rehost_object_key_base

        activity = _ee_voice_large().fetch_and_persist_call_result
        storage = _StoredObjects()
        pk = str(call_execution.pk)
        # The old worker's attempt: payload and transcripts stored, the
        # recording rehosted under its key and metered under its event id.
        call_execution.provider_call_data = {"vapi": _vapi_call("vapi-call")}
        await call_execution.asave(update_fields=["provider_call_data"])
        await CallTranscript.objects.abulk_create(
            [
                CallTranscript(
                    call_execution=call_execution,
                    speaker_role=role,
                    content=content,
                    start_time_ms=start,
                    end_time_ms=start,
                )
                for role, content, start in (
                    ("assistant", "Hello", 1),
                    ("user", "Hi there", 3),
                )
            ]
        )
        old_key = _rehost_object_key_base(pk, "recording", None, "vapi") + ".wav"
        storage.objects[old_key] = b"audio-of-vapi-call"
        old_event = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL, f"futureagi:simulate-recording:{pk}:recording"
            )
        )
        http = _VapiHttp(_vapi_response(200, _vapi_call("vapi-call")))
        with ExitStack() as stack:
            for active in storage.patches():
                stack.enter_context(active)
            stack.enter_context(patch.dict(os.environ, VAPI_TEST_ENV))
            stack.enter_context(_serve_vapi(http))
            emit = stack.enter_context(patch("ee.usage.services.emitter.emit"))
            result = await _result_read_env().run(activity, _read_input(call_execution))

        assert result.verified_provider_call_id == "vapi-call"
        assert len(await _transcript_rows(call_execution)) == 2
        new_key = f"call-recordings/unknown-project/vapi/{pk}/vapi-call-recording.wav"
        assert set(storage.objects) == {old_key, new_key}
        new_event = _storage_event_id(call_execution.pk, "vapi-call", "recording")
        assert [call.args[0].event_id for call in emit.call_args_list] == [new_event]
        # Two storage events in this run at most: the old one and this one.
        assert new_event != old_event


def _activity_error(cause: BaseException) -> Any:
    from temporalio.exceptions import ActivityError

    error = ActivityError(
        "Fetch failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="fetch_and_persist_call_result",
        activity_id="fetch",
        retry_state=None,
    )
    error.__cause__ = cause
    return error


def _read_timeout(kind: str) -> BaseException:
    from temporalio.exceptions import TimeoutError as ActivityTimeoutError
    from temporalio.exceptions import TimeoutType

    return ActivityTimeoutError(
        "Read timed out", type=TimeoutType[kind], last_heartbeat_details=[]
    )


_DERIVED = {
    "calculate_conversation_metrics",
    "fetch_client_call_data",
    "fetch_verified_client_call_data",
    "calculate_voice_csat_score",
    "run_simulate_evaluations",
    "run_tool_call_evaluation",
}


async def _run_call_workflow(
    call_execution: CallExecution,
    fetch: Callable[[Any], Awaitable[Any]],
    *,
    prepare: dict[str, Any] | None = None,
    initiate: dict[str, Any] | None = None,
    monitor_duration: int | None = 120,
    livekit: bool = False,
    markers: Callable[[str], bool] | None = None,
    stubs: dict[str, Callable[[Any], Awaitable[Any]]] | None = None,
) -> tuple[Any, list[tuple[str, Any, dict[str, Any]]], MagicMock]:
    """Run CallExecutionWorkflow with stub activities.

    update_call_status and deduct_call_cost run for real against the database.
    ``stubs`` answers the named activities in place of the fixed responses.
    Returns the workflow result, every scheduled activity and the runtime mock.
    """
    from temporalio.testing import ActivityEnvironment

    from simulate.temporal.activities.small import update_call_status

    mod = _ee_call_execution_workflow()
    deduct_call_cost = _ee_voice_large().deduct_call_cost
    status = CallExecution.CallStatus
    initiated = initiate or {
        "success": True,
        "provider_call_id": "vapi-call",
        "provider_data": {},
    }
    responses: dict[str, Any] = {
        "check_call_balance": mod.CheckBalanceOutput(sufficient=True),
        "prepare_call": mod.PrepareCallOutput(
            **{"is_outbound": False, "provider": "vapi", **(prepare or {})}
        ),
        "initiate_call": initiated,
        "monitor_call_until_complete": mod.MonitorCallOutput(
            success=True, status=status.ANALYZING, duration_seconds=monitor_duration
        ),
        "fetch_client_call_data": mod.FetchClientCallOutput(success=True),
        "fetch_verified_client_call_data": mod.FetchClientCallOutput(success=True),
    }
    calls: list[tuple[str, Any, dict[str, Any]]] = []

    async def execute(name: str, arg: Any = None, **kwargs: Any) -> Any:
        calls.append((name, arg, kwargs))
        if stubs and name in stubs:
            return await stubs[name](arg)
        if name == "update_call_status":
            return await ActivityEnvironment().run(update_call_status, arg)
        if name == "deduct_call_cost":
            return await _result_read_env().run(deduct_call_cost, arg)
        if name == "fetch_and_persist_call_result":
            return await fetch(arg)
        return responses.get(name)

    def start(name: str, arg: Any = None, **kwargs: Any) -> asyncio.Future[Any]:
        calls.append((name, arg, kwargs))
        done: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        done.set_result(None)
        return done

    with patch.object(mod, "workflow") as runtime:
        runtime.patched.side_effect = markers or (lambda _marker: True)
        runtime.info.return_value.workflow_id = "workflow"
        runtime.execute_activity = AsyncMock(side_effect=execute)
        runtime.start_activity = MagicMock(side_effect=start)
        runtime.wait_condition = AsyncMock()
        execution = mod.CallExecutionWorkflow()
        if livekit:
            await execution.call_ended(
                status.ANALYZING, duration_seconds=monitor_duration or 0
            )
        result = await execution.run(
            mod.CallExecutionInput(
                call_id=str(call_execution.pk),
                org_id="org",
                workspace_id="workspace",
                test_workflow_id="parent",
                test_execution_id=str(call_execution.test_execution_id),
            )
        )
    return result, calls, runtime


def _names(calls: list[tuple[str, Any, dict[str, Any]]]) -> list[str]:
    return [name for name, _arg, _kwargs in calls]


def _verified_fetch(provider_call_id: str = "vapi-call") -> Any:
    mod = _ee_call_execution_workflow()

    async def fetch(arg: Any) -> Any:
        if arg.allow_missing_provider_data:
            return mod.FetchAndPersistCallResultOutput(success=True)
        return mod.FetchAndPersistCallResultOutput(
            success=True,
            message_count=2,
            has_agent_message=True,
            has_customer_message=True,
            verified_provider_call_id=provider_call_id,
        )

    return fetch


_CUSTOMER_KEY = {"api_key": "customer-key"}


async def _read_provider_configs(
    call_execution: CallExecution,
    interrupt: BaseException | None,
    *,
    prepare: dict[str, Any],
    initiate: dict[str, Any],
    livekit: bool,
) -> list[dict[str, Any]]:
    """Run the workflow once; return the provider_config of every result read.

    ``interrupt`` is raised by the ONGOING status write, so the run ends in
    the failure cleanup (any error) or in the cancellation cleanup.
    """
    verified = _verified_fetch()
    configs: list[dict[str, Any]] = []

    async def fetch(arg: Any) -> Any:
        configs.append(arg.provider_config)
        return await verified(arg)

    async def interrupted_status(arg: Any) -> None:
        if interrupt is not None and arg.status == CallExecution.CallStatus.ONGOING:
            raise interrupt

    stubs: dict[str, Callable[[Any], Awaitable[Any]]] = {}
    if interrupt is not None:
        stubs["update_call_status"] = interrupted_status
    with patch("ee.usage.services.emitter.emit"):
        await _run_call_workflow(
            call_execution,
            fetch,
            prepare=prepare,
            initiate=initiate,
            livekit=livekit,
            stubs=stubs,
        )
    return configs


@pytest.mark.integration
@pytest.mark.requires_ee
class TestCallResultTrustWorkflow:
    """The workflow derives from a Vapi result only after a verified read."""

    @pytest.mark.parametrize(
        ("outbound", "bridge", "provider", "client_provider", "vapi"),
        [
            pytest.param(False, None, "vapi", "bland", True, id="inbound-vapi"),
            pytest.param(False, None, "livekit", "vapi", False, id="inbound-livekit"),
            pytest.param(True, None, "livekit", "vapi", True, id="sip-vapi"),
            pytest.param(True, None, "vapi", "bland", False, id="sip-bland"),
            pytest.param(True, "web_vapi", "vapi", "bland", True, id="bridge-vapi"),
            pytest.param(True, "web_x", "livekit", "vapi", False, id="bridge-livekit"),
            pytest.param(True, None, "vapi", "", False, id="sip-missing-client"),
            pytest.param(True, None, "vapi", "web_x", False, id="sip-unknown-client"),
            pytest.param(False, None, "", "vapi", False, id="missing-provider"),
            pytest.param(False, None, "unknown", "vapi", False, id="unknown-provider"),
        ],
    )
    def test_result_owner_selects_the_read_options(
        self,
        outbound: bool,
        bridge: str | None,
        provider: str,
        client_provider: str,
        vapi: bool,
    ) -> None:
        """A pure function of workflow state; anything but Vapi keeps dev's."""
        execution = _ee_call_execution_workflow().CallExecutionWorkflow()
        execution._is_outbound = outbound
        execution._provider = provider
        execution._client_provider = client_provider
        execution._initiate_provider_data = {"bridge_type": bridge} if bridge else {}
        assert execution._result_owner_is_vapi() is vapi

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "outbound",
            "client_provider",
            "provider",
            "bridge",
            "client_api_key",
            "main",
            "cleanup",
        ),
        [
            pytest.param(
                True,
                "vapi",
                "livekit",
                None,
                "customer-key",
                _CUSTOMER_KEY,
                _CUSTOMER_KEY,
                id="vapi-sip",
            ),
            pytest.param(
                True,
                "vapi",
                "vapi",
                None,
                "customer-key",
                _CUSTOMER_KEY,
                _CUSTOMER_KEY,
                id="vapi-sip-vapi-provider",
            ),
            pytest.param(
                True,
                "vapi",
                "livekit",
                None,
                None,
                {},
                {},
                id="vapi-sip-no-client-key",
            ),
            pytest.param(
                True,
                "vapi",
                "vapi",
                None,
                "",
                {},
                {},
                id="vapi-sip-vapi-provider-empty-client-key",
            ),
            pytest.param(
                True, "bland", "livekit", None, "customer-key", {}, {}, id="bland-sip"
            ),
            pytest.param(
                True,
                "bland",
                "vapi",
                None,
                "customer-key",
                _CUSTOMER_KEY,
                {},
                id="bland-sip-polled",
            ),
            pytest.param(
                True,
                "retell",
                "livekit",
                "web_retell",
                "customer-key",
                {},
                {},
                id="retell-sip-bridge",
            ),
            pytest.param(
                True,
                "retell",
                "livekit",
                None,
                "customer-key",
                {},
                {},
                id="retell-sip",
            ),
            pytest.param(
                True,
                "bland",
                "vapi",
                "web_vapi",
                "customer-key",
                {},
                {},
                id="vapi-owned-bridge",
            ),
            pytest.param(
                False,
                "bland",
                "vapi",
                None,
                "customer-key",
                {},
                {},
                id="vapi-inbound",
            ),
        ],
    )
    async def test_read_credentials_per_result_owner(
        self,
        call_execution: CallExecution,
        outbound: bool,
        client_provider: str,
        provider: str,
        bridge: str | None,
        client_api_key: str | None,
        main: dict[str, str],
        cleanup: dict[str, str],
    ) -> None:
        """Every read of a Vapi-owned result uses the customer's key.

        For any other owner the main read passes the monitor's config and the
        failure and cancellation cleanup reads pass none.
        """
        options: dict[str, Any] = {
            "prepare": {
                "is_outbound": outbound,
                "provider": provider,
                "client_provider": client_provider,
                "client_api_key": client_api_key,
            },
            "initiate": {
                "success": True,
                "provider_call_id": "vapi-call",
                "provider_data": {"bridge_type": bridge} if bridge else {},
            },
            "livekit": provider == "livekit",
        }
        main_reads = await _read_provider_configs(call_execution, None, **options)
        failed_reads = await _read_provider_configs(
            call_execution, RuntimeError("Status write failed"), **options
        )
        cancelled_reads = await _read_provider_configs(
            call_execution, asyncio.CancelledError(), **options
        )

        assert main_reads == [main]
        assert failed_reads == [cleanup]
        assert cancelled_reads == [cleanup]

    def _assert_voice_billing_events(
        self,
        emit: MagicMock,
        call_execution: CallExecution,
        *,
        duration_seconds: int | None = None,
        expected_minutes: float | None = None,
    ) -> None:
        from ee.usage.schemas.event_types import BillingEventType

        events = [c.args[0] for c in emit.call_args_list]
        voice_events = [
            e for e in events if e.event_type == BillingEventType.VOICE_CALL
        ]
        model_events = [
            e for e in events if e.event_type == "rl_environment_model_micros"
        ]
        (voice_event,) = voice_events
        if duration_seconds is not None:
            assert voice_event.properties["duration_seconds"] == duration_seconds
        if expected_minutes is not None:
            assert voice_event.amount == expected_minutes
        org_id = str(voice_event.org_id)
        if _voice_minutes_are_retired(org_id):
            from uuid import UUID

            (model_event,) = model_events
            assert UUID(model_event.event_id).version == 5
            assert model_event.amount > 0
            assert model_event.properties["call_type"] == "native_voice"
            assert model_event.properties["source_id"] == str(call_execution.id)
            if duration_seconds is not None:
                assert model_event.properties["duration_seconds"] == duration_seconds
            assert len(events) == 2
        else:
            assert model_events == []
            assert len(events) == 1

    def _assert_unavailable(
        self,
        result: Any,
        calls: list[tuple[str, Any, dict[str, Any]]],
        emit: MagicMock,
        call_execution: CallExecution,
        *,
        error: str = "Could not fetch or store the call result.",
        billed_seconds: int | None = 120,
    ) -> None:
        names = _names(calls)
        assert result.status == CallExecution.CallStatus.FAILED
        assert result.error == error
        # One result read: the storage-failure path never reads again.
        assert names.count("fetch_and_persist_call_result") == 1
        assert names.count("deduct_call_cost") == 1
        assert not _DERIVED.intersection(names)
        skip = next(
            arg for name, arg, _ in calls if name == "persist_processing_skip_state"
        )
        assert skip.processing_skipped
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert call_execution.ended_reason == error
        if billed_seconds:
            self._assert_voice_billing_events(
                emit, call_execution, duration_seconds=billed_seconds
            )
        else:
            emit.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "cause",
        [
            pytest.param("hung-read", id="hung-read"),
            pytest.param("START_TO_CLOSE", id="start-to-close"),
            pytest.param("HEARTBEAT", id="heartbeat"),
            pytest.param("SCHEDULE_TO_CLOSE", id="schedule-to-close"),
            pytest.param("permanent", id="not-found"),
            pytest.param("failed-result", id="result-not-stored"),
        ],
    )
    async def test_unavailable_vapi_result_bills_the_monitored_duration_only(
        self, call_execution: CallExecution, cause: str
    ) -> None:
        from temporalio.exceptions import ApplicationError

        mod = _ee_call_execution_workflow()
        reads: list[Any] = []

        async def fetch(arg: Any) -> Any:
            reads.append(arg)
            if cause == "failed-result":
                return mod.FetchAndPersistCallResultOutput(success=False)
            if cause in ("hung-read", "permanent"):
                raise _activity_error(
                    ApplicationError(
                        "VAPI call data unavailable.",
                        type="VapiCallDataFetchError",
                        non_retryable=cause == "permanent",
                    )
                )
            raise _activity_error(_read_timeout(cause))

        with patch("ee.usage.services.emitter.emit") as emit:
            result, calls, _ = await _run_call_workflow(call_execution, fetch)

        await call_execution.arefresh_from_db()
        assert call_execution.duration_seconds == 120
        self._assert_unavailable(result, calls, emit, call_execution)
        assert len(reads) == 1
        read_options = next(
            kwargs
            for name, _arg, kwargs in calls
            if name == "fetch_and_persist_call_result"
        )
        assert read_options["retry_policy"] == RESULT_READ_RETRY_POLICY
        assert read_options["start_to_close_timeout"] == timedelta(seconds=90)
        assert read_options["schedule_to_close_timeout"] == timedelta(seconds=360)

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_livekit_monitored_sip_outbound_reads_with_the_customer_key(
        self, call_execution: CallExecution
    ) -> None:
        from temporalio.exceptions import ApplicationError

        reads: list[Any] = []

        async def customer_only(arg: Any) -> Any:
            reads.append(arg)
            raise _activity_error(
                ApplicationError(
                    "VAPI call data unavailable.", type="VapiCallDataFetchError"
                )
            )

        with patch("ee.usage.services.emitter.emit") as emit:
            result, calls, _ = await _run_call_workflow(
                call_execution,
                customer_only,
                prepare={
                    "is_outbound": True,
                    "provider": "livekit",
                    "client_provider": "vapi",
                    "client_api_key": "customer-key",
                },
                livekit=True,
            )

        await call_execution.arefresh_from_db()
        self._assert_unavailable(result, calls, emit, call_execution)
        assert [read.provider_config for read in reads] == [{"api_key": "customer-key"}]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_timeout_after_a_verified_store_keeps_that_payload(
        self, call_execution: CallExecution
    ) -> None:
        from simulate.models.test_execution import CallTranscript

        payload = _vapi_call("vapi-call")

        async def stored_then_hung(arg: Any) -> Any:
            # Step 1 stored the verified payload; then the rehost hung.
            await CallExecution.objects.filter(pk=call_execution.pk).aupdate(
                provider_call_data={"vapi": payload}
            )
            await CallTranscript.objects.acreate(
                call_execution=call_execution,
                speaker_role=CallTranscript.SpeakerRole.USER,
                content="Hi there",
                start_time_ms=3,
                end_time_ms=4,
            )
            raise _activity_error(_read_timeout("START_TO_CLOSE"))

        with patch("ee.usage.services.emitter.emit") as emit:
            result, calls, _ = await _run_call_workflow(
                call_execution, stored_then_hung
            )

        await call_execution.arefresh_from_db()
        self._assert_unavailable(result, calls, emit, call_execution)
        assert call_execution.provider_call_data == {"vapi": payload}
        assert await _transcript_rows(call_execution) == [("user", "Hi there")]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "verified_id",
        [None, "other-call"],
        ids=["no-verified-id", "verified-another-call"],
    )
    async def test_unverified_result_derives_nothing(
        self, call_execution: CallExecution, verified_id: str | None
    ) -> None:
        mod = _ee_call_execution_workflow()
        other = _vapi_call("other-call", recording={"combined": "s3://other.wav"})
        call_execution.provider_call_data = {"vapi": other}
        await call_execution.asave(update_fields=["provider_call_data"])

        async def unverified(arg: Any) -> Any:
            return mod.FetchAndPersistCallResultOutput(
                success=True,
                message_count=2,
                has_agent_message=True,
                has_customer_message=True,
                verified_provider_call_id=verified_id,
            )

        with patch("ee.usage.services.emitter.emit") as emit:
            result, calls, _ = await _run_call_workflow(
                call_execution,
                unverified,
                prepare={
                    "enable_tool_evaluation": True,
                    "client_uses_own_provider": True,
                    "client_api_key": "customer-key",
                },
            )

        await call_execution.arefresh_from_db()
        self._assert_unavailable(
            result,
            calls,
            emit,
            call_execution,
            error="The call result could not be verified.",
        )
        # What the read stored stays; nothing reads that recording.
        assert call_execution.provider_call_data == {"vapi": other}

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_metrics_finish_before_the_customer_leg_is_read(
        self, call_execution: CallExecution
    ) -> None:
        mod = _ee_call_execution_workflow()
        metrics_done = asyncio.Event()
        leg_read_after_metrics: list[bool] = []

        async def slow_metrics(_arg: Any) -> None:
            # An activity started alongside metrics would run during this wait.
            await asyncio.sleep(0.05)
            metrics_done.set()

        async def read_leg(_arg: Any) -> Any:
            leg_read_after_metrics.append(metrics_done.is_set())
            return mod.FetchClientCallOutput(success=True)

        with patch("ee.usage.services.emitter.emit") as emit:
            result, calls, _ = await _run_call_workflow(
                call_execution,
                _verified_fetch(),
                prepare={
                    "enable_tool_evaluation": True,
                    "client_uses_own_provider": True,
                    "client_api_key": "customer-key",
                },
                stubs={
                    "calculate_conversation_metrics": slow_metrics,
                    "fetch_verified_client_call_data": read_leg,
                },
            )

        names = _names(calls)
        assert result.status == CallExecution.CallStatus.COMPLETED
        assert names.count("deduct_call_cost") == 1
        self._assert_voice_billing_events(emit, call_execution)
        # The leg is read once, and only after the metrics activity finished.
        assert leg_read_after_metrics == [True]
        metrics = names.index("calculate_conversation_metrics")
        enrichment = names.index("fetch_verified_client_call_data")
        assert metrics < enrichment
        assert "fetch_client_call_data" not in names
        assert calls[metrics][1].expected_provider_call_id == "vapi-call"
        assert calls[metrics][1].client_provider is None
        leg = calls[enrichment][1]
        assert (leg.expected_provider_call_id, leg.read_initiated_call) == (
            "vapi-call",
            False,
        )
        assert enrichment < names.index("calculate_voice_csat_score")
        assert "run_simulate_evaluations" in names
        assert "run_tool_call_evaluation" in names

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_verified_sip_outbound_reads_the_leg_by_its_id(
        self, call_execution: CallExecution
    ) -> None:
        reads: list[Any] = []
        verified = _verified_fetch("sip-call")

        async def fetch(arg: Any) -> Any:
            reads.append(arg)
            return await verified(arg)

        with patch("ee.usage.services.emitter.emit"):
            result, calls, _ = await _run_call_workflow(
                call_execution,
                fetch,
                prepare={
                    "is_outbound": True,
                    "client_provider": "vapi",
                    "client_api_key": "customer-key",
                },
                initiate={"success": True, "provider_call_id": "sip-call"},
            )

        names = _names(calls)
        assert result.status == CallExecution.CallStatus.COMPLETED
        assert reads[0].provider_config == {"api_key": "customer-key"}
        leg = calls[names.index("fetch_verified_client_call_data")][1]
        assert leg.read_initiated_call is True
        assert leg.expected_provider_call_id == "sip-call"
        assert leg.client_api_key == "customer-key"
        metrics = calls[names.index("calculate_conversation_metrics")][1]
        assert metrics.client_provider == "vapi"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("prepare", "livekit", "enrichment"),
        [
            pytest.param(
                {"provider": "livekit", "client_provider": "vapi"},
                True,
                None,
                id="livekit-inbound",
            ),
            pytest.param(
                {
                    "is_outbound": True,
                    "client_provider": "bland",
                    "client_api_key": "customer-key",
                },
                False,
                "fetch_verified_client_call_data",
                id="bland-sip-outbound",
            ),
        ],
    )
    async def test_non_vapi_result_enforces_call_result_trust(
        self,
        call_execution: CallExecution,
        prepare: dict[str, Any],
        livekit: bool,
        enrichment: str | None,
    ) -> None:
        mod = _ee_call_execution_workflow()

        async def stored(arg: Any) -> Any:
            return mod.FetchAndPersistCallResultOutput(
                success=True,
                message_count=2,
                has_agent_message=True,
                has_customer_message=True,
                verified_provider_call_id=arg.provider_call_id,
            )

        with patch("ee.usage.services.emitter.emit"):
            result, calls, runtime = await _run_call_workflow(
                call_execution, stored, prepare=prepare, livekit=livekit
            )

        names = _names(calls)
        assert result.status == CallExecution.CallStatus.COMPLETED
        patched = [call.args[0] for call in runtime.patched.call_args_list]
        assert "call-result-trust-v1" in patched
        assert "call-result-trust-all-providers-v1" in patched
        assert "fetch_client_call_data" not in names
        if enrichment:
            assert enrichment in names
        metrics = calls[names.index("calculate_conversation_metrics")][1]
        assert metrics.expected_provider_call_id == "vapi-call"
        read_options = calls[names.index("fetch_and_persist_call_result")][2]
        assert read_options["retry_policy"] == PROVIDER_RETRY_POLICY
        assert read_options["start_to_close_timeout"] == timedelta(minutes=5)
        assert read_options["schedule_to_close_timeout"] is None

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "raise_activity_error",
            "prepare",
            "livekit",
            "monitor_duration",
            "billed_minutes",
            "expected_config",
        ),
        [
            pytest.param(
                True,
                {},
                False,
                120,
                2,
                {},
                id="inbound-activity-cancelled",
            ),
            pytest.param(
                False,
                {},
                False,
                120,
                2,
                {},
                id="inbound-direct-cancelled",
            ),
            pytest.param(
                True,
                {
                    "is_outbound": True,
                    "provider": "livekit",
                    "client_provider": "vapi",
                    "client_api_key": "customer-key",
                },
                True,
                95,
                round(95 / 60, 6),
                {"api_key": "customer-key"},
                id="sip-outbound-livekit-cancelled",
            ),
            pytest.param(
                True,
                {},
                False,
                0,
                None,
                {},
                id="zero-monitor-cancelled",
            ),
        ],
    )
    async def test_cancellation_during_vapi_read_bills_and_stops_cleanly(
        self,
        call_execution: CallExecution,
        raise_activity_error: bool,
        prepare: dict[str, Any],
        livekit: bool,
        monitor_duration: int,
        billed_minutes: int | float | None,
        expected_config: dict[str, str],
    ) -> None:
        from temporalio.exceptions import CancelledError as ActivityCancelledError

        if monitor_duration == 0:
            call_execution.duration_seconds = 300
            await call_execution.asave(update_fields=["duration_seconds"])

        create_call = await CreateCallExecution.objects.acreate(
            phone_number_id=VAPI_PHONE_NUMBER_ID,
            to_number="+1234567890",
            system_prompt="Test prompt",
            metadata={},
            voice_settings={},
            call_execution=call_execution,
            status=CreateCallExecution.CallStatus.ONGOING,
        )
        reads: list[Any] = []

        async def cancelled(arg: Any) -> Any:
            reads.append(arg)
            if raise_activity_error:
                raise _activity_error(ActivityCancelledError("Activity canceled"))
            raise asyncio.CancelledError

        with patch("ee.usage.services.emitter.emit") as emit:
            result, calls, _ = await _run_call_workflow(
                call_execution,
                cancelled,
                prepare=prepare,
                monitor_duration=monitor_duration,
                livekit=livekit,
            )

        names = _names(calls)
        assert result.status == CallExecution.CallStatus.CANCELLED
        assert len(reads) == 1
        assert reads[0].provider_config == expected_config
        assert names.count("deduct_call_cost") == 1
        assert "report_workflow_error" not in names
        assert "persist_processing_skip_state" not in names
        assert not _DERIVED.intersection(names)
        signal_arg = next(
            arg for name, arg, _ in calls if name == "signal_call_completed"
        )
        assert signal_arg.status == CallExecution.CallStatus.CANCELLED.value
        assert signal_arg.failed is True
        await call_execution.arefresh_from_db()
        await create_call.arefresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.CANCELLED
        assert call_execution.ended_reason == "cancelled"
        assert call_execution.ended_at is not None
        assert call_execution.duration_seconds == monitor_duration
        assert create_call.status == CreateCallExecution.CallStatus.CANCELLED
        if billed_minutes is not None:
            self._assert_voice_billing_events(
                emit,
                call_execution,
                duration_seconds=monitor_duration,
                expected_minutes=billed_minutes,
            )
        else:
            emit.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_cancellation_during_non_vapi_read_keeps_existing_handling(
        self, call_execution: CallExecution
    ) -> None:
        mod = _ee_call_execution_workflow()

        async def cancelled(arg: Any) -> Any:
            if arg.allow_missing_provider_data:
                return mod.FetchAndPersistCallResultOutput(success=True)
            raise asyncio.CancelledError

        with patch("ee.usage.services.emitter.emit") as emit:
            result, calls, runtime = await _run_call_workflow(
                call_execution,
                cancelled,
                prepare={"provider": "livekit", "client_provider": "vapi"},
                livekit=True,
            )

        reads = [
            arg for name, arg, _ in calls if name == "fetch_and_persist_call_result"
        ]
        patched = [call.args[0] for call in runtime.patched.call_args_list]
        assert result.status == CallExecution.CallStatus.CANCELLED
        assert "cancel-vapi-result-read-v1" not in patched
        assert [(read.status, read.end_reason) for read in reads[1:]] == [
            (CallExecution.CallStatus.CANCELLED, "cancelled")
        ]
        assert "deduct_call_cost" not in _names(calls)
        emit.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "monitor_duration", [0, None], ids=["zero-monitor", "untimed-poll"]
    )
    async def test_billing_uses_the_monitored_duration_only(
        self, call_execution: CallExecution, monitor_duration: int | None
    ) -> None:
        with patch("ee.usage.services.emitter.emit") as emit:
            await _run_call_workflow(
                call_execution, _verified_fetch(), monitor_duration=monitor_duration
            )

        await call_execution.arefresh_from_db()
        assert call_execution.duration_seconds == monitor_duration
        emit.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_rerun_with_zero_monitor_bills_nothing(
        self, call_execution: CallExecution
    ) -> None:
        from temporalio.exceptions import ApplicationError

        call_execution.duration_seconds = 300
        await call_execution.asave(update_fields=["duration_seconds"])

        async def hung(arg: Any) -> Any:
            raise _activity_error(
                ApplicationError(
                    "VAPI call data unavailable.", type="VapiCallDataFetchError"
                )
            )

        with patch("ee.usage.services.emitter.emit") as emit:
            result, calls, _ = await _run_call_workflow(
                call_execution, hung, monitor_duration=0
            )

        await call_execution.arefresh_from_db()
        assert call_execution.duration_seconds == 0
        self._assert_unavailable(
            result, calls, emit, call_execution, billed_seconds=None
        )


@pytest.mark.integration
@pytest.mark.requires_ee
class TestVapiCallResultReadFollowups:
    """Follow-up regressions for Vapi call result reads and status polling."""

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_malformed_transcript_finishes_monitoring_and_fails_final_read_once(
        self,
        call_execution: CallExecution,
        temporal_test_server_options: dict[str, str],
    ) -> None:
        from temporalio.exceptions import ActivityError, ApplicationError
        from temporalio.testing import ActivityEnvironment

        from simulate.temporal.types.activities import MonitorCallInput

        payload = _vapi_call(
            "vapi-call",
            status="ended",
            endedReason="customer-ended-call",
            artifact={
                "messages": [
                    {
                        "role": "assistant",
                        "message": "Hello",
                        "secondsFromStart": 1,
                    },
                    {
                        "role": "user",
                        "message": {"text": "hi"},
                        "secondsFromStart": 42,
                    },
                ]
            },
        )

        monitor_http = _VapiHttp(_vapi_response(200, payload))
        with patch.dict(os.environ, VAPI_TEST_ENV), _serve_vapi(monitor_http):
            monitored = await ActivityEnvironment().run(
                _ee_voice_large().monitor_call_until_complete,
                MonitorCallInput(
                    call_id=str(call_execution.pk),
                    provider_call_id="vapi-call",
                    call_type="inbound",
                    provider="vapi",
                    poll_interval_seconds=1,
                    max_duration_seconds=1,
                ),
            )

        assert monitored.success, monitored.error
        assert monitored.status == CallExecution.CallStatus.ANALYZING
        assert monitored.duration_seconds == 42
        assert monitored.end_reason == "customer-ended-call"
        assert len(monitor_http.requests) == 1

        read_http = _VapiHttp(_vapi_response(200, payload))
        with patch.dict(os.environ, VAPI_TEST_ENV), _serve_vapi(read_http):
            failure = await _run_result_read(
                temporal_test_server_options,
                _read_input(
                    call_execution,
                    duration_seconds=monitored.duration_seconds,
                ),
            )

        assert len(read_http.requests) == 1
        assert isinstance(failure, ActivityError)
        assert isinstance(failure.cause, ApplicationError)
        assert failure.cause.type == "VapiCallDataFetchError"
        assert failure.cause.non_retryable is True
        await call_execution.arefresh_from_db()
        assert call_execution.provider_call_data is None
        assert not await call_execution.transcripts.aexists()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_403_limit_exceeded_issues_one_http_request_without_retries(
        self,
        call_execution: CallExecution,
        temporal_test_server_options: dict[str, str],
    ) -> None:
        from temporalio.exceptions import ActivityError, ApplicationError

        from ee.voice.exceptions import VapiApiError
        from ee.voice.services.vapi_service import VapiService

        body = {"message": "Organization limit exceeded"}
        read_http = _VapiHttp(_vapi_response(403, body))
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(read_http),
            patch("ee.voice.services.voice_engine.time.sleep") as sleep,
        ):
            failure = await _run_result_read(
                temporal_test_server_options, _read_input(call_execution)
            )

        assert len(read_http.requests) == 1
        sleep.assert_not_called()
        assert isinstance(failure, ActivityError)
        assert isinstance(failure.cause, ApplicationError)
        assert failure.cause.type == "VapiCallDataFetchError"
        assert failure.cause.non_retryable is True

        direct_http = _VapiHttp(_vapi_response(403, body))
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(direct_http),
            patch("ee.voice.services.voice_engine.time.sleep") as direct_sleep,
        ):
            service = VapiService(api_key="test-key")
            with pytest.raises(VapiApiError) as raised:
                service.fetch_call("vapi-call")

        assert raised.value.status_code == 403
        assert len(direct_http.requests) == 1
        direct_sleep.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_empty_json_object_preserves_seeded_provider_id_and_duration(
        self,
        call_execution: CallExecution,
        temporal_test_server_options: dict[str, str],
    ) -> None:
        from temporalio.exceptions import ActivityError, ApplicationError

        call_execution.service_provider_call_id = "existing-vapi-id"
        call_execution.duration_seconds = 75
        await call_execution.asave(
            update_fields=["service_provider_call_id", "duration_seconds"]
        )

        http = _VapiHttp(_raw_response(200, b"{}"))
        with patch.dict(os.environ, VAPI_TEST_ENV), _serve_vapi(http):
            failure = await _run_result_read(
                temporal_test_server_options,
                _read_input(
                    call_execution,
                    provider_call_id="existing-vapi-id",
                    duration_seconds=120,
                ),
            )

        assert len(http.requests) == 1
        assert isinstance(failure, ActivityError)
        assert isinstance(failure.cause, ApplicationError)
        assert failure.cause.type == "VapiCallDataFetchError"
        assert failure.cause.non_retryable is True
        await call_execution.arefresh_from_db()
        assert call_execution.service_provider_call_id == "existing-vapi-id"
        assert call_execution.duration_seconds == 75
        assert call_execution.provider_call_data is None
        assert not await call_execution.transcripts.aexists()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("answer", "attempt", "seconds_in", "terminal_status"),
        [
            pytest.param(
                _vapi_response(403, {"message": "Organization limit exceeded"}),
                1,
                0,
                CallExecution.CallStatus.FAILED,
                id="permanent-403-failed",
            ),
            pytest.param(
                _vapi_response(404),
                1,
                0,
                CallExecution.CallStatus.CANCELLED,
                id="permanent-404-cancelled",
            ),
            pytest.param(
                _vapi_response(500),
                6,
                150,
                CallExecution.CallStatus.FAILED,
                id="transient-500-failed",
            ),
            pytest.param(
                ReadTimeout(),
                6,
                150,
                CallExecution.CallStatus.CANCELLED,
                id="transient-timeout-cancelled",
            ),
        ],
    )
    async def test_missing_data_cleanup_persists_status_for_both_error_classes(
        self,
        call_execution: CallExecution,
        answer: Response | Exception,
        attempt: int,
        seconds_in: float,
        terminal_status: str,
    ) -> None:
        activity = _ee_voice_large().fetch_and_persist_call_result
        env = _result_read_env(
            attempt=attempt,
            scheduled_ago=0,
            start_to_close=120,
            schedule_to_close=240,
        )
        frozen = env.info.scheduled_time + timedelta(seconds=seconds_in)
        http = _VapiHttp(answer)
        with (
            patch.dict(os.environ, VAPI_TEST_ENV),
            _serve_vapi(http),
            patch(
                "ee.voice.temporal.activities.voice_large._utc_now",
                return_value=frozen,
            ),
            _rehost_stub() as rehost,
            patch("ee.usage.services.emitter.emit") as emit,
        ):
            result = await env.run(
                activity,
                _read_input(
                    call_execution,
                    status=terminal_status,
                    allow_missing_provider_data=True,
                    duration_seconds=None,
                    end_reason="cleanup-terminal-status",
                ),
            )

        assert result.success, result.error
        assert result.message_count == 0
        assert result.verified_provider_call_id is None
        assert len(http.requests) == 1
        rehost.assert_not_awaited()
        emit.assert_not_called()
        await call_execution.arefresh_from_db()
        assert call_execution.status == terminal_status
        assert call_execution.ended_reason == "cleanup-terminal-status"
        assert not await call_execution.transcripts.aexists()


def _install_fake_tool_eval_modules(
    monkeypatch,
    *,
    judge_cls,
    adapter_cls,
    check_usage_fn,
    log_cost_fn,
):
    import sys
    import types

    def _ensure_pkg(name: str) -> None:
        if name not in sys.modules:
            pkg = types.ModuleType(name)
            pkg.__path__ = []
            monkeypatch.setitem(sys.modules, name, pkg)

    for pkg_name in (
        "ee",
        "ee.agenthub",
        "ee.agenthub.tool_eval_agent",
        "ee.usage",
        "ee.usage.services",
        "ee.usage.utils",
    ):
        _ensure_pkg(pkg_name)

    agent_mod = types.ModuleType("ee.agenthub.tool_eval_agent.tool_eval_agent")
    agent_mod.ToolEvalAgent = judge_cls
    monkeypatch.setitem(
        sys.modules, "ee.agenthub.tool_eval_agent.tool_eval_agent", agent_mod
    )

    adapters_mod = types.ModuleType("ee.agenthub.tool_eval_agent.adapters")
    adapters_mod.ChatToolCallAdapter = adapter_cls
    monkeypatch.setitem(
        sys.modules, "ee.agenthub.tool_eval_agent.adapters", adapters_mod
    )

    metering_mod = types.ModuleType("ee.usage.services.metering")
    metering_mod.check_usage = check_usage_fn
    monkeypatch.setitem(sys.modules, "ee.usage.services.metering", metering_mod)

    usage_entries_mod = types.ModuleType("ee.usage.utils.usage_entries")
    usage_entries_mod.log_and_deduct_cost_for_api_request = log_cost_fn
    monkeypatch.setitem(sys.modules, "ee.usage.utils.usage_entries", usage_entries_mod)


def _create_eval_setup(organization, run_test, call_execution, *, count: int = 2):
    from model_hub.models.evals_metric import EvalTemplate
    from simulate.models import SimulateEvalConfig
    from simulate.models.test_execution import CallTranscript

    template = EvalTemplate.objects.create(
        name=f"Template-{uuid.uuid4().hex[:6]}",
        config={"required_keys": ["conversation"]},
        organization=organization,
    )
    configs = [
        SimulateEvalConfig.objects.create(
            name=f"Eval {idx + 1}",
            eval_template=template,
            run_test=run_test,
            mapping={"conversation": "transcript"},
            config={},
        )
        for idx in range(count)
    ]
    CallTranscript.objects.create(
        call_execution=call_execution,
        speaker_role=CallTranscript.SpeakerRole.USER,
        content="Hello there",
        start_time_ms=0,
        end_time_ms=500,
    )
    CallTranscript.objects.create(
        call_execution=call_execution,
        speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
        content="How can I help?",
        start_time_ms=500,
        end_time_ms=1000,
    )
    return template, configs


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,workflow_id_kind,run_status,expected_status",
    [
        (
            "eval_only_cancelled",
            "eval_only",
            TestExecution.ExecutionStatus.CANCELLING,
            CallExecution.CallStatus.CANCELLED,
        ),
        (
            "eval_only_aborted",
            "eval_only",
            TestExecution.ExecutionStatus.EVALUATING,
            CallExecution.CallStatus.COMPLETED,
        ),
        (
            "fresh_non_cancelled",
            "fresh",
            TestExecution.ExecutionStatus.RUNNING,
            CallExecution.CallStatus.ANALYZING,
        ),
    ],
)
async def test_run_simulate_evaluations_mid_grading_cancel_real_thread_stop(
    case_name,
    workflow_id_kind,
    run_status,
    expected_status,
    organization,
    run_test,
    test_execution,
    call_execution,
):
    """Mid-grading cancel stops the sync thread before Eval 2, blocks Eval 1's
    late verdict under the row lock, and restores eval-only ANALYZING calls
    while leaving fresh non-cancelled runs untouched."""
    import threading
    from types import SimpleNamespace

    from simulate.temporal.activities import xl
    from simulate.temporal.types.activities import RunSimulateEvaluationsInput
    from tfc.temporal.common.heartbeat import Heartbeater

    rerun_id = "e1733000000000deadbeef"
    if workflow_id_kind == "eval_only":
        wf_id = f"call-exec-rerun-{call_execution.id}-{rerun_id}"
        coord_id = f"rerun-coord-eval-{test_execution.id}-{rerun_id}"
    else:
        wf_id = f"call-exec-{call_execution.id}"
        coord_id = None

    def _setup():
        _, configs = _create_eval_setup(organization, run_test, call_execution, count=2)
        # Enter ANALYZING with live ownership first; for user-cancelled case we
        # flip run status to CANCELLING once Eval 1 is already inside grading.
        initial_run_status = (
            TestExecution.ExecutionStatus.EVALUATING
            if case_name == "eval_only_cancelled"
            else run_status
        )
        exec_meta = {"active_rerun_workflow_id": coord_id} if coord_id else {}
        TestExecution.objects.filter(id=test_execution.id).update(
            status=initial_run_status,
            execution_metadata=exec_meta,
        )
        call_meta = (
            {
                "eval_only_rerun_id": rerun_id,
                "eval_only_prior_status": CallExecution.CallStatus.COMPLETED,
            }
            if workflow_id_kind == "eval_only"
            else {}
        )
        CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.COMPLETED,
            call_metadata=call_meta,
            eval_outputs={},
        )
        return configs

    await sync_to_async(_setup)()

    eval1_entered = threading.Event()
    release_eval1 = threading.Event()
    thread_done = threading.Event()
    eval_calls = []

    def blocking_eval_func(**kwargs):
        eval_calls.append(kwargs)
        if len(eval_calls) == 1:
            eval1_entered.set()
            release_eval1.wait(timeout=5)
        return {"output": "Pass", "reason": "late verdict", "output_type": "pass_fail"}

    real_standalone = xl._run_evaluations_standalone

    def tracked_standalone(*args, **kwargs):
        from django.db import close_old_connections

        try:
            return real_standalone(*args, **kwargs)
        finally:
            close_old_connections()
            thread_done.set()

    with (
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_id=wf_id, workflow_run_id="run-1"),
        ),
        patch("temporalio.activity.is_cancelled", return_value=False),
        patch.object(
            Heartbeater,
            "__aenter__",
            new=AsyncMock(return_value=MagicMock(details=None)),
        ),
        patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=blocking_eval_func,
        ),
        patch.object(xl, "_run_evaluations_standalone", side_effect=tracked_standalone),
    ):
        task = asyncio.create_task(
            xl.run_simulate_evaluations(
                RunSimulateEvaluationsInput(call_execution_id=str(call_execution.id))
            )
        )
        entered = await asyncio.to_thread(eval1_entered.wait, 5)
        assert entered, "Eval 1 never entered run_eval_func"

        if case_name == "eval_only_cancelled":
            await sync_to_async(
                lambda: TestExecution.objects.filter(id=test_execution.id).update(
                    status=TestExecution.ExecutionStatus.CANCELLING
                )
            )()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        release_eval1.set()
        assert await asyncio.to_thread(thread_done.wait, 5)

    await sync_to_async(call_execution.refresh_from_db)()
    assert call_execution.status == expected_status
    assert len(eval_calls) == 1
    assert call_execution.eval_outputs == {}


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_run_simulate_evaluations_pre_eval_cancel_preserves_restored_and_r2(
    test_execution,
    call_execution,
):
    """Pre-eval cancel restores owned eval-only calls once, leaves R2/restored
    calls untouched, and preserves CANCELLED for fresh runs."""
    from types import SimpleNamespace

    from simulate.temporal.activities import xl
    from simulate.temporal.types.activities import RunSimulateEvaluationsInput
    from tfc.temporal.common.heartbeat import Heartbeater

    rerun_1 = "e173300000000000000001"
    rerun_2 = "e173300000000000000002"
    wf_1 = f"call-exec-rerun-{call_execution.id}-{rerun_1}"
    coord_1 = f"rerun-coord-eval-{test_execution.id}-{rerun_1}"

    # (a) R2 re-stages the call before the second cancellation check fires.
    await sync_to_async(
        lambda: (
            TestExecution.objects.filter(id=test_execution.id).update(
                status=TestExecution.ExecutionStatus.EVALUATING,
                execution_metadata={"active_rerun_workflow_id": coord_1},
            ),
            CallExecution.objects.filter(id=call_execution.id).update(
                status=CallExecution.CallStatus.COMPLETED,
                call_metadata={
                    "eval_only_rerun_id": rerun_1,
                    "eval_only_prior_status": CallExecution.CallStatus.COMPLETED,
                },
            ),
        )
    )()

    checks = [False, True]

    def cancel_after_r2_restage():
        cancelled = checks.pop(0)
        if cancelled:
            import threading

            from django.db import connections

            err: list[BaseException] = []

            def _update_in_thread() -> None:
                try:
                    CallExecution.objects.filter(id=call_execution.id).update(
                        status=CallExecution.CallStatus.ANALYZING,
                        call_metadata={
                            "eval_only_rerun_id": rerun_2,
                            "eval_only_prior_status": (
                                CallExecution.CallStatus.COMPLETED
                            ),
                        },
                    )
                except BaseException as exc:  # pragma: no cover
                    err.append(exc)
                finally:
                    connections.close_all()

            t = threading.Thread(target=_update_in_thread)
            t.start()
            t.join()
            if err:
                raise err[0]
        return cancelled

    with (
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_id=wf_1, workflow_run_id="run-1"),
        ),
        patch("temporalio.activity.is_cancelled", side_effect=cancel_after_r2_restage),
        patch.object(
            Heartbeater,
            "__aenter__",
            new=AsyncMock(return_value=MagicMock(details=None)),
        ),
        patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        patch.object(
            xl,
            "_leave_analyzing_on_abort_locked",
            wraps=xl._leave_analyzing_on_abort_locked,
        ) as spy_leave,
    ):
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await xl.run_simulate_evaluations(
                RunSimulateEvaluationsInput(call_execution_id=str(call_execution.id))
            )
        assert "before evaluations" in str(exc_info.value)

    assert spy_leave.call_count == 1
    await sync_to_async(call_execution.refresh_from_db)()
    assert call_execution.status == CallExecution.CallStatus.ANALYZING
    assert call_execution.call_metadata["eval_only_rerun_id"] == rerun_2

    # (b) Owned eval-only call cancelled pre-eval restores prior_status once.
    await sync_to_async(
        lambda: CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.FAILED,
            call_metadata={
                "eval_only_rerun_id": rerun_1,
                "eval_only_prior_status": CallExecution.CallStatus.FAILED,
            },
        )
    )()
    checks_b = [False, True]
    with (
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_id=wf_1, workflow_run_id="run-1"),
        ),
        patch("temporalio.activity.is_cancelled", side_effect=lambda: checks_b.pop(0)),
        patch.object(
            Heartbeater,
            "__aenter__",
            new=AsyncMock(return_value=MagicMock(details=None)),
        ),
        patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        patch.object(
            xl,
            "_leave_analyzing_on_abort_locked",
            wraps=xl._leave_analyzing_on_abort_locked,
        ) as spy_leave_b,
    ):
        with pytest.raises(asyncio.CancelledError):
            await xl.run_simulate_evaluations(
                RunSimulateEvaluationsInput(call_execution_id=str(call_execution.id))
            )

    assert spy_leave_b.call_count == 1
    await sync_to_async(call_execution.refresh_from_db)()
    assert call_execution.status == CallExecution.CallStatus.FAILED

    # (c) Fresh run cancelled pre-eval still writes CANCELLED.
    await sync_to_async(
        lambda: (
            TestExecution.objects.filter(id=test_execution.id).update(
                status=TestExecution.ExecutionStatus.RUNNING,
                execution_metadata={},
            ),
            CallExecution.objects.filter(id=call_execution.id).update(
                status=CallExecution.CallStatus.COMPLETED,
                call_metadata={},
            ),
        )
    )()
    checks_c = [False, True]
    with (
        patch("temporalio.activity.info"),
        patch("temporalio.activity.is_cancelled", side_effect=lambda: checks_c.pop(0)),
        patch.object(
            Heartbeater,
            "__aenter__",
            new=AsyncMock(return_value=MagicMock(details=None)),
        ),
        patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
    ):
        with pytest.raises(asyncio.CancelledError):
            await xl.run_simulate_evaluations(
                RunSimulateEvaluationsInput(call_execution_id=str(call_execution.id))
            )

    await sync_to_async(call_execution.refresh_from_db)()
    assert call_execution.status == CallExecution.CallStatus.CANCELLED


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_run_simulate_evaluations_escaping_exception_restores_eval_only_analyzing(
    test_execution,
    call_execution,
):
    """An exception escaping run_evaluations_sync restores eval-only calls from
    ANALYZING to prior_status while leaving fresh non-cancelled runs in ANALYZING."""
    from types import SimpleNamespace

    from simulate.temporal.activities import xl
    from simulate.temporal.types.activities import RunSimulateEvaluationsInput
    from tfc.temporal.common.heartbeat import Heartbeater

    rerun_id = "e1733000000000deadbeef"
    wf_id = f"call-exec-rerun-{call_execution.id}-{rerun_id}"
    coord_id = f"rerun-coord-eval-{test_execution.id}-{rerun_id}"

    await sync_to_async(
        lambda: (
            TestExecution.objects.filter(id=test_execution.id).update(
                status=TestExecution.ExecutionStatus.EVALUATING,
                execution_metadata={"active_rerun_workflow_id": coord_id},
            ),
            CallExecution.objects.filter(id=call_execution.id).update(
                status=CallExecution.CallStatus.FAILED,
                call_metadata={
                    "eval_only_rerun_id": rerun_id,
                    "eval_only_prior_status": CallExecution.CallStatus.FAILED,
                },
            ),
        )
    )()

    with (
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_id=wf_id, workflow_run_id="run-1"),
        ),
        patch("temporalio.activity.is_cancelled", return_value=False),
        patch.object(
            Heartbeater,
            "__aenter__",
            new=AsyncMock(return_value=MagicMock(details=None)),
        ),
        patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        patch.object(
            xl,
            "_run_evaluations_standalone",
            side_effect=RuntimeError("unexpected boom"),
        ),
    ):
        result = await xl.run_simulate_evaluations(
            RunSimulateEvaluationsInput(call_execution_id=str(call_execution.id))
        )

    assert result.success is False
    await sync_to_async(call_execution.refresh_from_db)()
    assert call_execution.status == CallExecution.CallStatus.FAILED

    # Fresh non-cancelled run keeps ANALYZING unchanged on escaping exception.
    await sync_to_async(
        lambda: (
            TestExecution.objects.filter(id=test_execution.id).update(
                status=TestExecution.ExecutionStatus.RUNNING,
                execution_metadata={},
            ),
            CallExecution.objects.filter(id=call_execution.id).update(
                status=CallExecution.CallStatus.COMPLETED,
                call_metadata={},
            ),
        )
    )()

    with (
        patch("temporalio.activity.info"),
        patch("temporalio.activity.is_cancelled", return_value=False),
        patch.object(
            Heartbeater,
            "__aenter__",
            new=AsyncMock(return_value=MagicMock(details=None)),
        ),
        patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        patch.object(
            xl,
            "_run_evaluations_standalone",
            side_effect=RuntimeError("unexpected boom"),
        ),
    ):
        fresh_result = await xl.run_simulate_evaluations(
            RunSimulateEvaluationsInput(call_execution_id=str(call_execution.id))
        )

    assert fresh_result.success is False
    await sync_to_async(call_execution.refresh_from_db)()
    assert call_execution.status == CallExecution.CallStatus.ANALYZING


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_stale_eval_only_activities_noop_after_restore_cancel_or_r2(
    monkeypatch,
    organization,
    run_test,
    agent_definition,
    test_execution,
    call_execution,
):
    """A stale eval-only child (including a relaunched -r2 attempt) makes zero DB
    writes across all public grading/status/denial/missing-input/tool paths, while
    an owning child during the claim window succeeds and protected harness rows
    still mark eval_config FAILED on denial."""
    import threading
    from types import SimpleNamespace

    from model_hub.utils.eval_input_validation import MissingEvalInputError
    from simulate.services.call_rerun import EVAL_ONLY_CLAIM_KEY
    from simulate.services.evaluation_denials import record_evaluation_denial
    from simulate.temporal.activities import small, xl
    from simulate.temporal.types.activities import (
        RunSimulateEvaluationsInput,
        RunToolCallEvaluationInput,
        UpdateCallStatusInput,
    )
    from simulate.utils.processing_outcomes import record_missing_eval_input
    from tfc.constants.api_calls import APICallStatusChoices
    from tfc.temporal.common.heartbeat import Heartbeater
    from tfc.utils.evaluation_denials import EvaluationDenied

    rerun_1 = "e173300000000000000001"
    rerun_2 = "e173300000000000000002"
    wf_1_r2 = f"call-exec-rerun-{call_execution.id}-{rerun_1}-r2"
    restored_outputs = {"kept": {"output": "Pass", "reason": "restored"}}

    def _setup():
        _, configs = _create_eval_setup(organization, run_test, call_execution, count=2)
        run_test.enable_tool_evaluation = True
        run_test.save(update_fields=["enable_tool_evaluation"])
        agent_definition.agent_type = AgentDefinition.AgentTypeChoices.TEXT
        agent_definition.save(update_fields=["agent_type"])
        CallExecution.objects.filter(id=call_execution.id).update(
            simulation_call_type=CallExecution.SimulationCallType.TEXT
        )
        return configs

    configs = await sync_to_async(_setup)()
    eval_cfg_1 = configs[0]

    tool_calls_payload = {"tool_calls_data": [], "conversation_context": []}

    class _FakeJudge:
        llm = SimpleNamespace(model_name="fake-llm", cost={})

        def evaluate_tool_calls(self, _messages):
            return dict(tool_calls_payload)

        def _evaluate_single_tool_call(self, **_kwargs):
            return {"result": True, "summary": "ok"}

    class _FakeAdapter:
        def get_tool_call_transcript(self, _call):
            return []

    _install_fake_tool_eval_modules(
        monkeypatch,
        judge_cls=_FakeJudge,
        adapter_cls=_FakeAdapter,
        check_usage_fn=lambda *_a, **_k: SimpleNamespace(allowed=True),
        log_cost_fn=lambda **_k: SimpleNamespace(
            status=APICallStatusChoices.PROCESSING.value
        ),
    )

    coord_1 = f"rerun-coord-eval-{test_execution.id}-{rerun_1}"
    coord_2 = f"rerun-coord-eval-{test_execution.id}-{rerun_2}"
    stale_states = [
        (
            "restored",
            TestExecution.ExecutionStatus.COMPLETED,
            {},
            CallExecution.CallStatus.COMPLETED,
            {"eval_completed": True},
        ),
        (
            "cancelling",
            TestExecution.ExecutionStatus.CANCELLING,
            {"active_rerun_workflow_id": coord_1},
            CallExecution.CallStatus.COMPLETED,
            {"eval_only_rerun_id": rerun_1},
        ),
        (
            "restaged_r2",
            TestExecution.ExecutionStatus.EVALUATING,
            {"active_rerun_workflow_id": coord_2},
            CallExecution.CallStatus.COMPLETED,
            {"eval_only_rerun_id": rerun_2},
        ),
        (
            "finalized",
            TestExecution.ExecutionStatus.COMPLETED,
            {},
            CallExecution.CallStatus.COMPLETED,
            {"eval_only_rerun_id": rerun_1},
        ),
    ]

    for _label, te_status, te_meta, call_status, call_meta in stale_states:
        await sync_to_async(
            lambda ts=te_status, tm=te_meta, cs=call_status, cm=call_meta: (
                TestExecution.objects.filter(id=test_execution.id).update(
                    status=ts, execution_metadata=dict(tm)
                ),
                CallExecution.objects.filter(id=call_execution.id).update(
                    status=cs,
                    call_metadata=dict(cm),
                    eval_outputs=dict(restored_outputs),
                    tool_outputs={},
                    evaluation_data={},
                ),
                type(eval_cfg_1)
                .objects.filter(id=eval_cfg_1.id)
                .update(status=StatusType.COMPLETED.value),
            )
        )()

        with (
            patch(
                "temporalio.activity.info",
                return_value=SimpleNamespace(
                    workflow_id=wf_1_r2, workflow_run_id="run-stale"
                ),
            ),
            patch("temporalio.activity.is_cancelled", return_value=False),
            patch.object(
                Heartbeater,
                "__aenter__",
                new=AsyncMock(return_value=MagicMock(details=None)),
            ),
            patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        ):
            res = await xl.run_simulate_evaluations(
                RunSimulateEvaluationsInput(call_execution_id=str(call_execution.id))
            )
            assert res.success is True
            await small.update_call_status(
                UpdateCallStatusInput(
                    call_id=str(call_execution.id),
                    status=CallExecution.CallStatus.FAILED,
                    test_execution_id=str(test_execution.id),
                )
            )
            # Tool eval with empty tool calls AND non-empty tool calls both no-op.
            tool_calls_payload["tool_calls_data"] = []
            await xl.run_tool_call_evaluation(
                RunToolCallEvaluationInput(call_execution_id=str(call_execution.id))
            )
            tool_calls_payload["tool_calls_data"] = [
                {"tool_name": "lookup_order", "tool_call_id": "tc-1"}
            ]
            await xl.run_tool_call_evaluation(
                RunToolCallEvaluationInput(call_execution_id=str(call_execution.id))
            )

        def _direct_stale_writers():
            fresh = CallExecution.objects.get(id=call_execution.id)
            fresh_cfg = type(eval_cfg_1).objects.get(id=eval_cfg_1.id)
            eval_calls = []
            with patch(
                "model_hub.views.utils.evals.run_eval_func",
                side_effect=lambda **k: eval_calls.append(k) or {"output": "Bad"},
            ):
                owner_lost = threading.Event()
                xl._run_evaluations_standalone(
                    fresh,
                    child_rerun_id=rerun_1,
                    owner_lost=owner_lost,
                )
                assert owner_lost.is_set()
                assert eval_calls == []

            denial = EvaluationDenied("limit reached", code="RATE_LIMITED")
            record_evaluation_denial(fresh, fresh_cfg, denial, child_rerun_id=rerun_1)
            missing_err = MissingEvalInputError("empty input", fields=["context"])
            assert (
                record_missing_eval_input(
                    fresh, fresh_cfg, missing_err, child_rerun_id=rerun_1
                )
                is None
            )

        await sync_to_async(_direct_stale_writers)()

        await sync_to_async(call_execution.refresh_from_db)()
        await sync_to_async(eval_cfg_1.refresh_from_db)()
        assert call_execution.status == call_status
        assert call_execution.call_metadata == call_meta
        assert call_execution.eval_outputs == restored_outputs
        assert call_execution.tool_outputs == {}
        assert call_execution.evaluation_data == {}
        assert eval_cfg_1.status == StatusType.COMPLETED.value

    # Owning child during Tx1->Tx2 claim window succeeds (including -r2 suffix),
    # and owning denial on a protected harness row still marks eval_config FAILED.
    harness_row = {
        "name": eval_cfg_1.name,
        "output": "Passed",
        "status": "completed",
        "source": "harness",
    }
    await sync_to_async(
        lambda: (
            TestExecution.objects.filter(id=test_execution.id).update(
                status=TestExecution.ExecutionStatus.EVALUATING,
                execution_metadata={
                    EVAL_ONLY_CLAIM_KEY: {
                        "token": "tok-1",
                        "claimed_at": timezone.now().isoformat(),
                        "rerun_id": rerun_1,
                    }
                },
            ),
            CallExecution.objects.filter(id=call_execution.id).update(
                status=CallExecution.CallStatus.COMPLETED,
                call_metadata={
                    "eval_only_rerun_id": rerun_1,
                    "eval_only_prior_status": CallExecution.CallStatus.COMPLETED,
                },
                eval_outputs={str(eval_cfg_1.id): harness_row},
            ),
            type(eval_cfg_1)
            .objects.filter(id=eval_cfg_1.id)
            .update(status=StatusType.COMPLETED.value),
        )
    )()

    with patch(
        "temporalio.activity.info",
        return_value=SimpleNamespace(workflow_id=wf_1_r2, workflow_run_id="run-own"),
    ):
        await small.update_call_status(
            UpdateCallStatusInput(
                call_id=str(call_execution.id),
                status=CallExecution.CallStatus.ANALYZING,
                test_execution_id=str(test_execution.id),
            )
        )

    await sync_to_async(call_execution.refresh_from_db)()
    assert call_execution.status == CallExecution.CallStatus.ANALYZING

    def _owning_denial_keeps_harness_and_marks_config_failed():
        fresh = CallExecution.objects.get(id=call_execution.id)
        fresh_cfg = type(eval_cfg_1).objects.get(id=eval_cfg_1.id)
        owner_lost = threading.Event()
        record_evaluation_denial(
            fresh,
            fresh_cfg,
            EvaluationDenied("denied", code="RATE_LIMITED"),
            child_rerun_id=rerun_1,
            owner_lost=owner_lost,
        )
        assert not owner_lost.is_set()

    await sync_to_async(_owning_denial_keeps_harness_and_marks_config_failed)()
    await sync_to_async(call_execution.refresh_from_db)()
    await sync_to_async(eval_cfg_1.refresh_from_db)()
    assert call_execution.eval_outputs[str(eval_cfg_1.id)] == harness_row
    assert eval_cfg_1.status == StatusType.FAILED.value


@pytest.mark.django_db
def test_persist_processing_skip_state_stale_eval_only_child_noops(
    organization,
    run_test,
    test_execution,
    call_execution,
):
    """Non-transactional django_db test proving stale eval-only child no-ops
    under thread_sensitive=True without overwriting verdicts or metadata."""
    from types import SimpleNamespace

    from simulate.temporal.activities.small import persist_processing_skip_state
    from simulate.temporal.types.activities import PersistProcessingSkipStateInput

    _, configs = _create_eval_setup(organization, run_test, call_execution, count=1)
    cfg = configs[0]
    rerun_1 = "e173300000000000000001"
    rerun_2 = "e173300000000000000002"
    wf_1 = f"call-exec-rerun-{call_execution.id}-{rerun_1}"
    verdict = {"output": "Pass", "reason": "restored verdict"}

    coord_1 = f"rerun-coord-eval-{test_execution.id}-{rerun_1}"
    coord_2 = f"rerun-coord-eval-{test_execution.id}-{rerun_2}"
    for te_status, te_meta, call_meta in (
        (
            TestExecution.ExecutionStatus.COMPLETED,
            {},
            {"eval_completed": True},
        ),
        (
            TestExecution.ExecutionStatus.CANCELLING,
            {"active_rerun_workflow_id": coord_1},
            {"eval_only_rerun_id": rerun_1},
        ),
        (
            TestExecution.ExecutionStatus.EVALUATING,
            {"active_rerun_workflow_id": coord_2},
            {"eval_only_rerun_id": rerun_2},
        ),
    ):
        test_execution.status = te_status
        test_execution.execution_metadata = dict(te_meta)
        test_execution.save(update_fields=["status", "execution_metadata"])
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.eval_outputs = {str(cfg.id): dict(verdict)}
        call_execution.call_metadata = dict(call_meta)
        call_execution.save(update_fields=["status", "eval_outputs", "call_metadata"])

        with (
            patch("simulate.temporal.activities.small.close_old_connections"),
            patch(
                "temporalio.activity.info",
                return_value=SimpleNamespace(workflow_id=wf_1),
            ),
        ):
            async_to_sync(persist_processing_skip_state)(
                PersistProcessingSkipStateInput(
                    call_id=str(call_execution.id),
                    processing_skipped=True,
                    processing_skip_reason="Cancelled stale attempt",
                    mark_eval_outputs_skipped=True,
                )
            )

        call_execution.refresh_from_db()
        assert call_execution.eval_outputs == {str(cfg.id): verdict}
        assert call_execution.call_metadata == call_meta
        assert "processing_skipped" not in call_execution.call_metadata


@pytest.mark.django_db
def test_persist_processing_skip_state_preserves_sealed_platform_verdicts(
    organization,
    run_test,
    test_execution,
    call_execution,
):
    """Layer 2 keeps sealed platform and harness verdicts, restores held harness
    verdicts from pending placeholders, and marks only unsealed slots skipped."""
    from simulate.temporal.activities.small import persist_processing_skip_state
    from simulate.temporal.types.activities import PersistProcessingSkipStateInput
    from simulate.utils.verdicts import pending_placeholder

    _, configs = _create_eval_setup(organization, run_test, call_execution, count=4)
    cfg_sealed, cfg_harness, cfg_held, cfg_failed = configs

    sealed_platform = {"output": "Pass", "reason": "already graded"}
    harness_verdict = {
        "name": cfg_harness.name,
        "output": "Passed",
        "status": "completed",
        "source": "harness",
    }
    held_harness = {
        "name": cfg_held.name,
        "output": "Passed",
        "status": "completed",
        "source": "harness",
    }
    failed_slot = {"status": "Failed", "error": "error", "reason": "timeout"}

    call_execution.eval_outputs = {
        str(cfg_sealed.id): dict(sealed_platform),
        str(cfg_harness.id): dict(harness_verdict),
        str(cfg_held.id): pending_placeholder(held_harness),
        str(cfg_failed.id): dict(failed_slot),
    }
    call_execution.save(update_fields=["eval_outputs"])

    with patch("simulate.temporal.activities.small.close_old_connections"):
        async_to_sync(persist_processing_skip_state)(
            PersistProcessingSkipStateInput(
                call_id=str(call_execution.id),
                processing_skipped=True,
                processing_skip_reason="Attempt failed late",
                mark_eval_outputs_skipped=True,
            )
        )

    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(cfg_sealed.id)] == sealed_platform
    assert call_execution.eval_outputs[str(cfg_harness.id)] == harness_verdict
    assert call_execution.eval_outputs[str(cfg_held.id)] == held_harness
    assert call_execution.eval_outputs[str(cfg_failed.id)]["status"] == "skipped"
    assert call_execution.eval_outputs[str(cfg_failed.id)]["skipped"] is True


@pytest.mark.django_db(transaction=True)
def test_tool_evaluation_column_order_merge_preserves_claim_and_reconciles_uuids(
    monkeypatch,
    agent_definition,
    run_test,
    test_execution,
    call_execution,
):
    """Tool eval merges column_order without dropping a concurrent eval-only
    claim and reconciles local UUIDs to canonical column IDs committed by
    another worker."""
    from types import SimpleNamespace

    from simulate.services.call_rerun import EVAL_ONLY_CLAIM_KEY
    from simulate.temporal.activities import xl
    from tfc.constants.api_calls import APICallStatusChoices

    agent_definition.agent_type = AgentDefinition.AgentTypeChoices.TEXT
    agent_definition.save(update_fields=["agent_type"])
    run_test.enable_tool_evaluation = True
    run_test.save(update_fields=["enable_tool_evaluation"])
    call_execution.simulation_call_type = CallExecution.SimulationCallType.TEXT
    call_execution.tool_outputs = {}
    call_execution.evaluation_data = {}
    call_execution.save(
        update_fields=["simulation_call_type", "tool_outputs", "evaluation_data"]
    )
    test_execution.execution_metadata = {"column_order": []}
    test_execution.save(update_fields=["execution_metadata"])

    # Load stale in-memory TestExecution before concurrent claim + canonical column.
    stale_execution = TestExecution.objects.select_related(
        "agent_definition",
        "agent_version",
        "run_test",
        "run_test__organization",
        "run_test__workspace",
        "run_test__agent_definition",
    ).get(id=test_execution.id)

    canonical_id = str(uuid.uuid4())
    claim_payload = {
        "token": "concurrent-claim",
        "claimed_at": timezone.now().isoformat(),
        "rerun_id": "e1733000000000deadbeef",
    }
    canonical_col = {
        "column_name": "lookup_order #1",
        "id": canonical_id,
        "type": "tool_evaluation",
        "visible": True,
    }
    TestExecution.objects.filter(id=test_execution.id).update(
        execution_metadata={
            EVAL_ONLY_CLAIM_KEY: claim_payload,
            "column_order": [canonical_col],
        }
    )

    class _FakeJudge:
        llm = SimpleNamespace(model_name="fake-llm", cost={})

        def evaluate_tool_calls(self, _messages):
            return {
                "tool_calls_data": [
                    {"tool_name": "lookup_order", "tool_call_id": "tc-1"}
                ],
                "conversation_context": [],
            }

        def _evaluate_single_tool_call(self, **_kwargs):
            return {"result": True, "summary": "verified"}

    class _FakeAdapter:
        def get_tool_call_transcript(self, _call):
            return []

    _install_fake_tool_eval_modules(
        monkeypatch,
        judge_cls=_FakeJudge,
        adapter_cls=_FakeAdapter,
        check_usage_fn=lambda *_a, **_k: SimpleNamespace(allowed=True),
        log_cost_fn=lambda **_k: SimpleNamespace(
            status=APICallStatusChoices.PROCESSING.value
        ),
    )

    xl._run_tool_evaluation_standalone(call_execution, stale_execution)

    test_execution.refresh_from_db()
    call_execution.refresh_from_db()
    assert test_execution.execution_metadata[EVAL_ONLY_CLAIM_KEY] == claim_payload
    lookup_cols = [
        col
        for col in test_execution.execution_metadata["column_order"]
        if isinstance(col, dict) and col.get("column_name") == "lookup_order #1"
    ]
    assert len(lookup_cols) == 1
    assert lookup_cols[0]["id"] == canonical_id
    assert list(call_execution.tool_outputs.keys()) == [canonical_id]
    assert call_execution.tool_outputs[canonical_id]["status"] == "completed"
    assert [
        col["id"] for col in call_execution.evaluation_data["tool_column_order"]
    ] == [canonical_id]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_rerun_call_executions_mode_guard_and_numeric_child_unchanged(
    test_execution,
    call_execution,
):
    """Cross-mode merge is refused, combining rerun_id with active_workflow_id
    raises ValueError, and numeric call_and_eval children run unchanged."""
    from types import SimpleNamespace

    from simulate.temporal.activities import small, xl
    from simulate.temporal.client import _rerun_call_executions_async
    from simulate.temporal.types.activities import (
        RunSimulateEvaluationsInput,
        UpdateCallStatusInput,
    )
    from tfc.temporal.common.heartbeat import Heartbeater

    handle = MagicMock()
    handle.query = AsyncMock(return_value=MagicMock(status="RUNNING"))
    handle.signal = AsyncMock()
    client = MagicMock()
    client.get_workflow_handle = MagicMock(return_value=handle)
    client.start_workflow = AsyncMock()

    eval_only_wf = f"rerun-coord-eval-{test_execution.id}-e1733000000000deadbeef"
    same_mode_wf = f"rerun-coord-{test_execution.id}-1733000000000"

    with patch(
        "tfc.temporal.common.client.get_client",
        new=AsyncMock(return_value=client),
    ):
        cross_mode = await _rerun_call_executions_async(
            test_execution_id=str(test_execution.id),
            call_execution_ids=[str(call_execution.id)],
            org_id="org-1",
            workspace_id="ws-1",
            eval_only=False,
            active_workflow_id=eval_only_wf,
        )
        assert cross_mode["merged"] is False
        assert cross_mode["workflow_id"].startswith(f"rerun-coord-{test_execution.id}-")
        assert not cross_mode["workflow_id"].startswith("rerun-coord-eval-")

        same_mode = await _rerun_call_executions_async(
            test_execution_id=str(test_execution.id),
            call_execution_ids=[str(call_execution.id)],
            org_id="org-1",
            workspace_id="ws-1",
            eval_only=False,
            active_workflow_id=same_mode_wf,
        )
        assert same_mode["merged"] is True
        assert same_mode["workflow_id"] == same_mode_wf

        with pytest.raises(ValueError, match="cannot be combined"):
            await _rerun_call_executions_async(
                test_execution_id=str(test_execution.id),
                call_execution_ids=[str(call_execution.id)],
                org_id="org-1",
                workspace_id="ws-1",
                eval_only=True,
                active_workflow_id=eval_only_wf,
                rerun_id="e1733000000000deadbeef",
            )

        with pytest.raises(ValueError):
            await _rerun_call_executions_async(
                test_execution_id=str(test_execution.id),
                call_execution_ids=[str(call_execution.id)],
                org_id="org-1",
                workspace_id="ws-1",
                eval_only=True,
                rerun_id="e1733-bad",
            )

    # Numeric call_and_eval child executes update_call_status and
    # run_simulate_evaluations normally with no eval-only stamp or claim.
    numeric_child_wf = f"call-exec-rerun-{call_execution.id}-1733000000000"
    await sync_to_async(
        lambda: (
            TestExecution.objects.filter(id=test_execution.id).update(
                status=TestExecution.ExecutionStatus.RUNNING,
                execution_metadata={},
            ),
            CallExecution.objects.filter(id=call_execution.id).update(
                status=CallExecution.CallStatus.PENDING,
                call_metadata={},
            ),
        )
    )()

    with (
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(
                workflow_id=numeric_child_wf, workflow_run_id="run-num"
            ),
        ),
        patch("temporalio.activity.is_cancelled", return_value=False),
        patch.object(
            Heartbeater,
            "__aenter__",
            new=AsyncMock(return_value=MagicMock(details=None)),
        ),
        patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        patch.object(xl, "_run_evaluations_standalone") as mock_standalone,
    ):
        await small.update_call_status(
            UpdateCallStatusInput(
                call_id=str(call_execution.id),
                status=CallExecution.CallStatus.ONGOING,
                test_execution_id=str(test_execution.id),
            )
        )
        await sync_to_async(call_execution.refresh_from_db)()
        assert call_execution.status == CallExecution.CallStatus.ONGOING

        res = await xl.run_simulate_evaluations(
            RunSimulateEvaluationsInput(call_execution_id=str(call_execution.id))
        )
        assert res.success is True
        mock_standalone.assert_called_once()

    await sync_to_async(call_execution.refresh_from_db)()
    assert call_execution.status == CallExecution.CallStatus.ANALYZING


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "loss_mode,expected_status",
    [
        ("cancelling", CallExecution.CallStatus.CANCELLED),
        ("expired_claim", CallExecution.CallStatus.COMPLETED),
    ],
)
async def test_eval_only_child_lost_ownership_mid_grading_leaves_analyzing(
    loss_mode,
    expected_status,
    organization,
    run_test,
    test_execution,
    call_execution,
):
    """When an eval-only child loses ownership mid-grading and returns normally,
    run_simulate_evaluations exits ANALYZING via abort cleanup."""
    from types import SimpleNamespace

    from simulate.services.call_rerun import EVAL_ONLY_CLAIM_KEY
    from simulate.temporal.activities import xl
    from simulate.temporal.types.activities import RunSimulateEvaluationsInput
    from tfc.temporal.common.heartbeat import Heartbeater

    rerun_id = "e1733000000000deadbeef"
    wf_id = f"call-exec-rerun-{call_execution.id}-{rerun_id}"

    def _setup():
        _create_eval_setup(organization, run_test, call_execution, count=1)
        TestExecution.objects.filter(id=test_execution.id).update(
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={
                EVAL_ONLY_CLAIM_KEY: {
                    "token": "tok-1",
                    "claimed_at": timezone.now().isoformat(),
                    "rerun_id": rerun_id,
                }
            },
        )
        CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.COMPLETED,
            call_metadata={
                "eval_only_rerun_id": rerun_id,
                "eval_only_prior_status": CallExecution.CallStatus.COMPLETED,
            },
            eval_outputs={},
        )

    await sync_to_async(_setup)()

    def lose_ownership_during_eval(**_kwargs):
        if loss_mode == "cancelling":
            TestExecution.objects.filter(id=test_execution.id).update(
                status=TestExecution.ExecutionStatus.CANCELLING
            )
        else:
            expired = (timezone.now() - timedelta(minutes=10)).isoformat()
            TestExecution.objects.filter(id=test_execution.id).update(
                execution_metadata={
                    EVAL_ONLY_CLAIM_KEY: {
                        "token": "tok-1",
                        "claimed_at": expired,
                        "rerun_id": rerun_id,
                    }
                }
            )
        return {"output": "Pass", "reason": "late", "output_type": "pass_fail"}

    with (
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_id=wf_id, workflow_run_id="run-1"),
        ),
        patch("temporalio.activity.is_cancelled", return_value=False),
        patch.object(
            Heartbeater,
            "__aenter__",
            new=AsyncMock(return_value=MagicMock(details=None)),
        ),
        patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=lose_ownership_during_eval,
        ),
    ):
        result = await xl.run_simulate_evaluations(
            RunSimulateEvaluationsInput(call_execution_id=str(call_execution.id))
        )

    assert result.success is True
    await sync_to_async(call_execution.refresh_from_db)()
    assert call_execution.status == expected_status
    assert call_execution.eval_outputs == {}


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_run_simulate_evaluations_cancel_during_enter_analyzing_cleans_up(
    test_execution,
    call_execution,
):
    """Cancellation striking right after _enter_analyzing_locked commits still
    cleans up ANALYZING, while a stale child cancelled during enter never touches
    an unstamped ANALYZING call."""
    from types import SimpleNamespace

    from simulate.temporal.activities import xl
    from simulate.temporal.types.activities import RunSimulateEvaluationsInput
    from tfc.temporal.common.heartbeat import Heartbeater

    rerun_id = "e1733000000000deadbeef"
    wf_id = f"call-exec-rerun-{call_execution.id}-{rerun_id}"
    coord_id = f"rerun-coord-eval-{test_execution.id}-{rerun_id}"

    await sync_to_async(
        lambda: (
            TestExecution.objects.filter(id=test_execution.id).update(
                status=TestExecution.ExecutionStatus.EVALUATING,
                execution_metadata={"active_rerun_workflow_id": coord_id},
            ),
            CallExecution.objects.filter(id=call_execution.id).update(
                status=CallExecution.CallStatus.FAILED,
                call_metadata={
                    "eval_only_rerun_id": rerun_id,
                    "eval_only_prior_status": CallExecution.CallStatus.FAILED,
                },
            ),
        )
    )()

    real_enter = xl._enter_analyzing_locked

    def enter_then_cancel(call_id, child_rid):
        real_enter(call_id, child_rid)
        raise asyncio.CancelledError("cancelled during enter")

    with (
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_id=wf_id, workflow_run_id="run-1"),
        ),
        patch("temporalio.activity.is_cancelled", return_value=False),
        patch.object(
            Heartbeater,
            "__aenter__",
            new=AsyncMock(return_value=MagicMock(details=None)),
        ),
        patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        patch.object(xl, "_enter_analyzing_locked", side_effect=enter_then_cancel),
    ):
        with pytest.raises(asyncio.CancelledError):
            await xl.run_simulate_evaluations(
                RunSimulateEvaluationsInput(call_execution_id=str(call_execution.id))
            )

    await sync_to_async(call_execution.refresh_from_db)()
    assert call_execution.status == CallExecution.CallStatus.FAILED

    # Stale child cancelled during enter must not disturb an unstamped ANALYZING call.
    await sync_to_async(
        lambda: CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.ANALYZING,
            call_metadata={},
        )
    )()

    def cancel_before_enter_returns(_call_id, _child_rid):
        raise asyncio.CancelledError("cancelled while unstamped analyzing")

    with (
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_id=wf_id, workflow_run_id="run-1"),
        ),
        patch("temporalio.activity.is_cancelled", return_value=False),
        patch.object(
            Heartbeater,
            "__aenter__",
            new=AsyncMock(return_value=MagicMock(details=None)),
        ),
        patch.object(Heartbeater, "__aexit__", new=AsyncMock(return_value=None)),
        patch.object(
            xl, "_enter_analyzing_locked", side_effect=cancel_before_enter_returns
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            await xl.run_simulate_evaluations(
                RunSimulateEvaluationsInput(call_execution_id=str(call_execution.id))
            )

    await sync_to_async(call_execution.refresh_from_db)()
    assert call_execution.status == CallExecution.CallStatus.ANALYZING


@pytest.mark.requires_ee
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_fetch_and_persist_call_result_noops_for_eval_only_child(
    call_execution,
):
    """A cancelled eval-only child calling fetch_and_persist_call_result must
    return immediately with zero LiveKit/provider calls and zero DB writes."""
    from types import SimpleNamespace

    voice_large = _ee_voice_large()
    ended_at = timezone.now()
    await sync_to_async(
        lambda: CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.COMPLETED,
            ended_reason="customer-ended-call",
            ended_at=ended_at,
        )
    )()
    create_call = await sync_to_async(CreateCallExecution.objects.create)(
        phone_number_id=VAPI_PHONE_NUMBER_ID,
        to_number="+1234567890",
        system_prompt="Test prompt",
        metadata={},
        voice_settings={},
        call_execution=call_execution,
        status=CreateCallExecution.CallStatus.ONGOING,
    )

    eval_only_wf = f"call-exec-rerun-{call_execution.id}-e1733000000000deadbeef"
    with (
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_id=eval_only_wf),
        ),
        patch("ee.voice.services.voice_service_manager.VoiceServiceManager") as vsm,
    ):
        result = await voice_large.fetch_and_persist_call_result(
            FetchAndPersistCallResultInput(
                call_id=str(call_execution.id),
                provider_call_id="livekit-room-live",
                status=CallExecution.CallStatus.CANCELLED,
                provider="livekit",
                call_type=CallType.INBOUND,
                allow_missing_provider_data=True,
                end_reason="cancelled",
            )
        )

    assert result.success is True
    assert result.result_id_checked is True
    vsm.assert_not_called()

    await sync_to_async(call_execution.refresh_from_db)()
    await sync_to_async(create_call.refresh_from_db)()
    assert call_execution.status == CallExecution.CallStatus.COMPLETED
    assert call_execution.ended_reason == "customer-ended-call"
    assert call_execution.ended_at == ended_at
    assert create_call.status == CreateCallExecution.CallStatus.ONGOING


@pytest.mark.django_db(transaction=True)
def test_tool_evaluation_eval_only_checks_ownership_per_call_and_skips_running_rows(
    monkeypatch,
    agent_definition,
    run_test,
    test_execution,
    call_execution,
):
    """Eval-only tool evaluation does not persist Phase 1 'running' placeholders
    in tool_outputs and re-checks ownership before billing each Phase 2 tool
    call so mid-loop cancellation stops billing and leaves no stranded rows."""
    from types import SimpleNamespace

    from simulate.services.call_rerun import (
        EVAL_ONLY_PRIOR_STATUS_KEY,
        EVAL_ONLY_RERUN_ID_KEY,
    )
    from simulate.temporal.activities import xl
    from tfc.constants.api_calls import APICallStatusChoices

    rerun_id = "e1733000000000deadbeef"
    coord_wf = f"rerun-coord-eval-{test_execution.id}-{rerun_id}"

    agent_definition.agent_type = AgentDefinition.AgentTypeChoices.TEXT
    agent_definition.save(update_fields=["agent_type"])
    run_test.enable_tool_evaluation = True
    run_test.save(update_fields=["enable_tool_evaluation"])
    test_execution.status = TestExecution.ExecutionStatus.EVALUATING
    test_execution.execution_metadata = {"active_rerun_workflow_id": coord_wf}
    test_execution.save(update_fields=["status", "execution_metadata"])
    call_execution.simulation_call_type = CallExecution.SimulationCallType.TEXT
    call_execution.status = CallExecution.CallStatus.ANALYZING
    call_execution.tool_outputs = {}
    call_execution.evaluation_data = {}
    call_execution.call_metadata = {
        EVAL_ONLY_RERUN_ID_KEY: rerun_id,
        EVAL_ONLY_PRIOR_STATUS_KEY: CallExecution.CallStatus.COMPLETED,
    }
    call_execution.save(
        update_fields=[
            "simulation_call_type",
            "status",
            "tool_outputs",
            "evaluation_data",
            "call_metadata",
        ]
    )

    observed_during_call_1: dict[str, Any] = {}
    usage_checks = 0
    cost_logs = 0
    eval_calls = 0

    def _check_usage(*_a, **_k):
        nonlocal usage_checks
        usage_checks += 1
        return SimpleNamespace(allowed=True)

    def _log_cost(**_k):
        nonlocal cost_logs
        cost_logs += 1
        return SimpleNamespace(status=APICallStatusChoices.PROCESSING.value)

    class _FakeJudge:
        llm = SimpleNamespace(model_name="fake-llm", cost={})

        def evaluate_tool_calls(self, _messages):
            return {
                "tool_calls_data": [
                    {"tool_name": "lookup_order", "tool_call_id": "tc-1"},
                    {"tool_name": "lookup_order", "tool_call_id": "tc-2"},
                ],
                "conversation_context": [],
            }

        def _evaluate_single_tool_call(self, **_kwargs):
            nonlocal eval_calls
            eval_calls += 1
            observed_during_call_1["tool_outputs"] = dict(
                CallExecution.objects.get(id=call_execution.id).tool_outputs or {}
            )
            # Lose ownership during tool call 1 before tool call 2 bills.
            TestExecution.objects.filter(id=test_execution.id).update(
                status=TestExecution.ExecutionStatus.CANCELLED
            )
            return {"result": True, "summary": "verified"}

    class _FakeAdapter:
        def get_tool_call_transcript(self, _call):
            return []

    _install_fake_tool_eval_modules(
        monkeypatch,
        judge_cls=_FakeJudge,
        adapter_cls=_FakeAdapter,
        check_usage_fn=_check_usage,
        log_cost_fn=_log_cost,
    )

    xl._run_tool_evaluation_standalone(
        call_execution,
        test_execution,
        child_rerun_id=rerun_id,
    )

    assert observed_during_call_1["tool_outputs"] == {}
    assert usage_checks == 1
    assert cost_logs == 1
    assert eval_calls == 1
    call_execution.refresh_from_db()
    assert call_execution.tool_outputs == {}


@pytest.mark.django_db
@pytest.mark.parametrize("fence_mode", ["cancel_event", "owner_lost"])
def test_standalone_per_eval_failure_fallback_fenced_for_cancelled_or_stale_owner(
    fence_mode,
    organization,
    run_test,
    test_execution,
    call_execution,
):
    import threading

    from simulate.services.call_rerun import (
        EVAL_ONLY_CLAIM_KEY,
        EVAL_ONLY_PRIOR_STATUS_KEY,
        EVAL_ONLY_RERUN_ID_KEY,
        EVAL_ONLY_STAGED_AT_KEY,
    )
    from simulate.temporal.activities import xl

    _create_eval_setup(organization, run_test, call_execution, count=1)
    rerun_id = "f1100000000000deadbeef"
    TestExecution.objects.filter(id=test_execution.id).update(
        status=TestExecution.ExecutionStatus.EVALUATING,
        execution_metadata={
            EVAL_ONLY_CLAIM_KEY: {
                "token": "tok-1",
                "claimed_at": timezone.now().isoformat(),
                "rerun_id": rerun_id,
            }
        },
    )
    CallExecution.objects.filter(id=call_execution.id).update(
        status=CallExecution.CallStatus.ANALYZING,
        call_metadata={
            EVAL_ONLY_RERUN_ID_KEY: rerun_id,
            EVAL_ONLY_PRIOR_STATUS_KEY: CallExecution.CallStatus.COMPLETED,
            EVAL_ONLY_STAGED_AT_KEY: "2026-12-17T09:00:00+00:00",
            "eval_completed": False,
        },
        eval_outputs={},
    )
    call_execution.refresh_from_db()

    cancel_event = threading.Event()
    owner_lost = threading.Event()
    close_calls = 0

    def trigger_fence_before_fallback_lock():
        nonlocal close_calls
        close_calls += 1
        if close_calls == 2:
            if fence_mode == "cancel_event":
                cancel_event.set()
            else:
                expired = (timezone.now() - timedelta(minutes=10)).isoformat()
                TestExecution.objects.filter(id=test_execution.id).update(
                    execution_metadata={
                        EVAL_ONLY_CLAIM_KEY: {
                            "token": "tok-1",
                            "claimed_at": expired,
                            "rerun_id": rerun_id,
                        }
                    }
                )

    with (
        patch.object(
            xl, "close_old_connections", side_effect=trigger_fence_before_fallback_lock
        ),
        patch.object(
            xl,
            "_run_single_evaluation",
            side_effect=RuntimeError("eval failed before row"),
        ),
    ):
        xl._run_evaluations_standalone(
            call_execution,
            child_rerun_id=rerun_id,
            cancel_event=cancel_event,
            owner_lost=owner_lost,
        )

    assert close_calls == 2
    reloaded = CallExecution.objects.get(id=call_execution.id)
    assert reloaded.eval_outputs == {}
    assert reloaded.call_metadata.get("eval_completed") is False
    if fence_mode == "owner_lost":
        assert owner_lost.is_set() is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    "fence_mode",
    ["cancel_event_before_recovery", "cancel_event_in_lock", "owner_lost_in_lock"],
)
def test_standalone_outer_recovery_fenced_for_cancelled_or_stale_owner(
    fence_mode,
    organization,
    run_test,
    test_execution,
    call_execution,
):
    import threading

    from simulate.services.call_rerun import (
        EVAL_ONLY_CLAIM_KEY,
        EVAL_ONLY_PRIOR_STATUS_KEY,
        EVAL_ONLY_RERUN_ID_KEY,
        EVAL_ONLY_STAGED_AT_KEY,
    )
    from simulate.temporal.activities import xl

    _create_eval_setup(organization, run_test, call_execution, count=1)
    rerun_id = "f1200000000000deadbeef"
    TestExecution.objects.filter(id=test_execution.id).update(
        status=TestExecution.ExecutionStatus.EVALUATING,
        execution_metadata={
            EVAL_ONLY_CLAIM_KEY: {
                "token": "tok-1",
                "claimed_at": timezone.now().isoformat(),
                "rerun_id": rerun_id,
            }
        },
    )
    CallExecution.objects.filter(id=call_execution.id).update(
        status=CallExecution.CallStatus.ANALYZING,
        call_metadata={
            EVAL_ONLY_RERUN_ID_KEY: rerun_id,
            EVAL_ONLY_PRIOR_STATUS_KEY: CallExecution.CallStatus.COMPLETED,
            EVAL_ONLY_STAGED_AT_KEY: "2026-12-17T09:00:00+00:00",
            "eval_completed": False,
        },
        eval_outputs={},
    )
    call_execution.refresh_from_db()

    cancel_event = threading.Event()
    owner_lost = threading.Event()
    close_calls = 0

    def close_hook():
        nonlocal close_calls
        close_calls += 1
        if close_calls == 2 and fence_mode == "cancel_event_in_lock":
            cancel_event.set()

    def fail_transcript(_call):
        if fence_mode == "cancel_event_before_recovery":
            cancel_event.set()
        elif fence_mode == "owner_lost_in_lock":
            expired = (timezone.now() - timedelta(minutes=10)).isoformat()
            TestExecution.objects.filter(id=test_execution.id).update(
                execution_metadata={
                    EVAL_ONLY_CLAIM_KEY: {
                        "token": "tok-1",
                        "claimed_at": expired,
                        "rerun_id": rerun_id,
                    }
                }
            )
        raise RuntimeError("outer grading fault")

    with (
        patch.object(xl, "close_old_connections", side_effect=close_hook),
        patch.object(xl, "_build_transcript_data", side_effect=fail_transcript),
    ):
        xl._run_evaluations_standalone(
            call_execution,
            child_rerun_id=rerun_id,
            cancel_event=cancel_event,
            owner_lost=owner_lost,
        )

    reloaded = CallExecution.objects.get(id=call_execution.id)
    assert reloaded.eval_outputs == {}
    assert reloaded.call_metadata.get("eval_completed") is False
    if fence_mode == "cancel_event_before_recovery":
        assert close_calls == 1
    else:
        assert close_calls == 2
    if fence_mode == "owner_lost_in_lock":
        assert owner_lost.is_set() is True
