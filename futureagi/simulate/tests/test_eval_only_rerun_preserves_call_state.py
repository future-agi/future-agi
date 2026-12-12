"""Regression tests for eval-only reruns during active runs.

An eval-only rerun loads calls before acquiring the row lock. It must only
persist ``eval_outputs``, ``call_metadata``, and ``updated_at`` after
re-reading under ``SELECT ... FOR UPDATE``, so concurrent chat start claims,
status transitions, and ``chat_session_id`` metadata written between load and
save survive intact.
"""

import threading
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from simulate.models.agent_definition import AgentDefinition
from simulate.models.chat_message import ChatMessageModel
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import (
    CallExecution,
    CallExecutionSnapshot,
    TestExecution,
)
from simulate.services import call_rerun
from simulate.services.chat_sim import initiate_chat
from simulate.services.types.chat import CreateAssistantResult, CreateSessionResult

HARNESS_RESULT = {"source": "harness", "score": 1.0, "output": "sub-goal met"}


@pytest.fixture
def text_agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Chat Support Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="+1234567890",
        inbound=True,
        description="Text agent for eval-only rerun concurrency tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="Chat Simulator Agent",
        prompt="You are a helpful customer service representative.",
        organization=organization,
        workspace=workspace,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4-turbo",
    )


@pytest.fixture
def scenario(db, organization, workspace, text_agent_definition, simulator_agent):
    return Scenarios.objects.create(
        name="Chat Rerun Concurrency Scenario",
        description="Scenario for concurrent chat initiate and eval-only rerun",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=text_agent_definition,
        simulator_agent=simulator_agent,
    )


@pytest.fixture
def run_test(
    db,
    organization,
    workspace,
    text_agent_definition,
    simulator_agent,
    scenario,
):
    rt = RunTest.objects.create(
        name="Chat Rerun Concurrency Run",
        description="Run test for eval-only rerun partial save coverage",
        agent_definition=text_agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.fixture
def running_execution(db, run_test, simulator_agent, text_agent_definition):
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=text_agent_definition,
    )


@pytest.fixture
def pending_chat_call(db, running_execution, scenario):
    return CallExecution.objects.create(
        test_execution=running_execution,
        scenario=scenario,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        status=CallExecution.CallStatus.PENDING,
        started_at=None,
        eval_outputs={
            "eval1": {"score": 0.9},
            "harness_subgoal": dict(HARNESS_RESULT),
        },
        call_metadata={
            "base_prompt": "You are a chat agent",
            "eval_started": True,
            "eval_completed": True,
        },
    )


@pytest.fixture
def chat_service():
    service = MagicMock()
    service.provider.value = "langgraph"
    service.create_assistant.return_value = CreateAssistantResult(
        success=True,
        assistant_id="asst-race-123",
    )
    service.create_session.return_value = CreateSessionResult(
        success=True,
        session_id="session-race-123",
        messages=[],
    )
    with (
        patch(
            "simulate.services.chat_sim.ChatServiceManager",
            return_value=service,
        ),
        patch(
            "simulate.services.test_executor.TestExecutor._check_call_balance",
            return_value=(True, 100.0, 10.0, None),
        ),
        patch(
            "simulate.services.chat_sim.get_chat_initial_message",
            return_value=("Hi!", "default_hi"),
        ),
        patch("simulate.services.chat_sim.notify_simulation_update"),
    ):
        yield service


def _rerun_route(route, run_test, execution, call):
    if route == "chosen-calls":
        return (
            f"/simulate/test-executions/{execution.id}/rerun-calls/",
            {"rerun_type": "eval_only", "call_execution_ids": [str(call.id)]},
        )
    return (
        f"/simulate/run-tests/{run_test.id}/rerun-test-executions/",
        {"rerun_type": "eval_only", "test_execution_ids": [str(execution.id)]},
    )


@pytest.mark.django_db
def test_eval_only_rerun_preserves_concurrent_chat_initiate_and_blocks_reinitiate(
    auth_client,
    chat_service,
    running_execution,
    pending_chat_call,
):
    real_reread = call_rerun.reread_under_lock
    initiated_state = {}

    def initiate_between_load_and_lock(calls):
        calls = list(calls)
        init_response = auth_client.post(
            f"/simulate/call-executions/{pending_chat_call.id}/chat/send-message/",
            {"initiate_chat": True},
            format="json",
        )
        assert init_response.status_code == status.HTTP_200_OK, init_response.content
        call_row = CallExecution.objects.get(id=pending_chat_call.id)
        initiated_state["started_at"] = call_row.started_at
        return real_reread(calls)

    with (
        patch(
            "simulate.views.run_test.reread_under_lock",
            side_effect=initiate_between_load_and_lock,
        ),
        patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={"workflow_id": "wf-eval-race", "merged": False},
        ),
    ):
        rerun_response = auth_client.post(
            f"/simulate/test-executions/{running_execution.id}/rerun-calls/",
            {
                "rerun_type": "eval_only",
                "call_execution_ids": [str(pending_chat_call.id)],
            },
            format="json",
        )

    assert rerun_response.status_code == status.HTTP_200_OK, rerun_response.content
    assert initiated_state["started_at"] is not None

    pending_chat_call.refresh_from_db()
    assert pending_chat_call.started_at == initiated_state["started_at"]
    assert pending_chat_call.status == CallExecution.CallStatus.ONGOING
    assert pending_chat_call.assistant_id == "asst-race-123"
    assert pending_chat_call.call_metadata["chat_session_id"] == "session-race-123"
    assert pending_chat_call.call_metadata["simulation_assistant_id"] == "asst-race-123"
    assert pending_chat_call.call_metadata["chat_provider"] == "langgraph"
    assert pending_chat_call.call_metadata["base_prompt"] == "You are a chat agent"
    assert pending_chat_call.call_metadata["eval_started"] is False
    assert pending_chat_call.call_metadata["eval_completed"] is False
    assert pending_chat_call.eval_outputs == {"harness_subgoal": HARNESS_RESULT}
    chat_messages = ChatMessageModel.objects.filter(call_execution=pending_chat_call)
    assert chat_messages.count() == 1
    eval_snapshots = CallExecutionSnapshot.objects.filter(
        call_execution=pending_chat_call,
        rerun_type=CallExecutionSnapshot.RerunType.EVAL_ONLY,
    )
    assert eval_snapshots.count() == 1

    # Because started_at and ONGOING survived the rerun, a second initiate is rejected.
    second_initiate = auth_client.post(
        f"/simulate/call-executions/{pending_chat_call.id}/chat/send-message/",
        {"initiate_chat": True},
        format="json",
    )
    assert second_initiate.status_code == status.HTTP_409_CONFLICT
    assert "This chat has already started." in str(second_initiate.content)
    chat_service.create_assistant.assert_called_once()
    chat_service.create_session.assert_called_once()


@pytest.mark.django_db
def test_eval_only_rerun_preserves_in_flight_start_claim_for_fenced_initiate(
    auth_client,
    chat_service,
    organization,
    workspace,
    running_execution,
    pending_chat_call,
):
    real_reread = call_rerun.reread_under_lock
    claimed_at = timezone.now()

    def claim_between_load_and_lock(calls):
        calls = list(calls)
        updated = CallExecution.objects.filter(
            id=pending_chat_call.id,
            status=CallExecution.CallStatus.PENDING,
            started_at__isnull=True,
        ).update(started_at=claimed_at)
        assert updated == 1
        return real_reread(calls)

    with (
        patch(
            "simulate.views.run_test.reread_under_lock",
            side_effect=claim_between_load_and_lock,
        ),
        patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={"workflow_id": "wf-eval-claim", "merged": False},
        ),
    ):
        rerun_response = auth_client.post(
            f"/simulate/test-executions/{running_execution.id}/rerun-calls/",
            {
                "rerun_type": "eval_only",
                "call_execution_ids": [str(pending_chat_call.id)],
            },
            format="json",
        )

    assert rerun_response.status_code == status.HTTP_200_OK, rerun_response.content
    pending_chat_call.refresh_from_db()
    assert pending_chat_call.started_at == claimed_at
    assert pending_chat_call.status == CallExecution.CallStatus.PENDING
    assert pending_chat_call.call_metadata["eval_started"] is False
    assert pending_chat_call.call_metadata["eval_completed"] is False

    # The in-flight initiate's fence still matches after the rerun finishes.
    messages = initiate_chat(
        call_execution=pending_chat_call,
        organization=organization,
        workspace=workspace,
        claimed_at=claimed_at,
    )
    assert messages is not None
    pending_chat_call.refresh_from_db()
    assert pending_chat_call.status == CallExecution.CallStatus.ONGOING
    assert pending_chat_call.call_metadata["chat_session_id"] == "session-race-123"


@pytest.mark.django_db
def test_eval_only_rerun_sql_locks_row_and_updates_only_eval_columns(
    auth_client,
    running_execution,
    pending_chat_call,
):
    with (
        CaptureQueriesContext(connection) as queries,
        patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={"workflow_id": "wf-eval-sql", "merged": False},
        ),
    ):
        response = auth_client.post(
            f"/simulate/test-executions/{running_execution.id}/rerun-calls/",
            {
                "rerun_type": "eval_only",
                "call_execution_ids": [str(pending_chat_call.id)],
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    sql_list = [q["sql"] for q in queries.captured_queries]

    row_locks = [
        sql
        for sql in sql_list
        if 'FROM "simulate_call_execution"' in sql and "FOR UPDATE" in sql
    ]
    assert row_locks

    update_sql = [sql for sql in sql_list if 'UPDATE "simulate_call_execution"' in sql]
    assert update_sql
    for sql in update_sql:
        assert '"eval_outputs"' in sql
        assert '"call_metadata"' in sql
        assert '"started_at"' not in sql
        assert '"status"' not in sql
        assert '"assistant_id"' not in sql
        assert '"completed_at"' not in sql


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
def test_eval_only_rerun_both_routes_preserve_claim_and_session(
    route,
    auth_client,
    run_test,
    running_execution,
    pending_chat_call,
):
    running_execution.status = TestExecution.ExecutionStatus.EVALUATING
    running_execution.save(update_fields=["status"])

    real_reread = call_rerun.reread_under_lock
    claimed_at = timezone.now()

    def write_claim_and_session_meanwhile(calls):
        calls = list(calls)
        CallExecution.objects.filter(id=pending_chat_call.id).update(
            started_at=claimed_at,
            status=CallExecution.CallStatus.ONGOING,
            assistant_id="asst-concurrent-1",
            call_metadata={
                **(pending_chat_call.call_metadata or {}),
                "chat_session_id": "session-concurrent-1",
            },
        )
        return real_reread(calls)

    url, body = _rerun_route(route, run_test, running_execution, pending_chat_call)
    with (
        patch(
            "simulate.views.run_test.reread_under_lock",
            side_effect=write_claim_and_session_meanwhile,
        ),
        patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={"workflow_id": "wf-eval-routes", "merged": False},
        ),
    ):
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    pending_chat_call.refresh_from_db()
    assert pending_chat_call.started_at == claimed_at
    assert pending_chat_call.status == CallExecution.CallStatus.ONGOING
    assert pending_chat_call.assistant_id == "asst-concurrent-1"
    assert pending_chat_call.call_metadata["chat_session_id"] == "session-concurrent-1"
    assert pending_chat_call.call_metadata["base_prompt"] == "You are a chat agent"
    assert pending_chat_call.call_metadata["eval_started"] is False
    assert pending_chat_call.call_metadata["eval_completed"] is False
    assert pending_chat_call.eval_outputs == {"harness_subgoal": HARNESS_RESULT}


@pytest.mark.django_db(transaction=True)
def test_eval_only_rerun_waits_for_row_lock_before_merging_metadata(
    auth_client,
    running_execution,
    pending_chat_call,
):
    real_reread = call_rerun.reread_under_lock
    claimed_at = timezone.now()
    lock_acquired = threading.Event()
    entered_reread = threading.Event()
    release_writer = threading.Event()
    rerun_done = threading.Event()
    writer_errors: list[BaseException] = []
    blocked_while_locked: list[bool] = []

    def concurrent_writer():
        try:
            with transaction.atomic():
                locked = CallExecution.objects.select_for_update().get(
                    id=pending_chat_call.id
                )
                lock_acquired.set()
                assert release_writer.wait(timeout=30)
                locked.started_at = claimed_at
                locked.status = CallExecution.CallStatus.ONGOING
                locked.assistant_id = "asst-locked-1"
                locked.call_metadata = {
                    **(locked.call_metadata or {}),
                    "chat_session_id": "session-locked-1",
                }
                locked.save(
                    update_fields=[
                        "started_at",
                        "status",
                        "assistant_id",
                        "call_metadata",
                    ]
                )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            writer_errors.append(exc)
        finally:
            connection.close()

    def release_after_lock_wait():
        if entered_reread.wait(timeout=30):
            blocked_while_locked.append(not rerun_done.wait(timeout=0.3))
        release_writer.set()

    def signaling_reread(calls):
        entered_reread.set()
        return real_reread(calls)

    writer_thread = threading.Thread(target=concurrent_writer)
    controller_thread = threading.Thread(target=release_after_lock_wait)
    writer_thread.start()
    try:
        assert lock_acquired.wait(timeout=30)
        controller_thread.start()
        with (
            patch(
                "simulate.views.run_test.reread_under_lock",
                side_effect=signaling_reread,
            ),
            patch(
                "simulate.temporal.client.rerun_call_executions",
                return_value={"workflow_id": "wf-eval-lock", "merged": False},
            ),
        ):
            response = auth_client.post(
                f"/simulate/test-executions/{running_execution.id}/rerun-calls/",
                {
                    "rerun_type": "eval_only",
                    "call_execution_ids": [str(pending_chat_call.id)],
                },
                format="json",
            )
    finally:
        rerun_done.set()
        entered_reread.set()
        release_writer.set()
        writer_thread.join(timeout=30)
        if controller_thread.ident is not None:
            controller_thread.join(timeout=30)

    assert not writer_errors
    assert blocked_while_locked == [True]
    assert response.status_code == status.HTTP_200_OK, response.content

    pending_chat_call.refresh_from_db()
    assert pending_chat_call.started_at == claimed_at
    assert pending_chat_call.status == CallExecution.CallStatus.ONGOING
    assert pending_chat_call.assistant_id == "asst-locked-1"
    assert pending_chat_call.call_metadata["chat_session_id"] == "session-locked-1"
    assert pending_chat_call.call_metadata["base_prompt"] == "You are a chat agent"
    assert pending_chat_call.call_metadata["eval_started"] is False
    assert pending_chat_call.call_metadata["eval_completed"] is False
    assert pending_chat_call.eval_outputs == {"harness_subgoal": HARNESS_RESULT}
