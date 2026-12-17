"""Tests for build retry launch fencing and post-cleanup scenario_started ingestion."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import (
    CallExecution,
    HostedHarnessExecution,
    HostedHarnessJob,
)
from simulate.services.harness_build_retry import (
    resume_parked_build,
    retry_failed_build,
)
from simulate.services.harness_design_review import APPROVED, REVIEW_KEY
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    check_launch_cycle,
    create_hosted_job,
    launch_cycle,
    register_attempt,
)
from simulate.services.hosted_harness_ingestion import ingest_event_batch
from simulate.tests.test_cancelled_call_journey import (  # noqa: F401 - fixture
    running_run as running_run,
)
from simulate.tests.test_harness_provider import _v1_payload

BASE_URL = "https://platform.example"
AUTHORING = "simulate.services.harness_usage.require_harness_authoring"
START = "simulate.temporal.client.start_hosted_harness_gateway_workflow"
WORKFLOW_RUNNING = "simulate.temporal.client.hosted_harness_gateway_workflow_running"


def _stopped_build(
    user,
    workspace,
    *,
    state: str = HostedHarnessJob.State.FAILED,
    current_attempt_number: int = 0,
    max_infrastructure_attempts: int = 3,
) -> HostedHarnessJob:
    payload = _v1_payload(scenario_count=2)
    payload["retry"]["max_infrastructure_attempts"] = max_infrastructure_attempts
    job, _ = create_hosted_job(
        user.organization,
        payload,
        idempotency_key=uuid.uuid4().hex,
        workspace=workspace,
        state=state,
    )
    now = timezone.now()
    job.current_stage = "failed"
    job.current_attempt_number = current_attempt_number
    job.failure = {"code": "sandbox_launch_failed", "message": "launch failed"}
    job.terminal_at = now
    job.payload["metadata"][REVIEW_KEY] = {"status": APPROVED}
    job.save()
    return job


def _signed_scenario_started(attempt, scenario_key: str, *, sequence: int = 1) -> dict:
    payload = {"scenario_key": scenario_key, "world_index": 0, "scenario_attempt": 1}
    return {
        "event_id": uuid.uuid4().hex,
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "sequence": sequence,
        "stage": "running",
        "type": "scenario_started",
        "payload": payload,
        "digest": canonical_digest(payload),
        "emitted_at": timezone.now().isoformat(),
    }


@pytest.mark.django_db
class TestBuildRetryLaunchFence:
    def test_retry_of_failed_build_without_attempts_advances_fence_and_keeps_budget(
        self, user, workspace
    ):
        job = _stopped_build(
            user,
            workspace,
            current_attempt_number=0,
            max_infrastructure_attempts=4,
        )
        old_cycle = launch_cycle(job)
        old_budget = job.payload["retry"]["max_infrastructure_attempts"]

        with (
            patch(AUTHORING),
            patch(WORKFLOW_RUNNING, return_value=False),
            patch(START) as start,
        ):
            retried, _point = retry_failed_build(job, user=user, base_url=BASE_URL)

        start.assert_called_once()
        assert start.call_args.args[2] == old_budget
        retried.refresh_from_db()
        assert launch_cycle(retried) == old_cycle + 1
        assert retried.payload["metadata"]["attempt_cycle_start"] == 1
        assert retried.payload["retry"]["max_infrastructure_attempts"] == old_budget

        with pytest.raises(HostedHarnessError) as exc_info:
            check_launch_cycle(retried, old_cycle)
        assert exc_info.value.code == "launch_cycle_superseded"
        assert exc_info.value.status_code == 409

        with pytest.raises(HostedHarnessError) as reg_exc:
            register_attempt(
                retried.id,
                endpoint_base_url=BASE_URL,
                expected_cycle=old_cycle,
            )
        assert reg_exc.value.code == "launch_cycle_superseded"
        assert retried.attempts.count() == 0

    def test_retry_of_failed_build_after_attempt_advances_fence_and_keeps_budget(
        self, user, workspace
    ):
        job = _stopped_build(
            user,
            workspace,
            state=HostedHarnessJob.State.QUEUED,
            current_attempt_number=0,
            max_infrastructure_attempts=3,
        )
        capability = register_attempt(job.id, endpoint_base_url=BASE_URL)
        capability.attempt.cleanup_verified_at = timezone.now()
        capability.attempt.save(update_fields=["cleanup_verified_at", "updated_at"])
        job.refresh_from_db()
        job.state = HostedHarnessJob.State.FAILED
        job.current_stage = "failed"
        job.failure = {"code": "sandbox_launch_failed", "message": "launch failed"}
        job.terminal_at = timezone.now()
        job.save(
            update_fields=[
                "state",
                "current_stage",
                "failure",
                "terminal_at",
                "updated_at",
            ]
        )
        old_cycle = launch_cycle(job)

        with (
            patch(AUTHORING),
            patch(WORKFLOW_RUNNING, return_value=False),
            patch(START) as start,
        ):
            retried, _point = retry_failed_build(job, user=user, base_url=BASE_URL)

        start.assert_called_once()
        assert start.call_args.args[2] == 3
        retried.refresh_from_db()
        assert launch_cycle(retried) == old_cycle + 1
        assert retried.payload["metadata"]["attempt_cycle_start"] == 2
        assert retried.payload["retry"]["max_infrastructure_attempts"] == 3

        with pytest.raises(HostedHarnessError) as reg_exc:
            register_attempt(
                retried.id,
                endpoint_base_url=BASE_URL,
                expected_cycle=old_cycle,
            )
        assert reg_exc.value.code == "launch_cycle_superseded"
        assert retried.attempts.count() == 1

    def test_resume_parked_build_advances_launch_fence(self, user, workspace):
        job = _stopped_build(
            user,
            workspace,
            state=HostedHarnessJob.State.PARKED,
            current_attempt_number=0,
            max_infrastructure_attempts=3,
        )
        job.payload["metadata"]["build_parked"] = {
            "attempt_number": 0,
            "question_id": "q-1",
        }
        job.save(update_fields=["payload", "updated_at"])
        old_cycle = launch_cycle(job)

        with patch(WORKFLOW_RUNNING, return_value=False), patch(START) as start:
            resumed = resume_parked_build(job, base_url=BASE_URL)

        start.assert_called_once()
        resumed.refresh_from_db()
        assert launch_cycle(resumed) == old_cycle + 1
        assert resumed.payload["metadata"]["attempt_cycle_start"] == 1
        assert resumed.payload["retry"]["max_infrastructure_attempts"] == 3

        with pytest.raises(HostedHarnessError) as exc_info:
            check_launch_cycle(resumed, old_cycle)
        assert exc_info.value.code == "launch_cycle_superseded"


@pytest.mark.django_db
class TestLateScenarioStartedEventAfterCleanup:
    def test_late_scenario_started_after_terminal_cleanup_does_not_reopen_call(
        self, running_run
    ):
        run, attempt = running_run
        execution = HostedHarnessExecution.no_workspace_objects.filter(job=run).first()
        assert execution is not None

        closed_at = timezone.now()
        CallExecution.objects.filter(id=execution.call_execution_id).update(
            status=CallExecution.CallStatus.FAILED,
            completed_at=closed_at,
            error_message="attempt cleaned up",
        )
        attempt.cleanup_verified_at = closed_at
        attempt.save(update_fields=["cleanup_verified_at", "updated_at"])

        result = ingest_event_batch(
            attempt, [_signed_scenario_started(attempt, execution.execution_key)]
        )
        assert result["rejected"] == []

        call = CallExecution.objects.get(id=execution.call_execution_id)
        assert call.status == CallExecution.CallStatus.FAILED
        assert call.completed_at == closed_at
        assert call.error_message == "attempt cleaned up"

    def test_scenario_started_before_cleanup_still_marks_call_ongoing(
        self, running_run
    ):
        run, attempt = running_run
        execution = HostedHarnessExecution.no_workspace_objects.filter(job=run).first()
        assert execution is not None

        result = ingest_event_batch(
            attempt, [_signed_scenario_started(attempt, execution.execution_key)]
        )
        assert result["rejected"] == []

        call = CallExecution.objects.get(id=execution.call_execution_id)
        assert call.status == CallExecution.CallStatus.ONGOING
        assert call.completed_at is None
        assert call.error_message == ""
