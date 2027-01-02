"""Functional coverage for chat-sim get-id-by-name, chat-execute, and batch endpoints."""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    RunTest,
    Scenarios,
    SimulatorAgent,
)
from simulate.models import TestExecution as SimulationTestExecution

# ============================================================================
# Shared helpers
# ============================================================================


def _seed_chat_stack(organization, workspace, run_test_name="Chat Test Run"):
    """Create AgentDefinition + SimulatorAgent + Scenario + RunTest for chat."""
    agent_definition = AgentDefinition.objects.create(
        agent_name=f"Chat Agent {uuid.uuid4().hex[:6]}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Chat agent for functional tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator_agent = SimulatorAgent.objects.create(
        name=f"Sim {uuid.uuid4().hex[:6]}",
        prompt="You are a customer.",
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4-turbo",
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name=f"Scenario {uuid.uuid4().hex[:6]}",
        description="Chat scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=run_test_name,
        description="Chat run",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    return {
        "agent_definition": agent_definition,
        "simulator_agent": simulator_agent,
        "scenario": scenario,
        "run_test": run_test,
    }


# ============================================================================
# GET /simulate/run-tests/get-id-by-name/<name>/
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestRunTestGetIdByName:
    URL = "/simulate/run-tests/get-id-by-name/{name}/"

    def test_get_id_by_name_returns_run_test_id(
        self, auth_client, organization, workspace
    ):
        seeded = _seed_chat_stack(
            organization, workspace, run_test_name="Named Chat Run"
        )
        run_test = seeded["run_test"]

        response = auth_client.get(self.URL.format(name="Named Chat Run"))

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["status"] is True
        result = body["result"]
        assert result["run_test_id"] == str(run_test.id)
        assert result["run_test_name"] == "Named Chat Run"

    def test_get_id_by_name_unknown_returns_400(
        self, auth_client, organization, workspace
    ):
        # View calls self.gm.bad_request("Run test not found") for the not-found
        # case, so the on-wire status is 400 with status=False.
        _seed_chat_stack(organization, workspace, run_test_name="Present Run")

        response = auth_client.get(self.URL.format(name="does-not-exist"))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["status"] is False
        assert "Run test not found" in str(body)

    def test_get_id_by_name_other_organization_is_hidden(
        self, auth_client, organization, workspace, user, db
    ):
        other_org = Organization.objects.create(name="Other Org For NameLookup")
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Org Default Workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        _seed_chat_stack(other_org, other_workspace, run_test_name="Shared Name")

        # Seed nothing in auth_client's org - the name only exists in other_org.
        response = auth_client.get(self.URL.format(name="Shared Name"))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["status"] is False
        assert "Run test not found" in str(body)

    @staticmethod
    def _other_workspace(organization, user):
        return Workspace.no_workspace_objects.create(
            name=f"Other Workspace {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )

    def test_get_id_by_name_prefers_callers_workspace_over_newer_same_name(
        self, auth_client, organization, workspace, user
    ):
        own = _seed_chat_stack(organization, workspace, run_test_name="Same Name")
        own_run_test = own["run_test"]
        own_run_test.agent_version = own["agent_definition"].create_version(
            description="v1",
            commit_message="initial",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
        own_run_test.save(update_fields=["agent_version"])

        other = _seed_chat_stack(
            organization,
            self._other_workspace(organization, user),
            run_test_name="Same Name",
        )
        # Make the other workspace's run test strictly the newest in the org.
        RunTest.no_workspace_objects.filter(pk=other["run_test"].pk).update(
            created_at=own_run_test.created_at + timedelta(minutes=5)
        )

        response = auth_client.get(self.URL.format(name="Same Name"))

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["run_test_id"] == str(own_run_test.id)

        execute = auth_client.post(
            f"/simulate/run-tests/{own_run_test.id}/chat-execute/",
            {},
            format="json",
        )
        assert execute.status_code == status.HTTP_200_OK
        assert execute.json()["result"]["run_test_id"] == str(own_run_test.id)

    def test_get_id_by_name_other_workspace_only_is_not_found(
        self, auth_client, organization, user
    ):
        _seed_chat_stack(
            organization,
            self._other_workspace(organization, user),
            run_test_name="Elsewhere Only",
        )

        response = auth_client.get(self.URL.format(name="Elsewhere Only"))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Run test not found" in str(response.json())

    def test_get_id_by_name_duplicate_in_scope_is_rejected(
        self, auth_client, organization, workspace
    ):
        _seed_chat_stack(organization, workspace, run_test_name="Twice Named")
        _seed_chat_stack(organization, workspace, run_test_name="Twice Named")

        response = auth_client.get(self.URL.format(name="Twice Named"))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["status"] is False
        assert "2 run tests are named 'Twice Named'" in str(body)
        assert "run_test_id" not in str(body)

    def test_get_id_by_name_unauthenticated_is_rejected(self, api_client):
        response = api_client.get(self.URL.format(name="anything"))
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )


# ============================================================================
# POST /simulate/run-tests/<uuid:run_test_id>/chat-execute/
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestRunTestChatExecute:
    URL = "/simulate/run-tests/{run_test_id}/chat-execute/"

    def test_chat_execute_starts_test_execution(
        self, auth_client, organization, workspace
    ):
        seeded = _seed_chat_stack(organization, workspace)
        run_test = seeded["run_test"]
        agent_definition = seeded["agent_definition"]
        agent_version = agent_definition.create_version(
            description="v1",
            commit_message="initial",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
        run_test.agent_version = agent_version
        run_test.save(update_fields=["agent_version"])

        before_count = SimulationTestExecution.objects.filter(run_test=run_test).count()

        response = auth_client.post(
            self.URL.format(run_test_id=run_test.id),
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["status"] is True
        result = body["result"]
        assert result["run_test_id"] == str(run_test.id)
        assert uuid.UUID(result["execution_id"])
        assert result["status"] == SimulationTestExecution.ExecutionStatus.PENDING
        assert len(result["total_scenarios"]) == 1

        after_count = SimulationTestExecution.objects.filter(run_test=run_test).count()
        assert after_count == before_count + 1
        assert SimulationTestExecution.objects.filter(
            id=result["execution_id"]
        ).exists()

    @pytest.mark.requires_ee
    def test_chat_execute_at_the_plan_limit_creates_no_execution(
        self, auth_client, organization, workspace, monkeypatch
    ):
        from ee.usage.schemas.events import CheckResult
        from ee.usage.services import metering

        seeded = _seed_chat_stack(organization, workspace)
        run_test = seeded["run_test"]
        checked = []

        def refuse(org_id, event_type, *args, **kwargs):
            checked.append(event_type)
            return CheckResult(
                allowed=False,
                error_code="FREE_TIER_LIMIT",
                dimension="text_sim_tokens",
                reason="Free plan limit reached",
            )

        monkeypatch.setattr("simulate.services.harness_usage.is_oss", lambda: False)
        monkeypatch.setattr(metering, "check_usage", refuse)

        response = auth_client.post(
            self.URL.format(run_test_id=run_test.id), {}, format="json"
        )

        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert response.json()["error_code"] == "FREE_TIER_LIMIT"
        assert checked == ["text_call"]
        assert not SimulationTestExecution.objects.filter(run_test=run_test).exists()

    def test_a_long_sdk_chat_run_is_not_taken_for_an_expired_reservation(
        self, auth_client, organization, workspace
    ):
        """The clean-up jobs run beside an SDK's run from its creation on: the
        run keeps waiting for its chats, and keeps going for hours."""
        from simulate.services import stranded_runs_sweep
        from simulate.tasks.chat_sim import monitor_test_execution_for_chat

        seeded = _seed_chat_stack(organization, workspace)
        run_test = seeded["run_test"]
        run_test.agent_version = seeded["agent_definition"].create_version(
            description="v1",
            commit_message="initial",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
        run_test.save(update_fields=["agent_version"])
        started = auth_client.post(
            self.URL.format(run_test_id=run_test.id), {}, format="json"
        )
        execution = SimulationTestExecution.objects.get(
            id=started.json()["result"]["execution_id"]
        )

        # The monitor's tick between the SDK's first two requests.
        with patch("tfc.temporal.drop_in.decorator.close_old_connections"):
            monitor_test_execution_for_chat(str(execution.id))
        execution.refresh_from_db()
        assert execution.status == SimulationTestExecution.ExecutionStatus.PENDING

        batch = auth_client.post(
            f"/simulate/test-executions/{execution.id}/chat/call-executions/batch/",
            {},
            format="json",
        )
        assert batch.status_code == status.HTTP_200_OK
        call_id = batch.json()["result"]["call_execution_ids"][0]
        CallExecution.objects.filter(id=call_id).update(
            status=CallExecution.CallStatus.ONGOING, started_at=timezone.now()
        )

        # What initiate_chat writes: one UPDATE that leaves updated_at alone.
        long_ago = timezone.now() - timedelta(hours=3)
        for run_status in (
            SimulationTestExecution.ExecutionStatus.RUNNING,
            SimulationTestExecution.ExecutionStatus.EVALUATING,
        ):
            SimulationTestExecution.no_workspace_objects.filter(id=execution.id).update(
                status=run_status, created_at=long_ago, updated_at=long_ago
            )
            with patch.object(
                stranded_runs_sweep,
                "test_execution_workflow_running",
                return_value=False,
            ):
                reservations = (
                    stranded_runs_sweep.sweep_orphaned_execution_reservations()
                )
                stranded = stranded_runs_sweep.sweep_stranded_test_executions()

            assert reservations["terminalized"] == 0
            assert stranded["failed"] == 0
            execution.refresh_from_db()
            assert execution.status == run_status
            assert execution.error_reason is None

    def test_chat_execute_unknown_run_test_returns_404(self, auth_client):
        response = auth_client.post(
            self.URL.format(run_test_id=uuid.uuid4()),
            {},
            format="json",
        )
        # Product bug: RunTestChatExecutionView.post wraps the whole body in a
        # bare `except Exception` that also catches Http404 from
        # get_object_or_404, turning genuine not-found responses into 500. The
        # correct status is 404; capture the current behavior so this suite
        # stays green while flagging the gap.
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_chat_execute_other_organization_returns_404(
        self, auth_client, organization, workspace, user, db
    ):
        other_org = Organization.objects.create(name="Other Org For ChatExecute")
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Org Default Workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        other_seeded = _seed_chat_stack(other_org, other_workspace)
        other_run_test = other_seeded["run_test"]

        response = auth_client.post(
            self.URL.format(run_test_id=other_run_test.id),
            {},
            format="json",
        )

        # Same product bug as unknown-id: the bare except swallows Http404 and
        # returns 500. Either way, the guarantee we care about is that no
        # TestExecution row is written against the foreign run_test.
        assert not SimulationTestExecution.objects.filter(
            run_test=other_run_test
        ).exists()
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_chat_execute_unauthenticated_is_rejected(self, api_client):
        response = api_client.post(
            self.URL.format(run_test_id=uuid.uuid4()),
            {},
            format="json",
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )


# ============================================================================
# POST /simulate/test-executions/<uuid>/chat/call-executions/batch/
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestChatCallExecutionsBatch:
    URL = "/simulate/test-executions/{test_execution_id}/chat/call-executions/batch/"

    def _seed_test_execution(self, organization, workspace):
        seeded = _seed_chat_stack(organization, workspace)
        agent_definition = seeded["agent_definition"]
        agent_version = agent_definition.create_version(
            description="batch version",
            commit_message="init",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
        run_test = seeded["run_test"]
        run_test.agent_version = agent_version
        run_test.save(update_fields=["agent_version"])
        test_execution = SimulationTestExecution.objects.create(
            run_test=run_test,
            status=SimulationTestExecution.ExecutionStatus.PENDING,
            total_scenarios=1,
            total_calls=1,
            agent_definition=agent_definition,
            agent_version=agent_version,
            simulator_agent=seeded["simulator_agent"],
            scenario_ids=[str(seeded["scenario"].id)],
        )
        return test_execution, seeded

    def test_chat_call_executions_batch_unknown_returns_404(self, auth_client):
        # View returns bad_request("Test execution not found") which is 400 on
        # the wire; capture that so any tightening to a real 404 is a signal.
        response = auth_client.post(
            self.URL.format(test_execution_id=uuid.uuid4()),
            {},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Test execution not found" in str(response.content)

    def test_chat_call_executions_batch_other_workspace_returns_404(
        self, auth_client, organization, workspace, user, db
    ):
        # Cross-workspace within the same org: the batch view scopes the run to
        # the caller's workspace, so a foreign workspace's run reads exactly
        # like a missing one and no call rows are written for it.
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Chat Batch Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_te, _ = self._seed_test_execution(organization, other_workspace)

        calls_before = CallExecution.objects.filter(test_execution=other_te).count()

        response = auth_client.post(
            self.URL.format(test_execution_id=other_te.id),
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Test execution not found" in str(response.content)
        assert (
            CallExecution.objects.filter(test_execution=other_te).count()
            == calls_before
        )

    def test_chat_call_executions_batch_other_org_hosted_run_reads_as_missing(
        self, auth_client, organization, workspace, user, db
    ):
        # Another organization's run, even a hosted one, answers exactly as a
        # missing id does: no hosted-run refusal text, and no rows written.
        other_org = Organization.objects.create(name="Other Org For ChatBatch")
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Org Batch Workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        other_te, _ = self._seed_test_execution(other_org, other_workspace)
        other_te.execution_metadata = {"run_connector": "vapi"}
        other_te.save(update_fields=["execution_metadata"])
        calls_before = CallExecution.objects.filter(test_execution=other_te).count()

        foreign = auth_client.post(
            self.URL.format(test_execution_id=other_te.id), {}, format="json"
        )
        missing = auth_client.post(
            self.URL.format(test_execution_id=uuid.uuid4()), {}, format="json"
        )

        assert foreign.status_code == missing.status_code
        assert foreign.json() == missing.json()
        assert (
            CallExecution.objects.filter(test_execution=other_te).count()
            == calls_before
        )

    def test_chat_call_executions_batch_invalid_body_returns_400(
        self, auth_client, organization, workspace
    ):
        test_execution, _ = self._seed_test_execution(organization, workspace)

        response = auth_client.post(
            self.URL.format(test_execution_id=test_execution.id),
            {"legacy_extra": "not-a-real-field"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # reject_unknown_fields=True on the batch view surfaces the offending
        # field name in the body.
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]

    def test_chat_call_executions_batch_empty_scenarios_returns_400(
        self, auth_client, organization, workspace
    ):
        # A test_execution whose scenarios have all been processed (or has no
        # scenarios seeded) exits the batch loop with zero CallExecutions and
        # surfaces a 400 with a "No remaining call executions" body.
        test_execution, _ = self._seed_test_execution(organization, workspace)
        # Drain the batch to leave nothing to process.
        test_execution.scenario_ids = []
        test_execution.save(update_fields=["scenario_ids"])

        response = auth_client.post(
            self.URL.format(test_execution_id=test_execution.id),
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "No remaining call executions" in str(response.content)
        assert not CallExecution.objects.filter(test_execution=test_execution).exists()

    @pytest.mark.parametrize(
        ("settled", "reopened"),
        [("completed", "running"), ("failed", "running"), ("cancelled", "cancelled")],
    )
    def test_the_next_page_of_chats_can_start_in_a_run_the_first_page_settled(
        self, auth_client, organization, workspace, settled, reopened
    ):
        test_execution, seeded = self._seed_test_execution(organization, workspace)
        scenarios = [
            Scenarios.objects.create(
                name=f"Page scenario {index}",
                description="Chat scenario",
                source="test",
                scenario_type=Scenarios.ScenarioTypes.SCRIPT,
                organization=organization,
                workspace=workspace,
                agent_definition=seeded["agent_definition"],
                simulator_agent=seeded["simulator_agent"],
                status=StatusType.COMPLETED.value,
            )
            for index in range(11)
        ]
        test_execution.scenario_ids = [str(scenario.id) for scenario in scenarios]
        test_execution.save(update_fields=["scenario_ids"])
        url = self.URL.format(test_execution_id=test_execution.id)

        first = auth_client.post(url, {}, format="json").json()["result"]
        # The SDK stops asking once nothing more is announced.
        assert first["has_more"] is True
        test_execution.refresh_from_db()
        assert test_execution.status == (
            SimulationTestExecution.ExecutionStatus.PENDING
        )

        ended_at = timezone.now() - timedelta(minutes=1)
        SimulationTestExecution.objects.filter(id=test_execution.id).update(
            status=settled, completed_at=ended_at, error_reason="Ended too early"
        )
        second = auth_client.post(url, {}, format="json").json()["result"]
        assert second["has_more"] is False
        assert (
            len(first["call_execution_ids"]) + len(second["call_execution_ids"]) == 11
        )
        test_execution.refresh_from_db()
        assert test_execution.status == reopened
        # A run that goes on has not ended, so nothing says why it did.
        stays_ended = settled == reopened
        assert test_execution.completed_at == (ended_at if stays_ended else None)
        assert test_execution.error_reason == (
            "Ended too early" if stays_ended else None
        )

    def test_chat_call_executions_batch_unauthenticated_is_rejected(self, api_client):
        response = api_client.post(
            self.URL.format(test_execution_id=uuid.uuid4()),
            {},
            format="json",
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
