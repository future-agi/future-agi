"""Commit-hook WebSocket event tests for Simulate Environment status updates."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from temporalio.testing import ActivityEnvironment

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.error_localizer_model import (
    ErrorLocalizerSource,
    ErrorLocalizerStatus,
    ErrorLocalizerTask,
)
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    HarnessAgentVersionRuntime,
    HarnessBenchmarkImport,
    HarnessNudge,
    HarnessSourceReview,
    HarnessSourceScenarioGeneration,
    HostedHarnessConversation,
    HostedHarnessJob,
    RunTest,
    Scenarios,
    SimulateAsk,
    TestExecution,
)
from simulate.services import (
    agent_version_steps,
    ask_engine,
    harness_agent_versions,
    ready_agent_reading,
)
from simulate.services.ask_selection import FrozenSelection, SelectionKind
from simulate.services.harness_fit import FitProgress
from simulate.services.harness_source_generation import process as process_generation
from simulate.services.hosted_harness import fail_unscheduled, fail_unscheduled_run
from simulate.services.test_executor import TestExecutor
from simulate.temporal.activities.small import update_call_status
from simulate.temporal.types.activities import UpdateCallStatusInput
from simulate.utils.websocket_notifications import EnvironmentUpdateResource
from sockets.org_scope import environment_updates_group

pytestmark = pytest.mark.django_db


def _group_calls(mock_layer: MagicMock) -> list[tuple[str, dict]]:
    return [
        (call.args[0], call.args[1]["payload"])
        for call in mock_layer.group_send.call_args_list
    ]


def _make_job(
    organization: Organization,
    workspace: Workspace | None,
    *,
    state: str = HostedHarnessJob.State.QUEUED,
    current_stage: str = "queued",
    environment: HostedHarnessJob | None = None,
    run_test: RunTest | None = None,
    test_execution: TestExecution | None = None,
) -> HostedHarnessJob:
    now = timezone.now()
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=environment,
        run_id=uuid4(),
        idempotency_key=f"ws-test-{uuid4().hex}",
        request_digest="sha256:" + "0" * 64,
        schema_version="futureagi.harness-job.v1",
        payload={"metadata": {"secret_token": "must-not-leak"}},
        state=state,
        current_stage=current_stage,
        seed=42,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=now + timedelta(hours=1),
        run_test=run_test,
        test_execution=test_execution,
    )


class _ForcedRollbackError(RuntimeError):
    pass


def test_harness_job_status_change_publishes_to_workspace_group_only(
    organization, workspace, user, django_capture_on_commit_callbacks
):
    other_org = Organization.objects.create(name=f"Other Org {uuid4().hex[:8]}")
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Other WS {uuid4().hex[:8]}",
        organization=organization,
        created_by=user,
    )
    job = _make_job(organization, workspace)
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with pytest.raises(_ForcedRollbackError):
            with transaction.atomic():
                job.state = HostedHarnessJob.State.RUNNING
                job.current_stage = "authoring"
                job.save(update_fields=["state", "current_stage", "updated_at"])
                raise _ForcedRollbackError("rollback")

    assert _group_calls(layer) == []

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with transaction.atomic():
            job.state = HostedHarnessJob.State.RUNNING
            job.current_stage = "authoring"
            job.save(update_fields=["state", "current_stage", "updated_at"])

    calls = _group_calls(layer)
    assert len(calls) == 1
    group_name, payload = calls[0]
    expected_group = environment_updates_group(organization.id, workspace.id)
    assert group_name == expected_group
    assert group_name != environment_updates_group(other_org.id, workspace.id)
    assert group_name != environment_updates_group(organization.id, other_workspace.id)
    assert payload["type"] == "environment_update"
    assert payload["data"]["resource"] == "harness_job"
    assert payload["data"]["job_id"] == str(job.id)
    assert payload["data"]["environment_id"] == str(job.id)
    assert payload["data"]["state"] == HostedHarnessJob.State.RUNNING
    assert payload["data"]["stage"] == "authoring"
    assert "must-not-leak" not in str(payload)
    assert "payload" not in payload["data"]


def test_queryset_update_fail_unscheduled_and_fail_unscheduled_run_publish(
    organization, workspace, django_capture_on_commit_callbacks
):
    env_job = _make_job(organization, workspace)
    run_test = RunTest.no_workspace_objects.create(
        name=f"RunTest {uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.PENDING
    )
    run_job = _make_job(
        organization,
        workspace,
        environment=env_job,
        run_test=run_test,
        test_execution=execution,
    )
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        assert fail_unscheduled(env_job, "scheduler unavailable") is not None
        assert fail_unscheduled_run(run_job) is True

    calls = _group_calls(layer)
    expected_group = environment_updates_group(organization.id, workspace.id)
    assert all(group == expected_group for group, _ in calls)
    resources = [payload["data"]["resource"] for _, payload in calls]
    assert resources.count("harness_job") == 2
    assert resources.count("simulation_run") == 1
    sim_event = next(
        payload
        for _, payload in calls
        if payload["data"]["resource"] == "simulation_run"
    )
    assert sim_event["data"]["test_execution_id"] == str(execution.id)
    assert sim_event["data"]["state"] == TestExecution.ExecutionStatus.FAILED


def test_null_workspace_job_publishes_to_org_group_only(
    organization, workspace, django_capture_on_commit_callbacks
):
    job = _make_job(organization, None)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(workspace=None)
    job.refresh_from_db()
    assert job.workspace_id is None
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        job.state = HostedHarnessJob.State.COMPLETED
        job.current_stage = "completed"
        job.save(update_fields=["state", "current_stage", "updated_at"])

    calls = _group_calls(layer)
    assert len(calls) == 1
    group_name, payload = calls[0]
    assert group_name == environment_updates_group(organization.id, None)
    assert group_name != environment_updates_group(organization.id, workspace.id)
    assert payload["data"]["workspace_id"] is None


def test_conversation_source_review_and_generation_publish_to_right_group(
    organization, workspace, django_capture_on_commit_callbacks
):
    job = _make_job(organization, workspace, state=HostedHarnessJob.State.COMPLETED)
    conversation = HostedHarnessConversation.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        state=HostedHarnessConversation.State.WARM_IDLE,
    )
    review = HarnessSourceReview.objects.create(
        organization=organization,
        workspace=workspace,
        owner=job,
        owner_kind=HarnessSourceReview.Owner.ENVIRONMENT,
        state=HarnessSourceReview.State.READING,
        basis={"version": 1},
        expires_at=timezone.now() + timedelta(hours=1),
    )
    generation = HarnessSourceScenarioGeneration.objects.create(
        review=review,
        state=HarnessSourceScenarioGeneration.State.QUEUED,
        requested_count=5,
        source_digest="sha256:" + "b" * 64,
        basis={"version": 1},
    )
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        conversation.state = HostedHarnessConversation.State.RESPONDING
        conversation.save(update_fields=["state", "updated_at"])

        review.state = HarnessSourceReview.State.READY
        review.save(update_fields=["state"])

        with patch(
            "simulate.services.harness_source_generation._basis",
            return_value={"version": 2},
        ):
            process_generation(generation.id)

    calls = _group_calls(layer)
    expected_group = environment_updates_group(organization.id, workspace.id)
    assert calls
    assert all(group == expected_group for group, _ in calls)
    resources = [payload["data"]["resource"] for _, payload in calls]
    assert "conversation" in resources
    assert "source_review" in resources
    assert "source_generation" in resources
    gen_states = [
        payload["data"]["state"]
        for _, payload in calls
        if payload["data"]["resource"] == "source_generation"
    ]
    assert HarnessSourceScenarioGeneration.State.RUNNING in gen_states
    assert HarnessSourceScenarioGeneration.State.STALE in gen_states


def test_fit_progress_publishes_release_fit_updates_to_workspace_group(
    organization, workspace
):
    layer = MagicMock(group_send=AsyncMock())
    with patch(
        "simulate.utils.websocket_notifications.get_channel_layer",
        return_value=layer,
    ):
        progress = FitProgress.for_request(
            organization, "prog-123", workspace=workspace
        )
        progress.start("agent")
        progress.done("agent")

    calls = _group_calls(layer)
    expected_group = environment_updates_group(organization.id, workspace.id)
    assert len(calls) == 3
    assert all(group == expected_group for group, _ in calls)
    assert all(payload["data"]["resource"] == "release_fit" for _, payload in calls)
    assert all(payload["data"]["progress_id"] == "prog-123" for _, payload in calls)


def _make_agent_runtime(
    organization: Organization,
    workspace: Workspace,
    *,
    definition: AgentDefinition | None = None,
    version_number: int = 1,
    preflight_status: str = HarnessAgentVersionRuntime.PreflightStatus.PENDING,
    agent_payload: dict | None = None,
    preflight_report: dict | None = None,
) -> tuple[AgentVersion, HarnessAgentVersionRuntime]:
    if definition is None:
        definition = AgentDefinition.no_workspace_objects.create(
            agent_name=f"ws-agent-{uuid4().hex[:8]}",
            agent_type="text",
            provider="",
            inbound=True,
            organization=organization,
            workspace=workspace,
            description="",
        )
    version = AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        version_number=version_number,
        version_name=f"v{version_number}",
        organization=organization,
        workspace=workspace,
        description="",
        commit_message="",
    )
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=definition,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + uuid4().hex + uuid4().hex,
        source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        source={"archive_artifact_id": str(uuid4())},
        preflight_status=preflight_status,
        agent_payload=agent_payload or {},
        preflight_report=preflight_report,
    )
    return version, runtime


def test_cancel_settle_publishes_simulation_run_update(
    organization, workspace, django_capture_on_commit_callbacks
):
    run_test = RunTest.no_workspace_objects.create(
        name=f"Cancel RunTest {uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.CANCELLING
    )
    executor = TestExecutor.__new__(TestExecutor)
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        moved = executor._check_and_update_test_execution_completion(
            execution.id, strict=True
        )

    assert moved is True
    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.CANCELLED
    calls = _group_calls(layer)
    assert len(calls) == 1
    group_name, payload = calls[0]
    assert group_name == environment_updates_group(organization.id, workspace.id)
    assert payload["data"]["resource"] == "simulation_run"
    assert payload["data"]["run_test_id"] == str(run_test.id)
    assert payload["data"]["test_execution_id"] == str(execution.id)
    assert payload["data"]["workspace_id"] == str(workspace.id)
    assert payload["data"]["state"] == TestExecution.ExecutionStatus.CANCELLED


def test_user_cancel_publishes_simulation_run_update(
    organization, workspace, django_capture_on_commit_callbacks
):
    run_test = RunTest.no_workspace_objects.create(
        name=f"User cancel RunTest {uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.CANCELLING
    )
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        result = TestExecutor(initialize_voice_service=False).cancel_test(
            test_execution_id=str(execution.id)
        )

    assert result["success"] is True
    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.CANCELLED
    calls = _group_calls(layer)
    assert len(calls) == 1
    group_name, payload = calls[0]
    assert group_name == environment_updates_group(organization.id, workspace.id)
    assert payload["data"]["resource"] == "simulation_run"
    assert payload["data"]["test_execution_id"] == str(execution.id)
    assert payload["data"]["state"] == TestExecution.ExecutionStatus.CANCELLED


def test_agent_version_preflight_and_reading_updates_publish_versioning(
    organization, workspace, monkeypatch, django_capture_on_commit_callbacks
):
    expected_group = environment_updates_group(organization.id, workspace.id)
    status_enum = HarnessAgentVersionRuntime.PreflightStatus

    def _capture(fn):
        layer = MagicMock(group_send=AsyncMock())
        with (
            patch(
                "simulate.utils.websocket_notifications.get_channel_layer",
                return_value=layer,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            fn()
        return _group_calls(layer)

    pass_version, pass_runtime = _make_agent_runtime(organization, workspace)
    pass_calls = _capture(
        lambda: harness_agent_versions._write_preflight_pass(
            pass_runtime, report={"checks": []}
        )
    )
    assert len(pass_calls) == 1
    assert pass_calls[0][0] == expected_group
    assert pass_calls[0][1]["data"]["resource"] == "versioning"
    assert pass_calls[0][1]["data"]["agent_definition_id"] == str(
        pass_version.agent_definition_id
    )
    assert pass_calls[0][1]["data"]["agent_version_id"] == str(pass_version.id)
    assert pass_calls[0][1]["data"]["state"] == status_enum.PASSED

    preflight_version, _ = _make_agent_runtime(organization, workspace)
    with patch.object(
        harness_agent_versions, "_run_preflight", return_value=(False, {"checks": []})
    ):
        preflight_calls = _capture(
            lambda: harness_agent_versions.preflight_agent_version(
                preflight_version, activate=False
            )
        )
    assert len(preflight_calls) == 1
    assert preflight_calls[0][0] == expected_group
    assert preflight_calls[0][1]["data"]["resource"] == "versioning"
    assert preflight_calls[0][1]["data"]["agent_version_id"] == str(
        preflight_version.id
    )
    assert preflight_calls[0][1]["data"]["state"] == status_enum.FAILED

    fail_version, _ = _make_agent_runtime(organization, workspace)
    fail_calls = _capture(
        lambda: agent_version_steps.fail(
            fail_version.id, code="x", message="m", retryable=True
        )
    )
    assert len(fail_calls) == 1
    assert fail_calls[0][0] == expected_group
    assert fail_calls[0][1]["data"]["agent_version_id"] == str(fail_version.id)
    assert fail_calls[0][1]["data"]["state"] == status_enum.FAILED

    monkeypatch.setattr(settings, "HARNESS_AGENT_READING_ENABLED", True)
    older_version, older_runtime = _make_agent_runtime(
        organization,
        workspace,
        version_number=1,
        agent_payload={"definition_owner": harness_agent_versions.CONNECTED_OWNER},
    )
    newer_version, _ = _make_agent_runtime(
        organization,
        workspace,
        definition=older_runtime.agent_definition,
        version_number=2,
        agent_payload={"definition_owner": harness_agent_versions.CONNECTED_OWNER},
    )
    supersede_calls = _capture(lambda: agent_version_steps.supersede(newer_version.id))
    assert len(supersede_calls) == 1
    assert supersede_calls[0][0] == expected_group
    assert supersede_calls[0][1]["data"]["agent_version_id"] == str(older_version.id)
    assert supersede_calls[0][1]["data"]["state"] == status_enum.DISCARDED

    reading_version, _ = _make_agent_runtime(
        organization,
        workspace,
        preflight_status=status_enum.PASSED,
        preflight_report={
            ready_agent_reading.NOTE: {"state": "pending", "attempt": "a1"}
        },
    )
    reading_calls = _capture(
        lambda: ready_agent_reading.finish_ready_agent_reading(
            str(reading_version.id), "a1", failed=False
        )
    )
    assert len(reading_calls) == 1
    assert reading_calls[0][0] == expected_group
    assert reading_calls[0][1]["data"]["resource"] == "versioning"
    assert reading_calls[0][1]["data"]["agent_version_id"] == str(reading_version.id)
    assert reading_calls[0][1]["data"]["stage"] == "complete"


def test_error_localizer_terminal_status_publishes_for_simulate_only(
    organization, workspace, django_capture_on_commit_callbacks
):
    call_id = str(uuid4())
    expected_group = environment_updates_group(organization.id, workspace.id)
    sim_completed = ErrorLocalizerTask.no_workspace_objects.create(
        source=ErrorLocalizerSource.SIMULATE,
        source_id=uuid4(),
        status=ErrorLocalizerStatus.RUNNING,
        organization=organization,
        workspace=workspace,
        metadata={"call_execution_id": call_id},
    )
    sim_failed = ErrorLocalizerTask.no_workspace_objects.create(
        source=ErrorLocalizerSource.SIMULATE,
        source_id=uuid4(),
        status=ErrorLocalizerStatus.RUNNING,
        organization=organization,
        workspace=workspace,
        metadata={"call_execution_id": call_id},
    )
    sim_skipped = ErrorLocalizerTask.no_workspace_objects.create(
        source=ErrorLocalizerSource.SIMULATE,
        source_id=uuid4(),
        status=ErrorLocalizerStatus.RUNNING,
        organization=organization,
        workspace=workspace,
        metadata={"call_execution_id": call_id},
    )
    dataset_task = ErrorLocalizerTask.no_workspace_objects.create(
        source=ErrorLocalizerSource.DATASET,
        source_id=uuid4(),
        status=ErrorLocalizerStatus.RUNNING,
        organization=organization,
        workspace=workspace,
        metadata={"call_execution_id": call_id},
    )
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        sim_completed.mark_as_completed({"segments": []}, "conversation")
        sim_failed.mark_as_failed("failed")
        sim_skipped.mark_as_skipped("skipped")
        dataset_task.mark_as_completed({"segments": []}, "conversation")

    calls = _group_calls(layer)
    assert len(calls) == 3
    assert all(group == expected_group for group, _ in calls)
    assert all(payload["data"]["resource"] == "simulation_run" for _, payload in calls)
    assert all(payload["data"]["call_execution_id"] == call_id for _, payload in calls)
    assert [payload["data"]["state"] for _, payload in calls] == [
        ErrorLocalizerStatus.COMPLETED,
        ErrorLocalizerStatus.FAILED,
        ErrorLocalizerStatus.SKIPPED,
    ]


@pytest.mark.django_db(transaction=True)
def test_update_call_status_publishes_running_and_evaluating_transitions(
    organization, workspace
):
    run_test = RunTest.no_workspace_objects.create(
        name=f"Call Status RunTest {uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.no_workspace_objects.create(
        name=f"Call Status Scenario {uuid4().hex[:8]}",
        source="test",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.PENDING,
    )
    first_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.PENDING,
    )
    second_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.PENDING,
    )
    layer = MagicMock(group_send=AsyncMock())

    async def _run_status_update(call: CallExecution, status: str) -> None:
        await ActivityEnvironment().run(
            update_call_status,
            UpdateCallStatusInput(
                call_id=str(call.id),
                status=status,
                test_execution_id=str(execution.id),
            ),
        )

    with patch(
        "simulate.utils.websocket_notifications.get_channel_layer",
        return_value=layer,
    ):
        async_to_sync(_run_status_update)(first_call, CallExecution.CallStatus.ONGOING)
        async_to_sync(_run_status_update)(second_call, CallExecution.CallStatus.ONGOING)
        async_to_sync(_run_status_update)(
            first_call, CallExecution.CallStatus.ANALYZING
        )
        async_to_sync(_run_status_update)(
            second_call, CallExecution.CallStatus.ANALYZING
        )
        async_to_sync(_run_status_update)(
            second_call, CallExecution.CallStatus.ANALYZING
        )

    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.EVALUATING
    calls = _group_calls(layer)
    expected_group = environment_updates_group(organization.id, workspace.id)
    assert len(calls) == 2
    assert all(group == expected_group for group, _ in calls)
    assert all(
        payload["data"]["resource"] == EnvironmentUpdateResource.SIMULATION_RUN
        for _, payload in calls
    )
    assert all(
        payload["data"]["run_test_id"] == str(run_test.id) for _, payload in calls
    )
    assert all(
        payload["data"]["test_execution_id"] == str(execution.id)
        for _, payload in calls
    )
    assert [payload["data"]["state"] for _, payload in calls] == [
        TestExecution.ExecutionStatus.RUNNING,
        TestExecution.ExecutionStatus.EVALUATING,
    ]


def test_record_activation_non_moving_outcome_publishes_versioning_after_commit(
    organization, workspace, django_capture_on_commit_callbacks
):
    preflight_status = HarnessAgentVersionRuntime.PreflightStatus.PASSED
    version, runtime = _make_agent_runtime(
        organization, workspace, preflight_status=preflight_status
    )
    environment_id = str(uuid4())
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with pytest.raises(_ForcedRollbackError):
            with transaction.atomic():
                harness_agent_versions._record_activation(
                    version.id, {environment_id: "environment_busy"}
                )
                raise _ForcedRollbackError("rollback")

    assert _group_calls(layer) == []

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        harness_agent_versions._record_activation(
            version.id, {environment_id: "environment_busy"}
        )
        assert _group_calls(layer) == []

    runtime.refresh_from_db()
    assert runtime.preflight_report == {
        "activation": [
            {"environment_id": environment_id, "outcome": "environment_busy"}
        ]
    }
    calls = _group_calls(layer)
    assert len(calls) == 1
    group_name, payload = calls[0]
    assert group_name == environment_updates_group(organization.id, workspace.id)
    assert payload["type"] == "environment_update"
    assert payload["data"]["resource"] == EnvironmentUpdateResource.VERSIONING
    assert payload["data"]["agent_definition_id"] == str(version.agent_definition_id)
    assert payload["data"]["agent_version_id"] == str(version.id)
    assert payload["data"]["state"] == preflight_status


def test_an_asks_updates_name_the_run_it_was_asked_on(
    organization, workspace, django_capture_on_commit_callbacks
):
    # The run's list of asks takes only the updates that name its run.
    run_id = str(uuid4())
    selection = FrozenSelection(
        kind=SelectionKind.RUNS,
        call_ids=(str(uuid4()),),
        description={"kind": "runs", "run_ids": [run_id], "note": ""},
        agent_definition_id=str(uuid4()),
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        ask = SimulateAsk.objects.create(
            organization=organization,
            workspace=workspace,
            selection=selection.as_json(),
            questions=[],
            shown={},
        )
        ask_engine._stop_ask(ask.id, ask_engine.STOPPED_BY_PERSON)

    sent = [payload["data"] for _, payload in _group_calls(layer)]
    assert [
        (one["resource"], one["ask_id"], one["state"], one.get("test_execution_id"))
        for one in sent
    ] == [
        (EnvironmentUpdateResource.RUN_ASK, str(ask.id), "running", run_id),
        (EnvironmentUpdateResource.RUN_ASK, str(ask.id), "stopped", run_id),
    ]


def test_harness_job_soft_delete_publishes_ws_update_on_commit(
    organization, workspace, django_capture_on_commit_callbacks
):
    from simulate.services.hosted_harness import _soft_delete

    job = _make_job(
        organization,
        workspace,
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
    )
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with pytest.raises(_ForcedRollbackError):
            with transaction.atomic():
                _soft_delete(job)
                raise _ForcedRollbackError("rollback")

    assert _group_calls(layer) == []

    job.refresh_from_db()
    assert job.deleted is False

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with transaction.atomic():
            _soft_delete(job)

    calls = _group_calls(layer)
    assert len(calls) == 1
    group_name, payload = calls[0]
    assert group_name == environment_updates_group(organization.id, workspace.id)
    assert payload["type"] == "environment_update"
    assert payload["data"]["resource"] == EnvironmentUpdateResource.HARNESS_JOB
    assert payload["data"]["job_id"] == str(job.id)
    assert payload["data"]["environment_id"] == str(job.id)
    assert payload["data"]["state"] == HostedHarnessJob.State.COMPLETED
    assert payload["data"]["stage"] == "completed"


def _events_from(save: Callable[[], None], capture_on_commit) -> list[dict]:
    layer = MagicMock(group_send=AsyncMock())
    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        capture_on_commit(execute=True),
    ):
        save()
    return [payload["data"] for _, payload in _group_calls(layer)]


def _saved_events(job, capture_on_commit) -> list[dict]:
    def save() -> None:
        job.state = HostedHarnessJob.State.RUNNING
        job.save(update_fields=["state", "updated_at"])

    return _events_from(save, capture_on_commit)


@pytest.mark.parametrize("link", ["version", "metadata", "run_test"])
def test_environment_event_names_the_agent_it_tests(
    link, organization, workspace, django_capture_on_commit_callbacks
):
    version, _ = _make_agent_runtime(
        organization,
        workspace,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
    )
    agent_id = version.agent_definition_id
    job = _make_job(organization, workspace)
    if link == "version":
        job.agent_version = version
    elif link == "metadata":
        job.payload = {"metadata": {"build_agent_version_id": str(version.id)}}
    else:
        job.run_test = RunTest.no_workspace_objects.create(
            name=f"RunTest {uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            agent_definition_id=agent_id,
        )
    job.save()

    [event] = _saved_events(job, django_capture_on_commit_callbacks)

    assert event["resource"] == EnvironmentUpdateResource.HARNESS_JOB
    assert event["agent_definition_id"] == str(agent_id)


def _save_event_row(resource: EnvironmentUpdateResource, job: HostedHarnessJob) -> None:
    scope = {"organization": job.organization, "workspace": job.workspace}
    match resource:
        case EnvironmentUpdateResource.HARNESS_JOB:
            job.save(update_fields=["state", "updated_at"])
        case EnvironmentUpdateResource.SOURCE_REVIEW:
            HarnessSourceReview.objects.create(
                **scope,
                owner=job,
                owner_kind=HarnessSourceReview.Owner.ENVIRONMENT,
                state=HarnessSourceReview.State.READING,
                basis={"version": 1},
                expires_at=timezone.now() + timedelta(hours=1),
            )
        case EnvironmentUpdateResource.VERSIONING:
            HarnessNudge.no_workspace_objects.create(
                **scope, job=job, target=HarnessNudge.Target.SUITE
            )
        case EnvironmentUpdateResource.BENCHMARK_IMPORT:
            HarnessBenchmarkImport.no_workspace_objects.create(
                **scope,
                environment_job=job,
                benchmark_id="sample-benchmark",
                upstream_revision="v1.0.0",
                release_id="sample-benchmark@v1.0.0",
                name="Sample benchmark",
            )


@pytest.mark.parametrize(
    "resource",
    [
        EnvironmentUpdateResource.HARNESS_JOB,
        EnvironmentUpdateResource.SOURCE_REVIEW,
        EnvironmentUpdateResource.VERSIONING,
        EnvironmentUpdateResource.BENCHMARK_IMPORT,
    ],
)
def test_every_environment_resource_names_the_agent_it_tests(
    resource, organization, workspace, django_capture_on_commit_callbacks
):
    version, _ = _make_agent_runtime(
        organization,
        workspace,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
    )
    job = _make_job(organization, workspace)
    job.agent_version = version
    job.save()

    [event] = _events_from(
        partial(_save_event_row, resource, job), django_capture_on_commit_callbacks
    )

    assert event["resource"] == resource
    assert event["environment_id"] == str(job.id)
    assert event["agent_definition_id"] == str(version.agent_definition_id)


def test_deleted_environment_event_still_names_its_agent(
    organization, workspace, django_capture_on_commit_callbacks
):
    from simulate.services.hosted_harness import _soft_delete

    version, _ = _make_agent_runtime(
        organization,
        workspace,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
    )
    run_test = RunTest.no_workspace_objects.create(
        name=f"RunTest {uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        agent_definition_id=version.agent_definition_id,
    )
    job = _make_job(
        organization,
        workspace,
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
        run_test=run_test,
    )
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        _soft_delete(job)

    assert RunTest.all_objects.get(pk=run_test.pk).deleted is True
    [(_, payload)] = _group_calls(layer)
    assert payload["data"]["agent_definition_id"] == str(version.agent_definition_id)


def test_environment_event_is_sent_when_its_agent_cannot_be_read(
    organization, workspace, django_capture_on_commit_callbacks
):
    job = _make_job(organization, workspace)

    with patch(
        "simulate.utils.websocket_notifications.environment_agent_id",
        side_effect=RuntimeError("database down"),
    ) as lookup:
        [event] = _saved_events(job, django_capture_on_commit_callbacks)

    lookup.assert_called_once()
    assert event["environment_id"] == str(job.id)
    assert "agent_definition_id" not in event


def test_run_event_does_not_look_its_agent_up(
    organization, workspace, django_capture_on_commit_callbacks
):
    environment = _make_job(organization, workspace)
    run = _make_job(organization, workspace, environment=environment)

    with patch("simulate.utils.websocket_notifications.environment_agent_id") as lookup:
        [event] = _saved_events(run, django_capture_on_commit_callbacks)

    lookup.assert_not_called()
    assert event["environment_id"] == str(environment.id)
