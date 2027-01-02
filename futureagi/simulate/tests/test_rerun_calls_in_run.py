"""Re-running chosen calls of a finished harness Run inside that same Run.

Each test starts from a Run whose two calls both finished and were graded, then
re-runs one of them through ``POST /simulate/test-executions/{id}/rerun-calls/``.
"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import pytest
from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from accounts.models import User, Workspace
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessJob,
    TestExecution,
)
from simulate.serializers.hosted_harness import HarnessResultReceiptSerializer
from simulate.services.hosted_harness import (
    AttemptCapability,
    HostedHarnessError,
    canonical_digest,
    create_hosted_job,
    create_selected_harness_run,
    provision_scenarios,
    record_cleanup,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.hosted_harness_ingestion import ingest_result_receipt
from simulate.tests.test_harness_provider import _v1_payload

BASE_URL = "https://harness.example.test"
CALL = {
    "started_at": "2026-11-04T09:00:00.000Z",
    "ended_at": "2026-11-04T09:00:15.000Z",
    "duration_ms": 15000,
    "turns": 4,
    "transcript_artifact": None,
    "recording_artifacts": [],
}


def _persona(key):
    return {
        "scenario_key": key,
        "name": key,
        "role": "customer",
        "situation": f"{key} situation",
        "outcome": f"{key} outcome",
        "persona": {"name": key},
    }


def _finish(attempt, terminal_stage, provider_ref):
    attempt.provider_ref = provider_ref
    attempt.terminal_stage = terminal_stage
    attempt.terminal_event_received = True
    attempt.save(
        update_fields=[
            "provider_ref",
            "terminal_stage",
            "terminal_event_received",
            "updated_at",
        ]
    )
    return record_cleanup(attempt.id, provider_ref=provider_ref, verified_absent=True)


def _finished_run(
    user: User, workspace: Workspace, settings: Any
) -> tuple[HostedHarnessJob, AttemptCapability]:
    """A Run of two calls, both finished and graded, its first attempt cleaned up."""
    settings.HARNESS_PUBLIC_BASE_URL = BASE_URL
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=2),
        idempotency_key="environment",
        workspace=workspace,
    )
    authoring = register_attempt(environment.id, endpoint_base_url=BASE_URL).attempt
    provision_scenarios(
        authoring,
        {
            "operation": "provision",
            "name": "Re-run suite",
            "modality": "text",
            "personas": [_persona("scenario-a"), _persona("scenario-b")],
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
        scenario_keys=["scenario-a", "scenario-b"],
        trials=1,
        idempotency_key="run",
    )
    capability = register_attempt(run.id, endpoint_base_url=BASE_URL)
    for call in CallExecution.no_workspace_objects.filter(
        test_execution_id=run.test_execution_id
    ):
        call.status = CallExecution.CallStatus.COMPLETED
        call.completed_at = timezone.now()
        call.call_metadata = {**(call.call_metadata or {}), "eval_completed": True}
        call.save(update_fields=["status", "completed_at", "call_metadata"])
    _finish(capability.attempt, "completed", "sandbox-1")
    TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.COMPLETED
    )
    run.refresh_from_db()
    return run, capability


@pytest.fixture
def finished_run_capability(
    user: User, workspace: Workspace, settings: Any
) -> tuple[HostedHarnessJob, AttemptCapability]:
    return _finished_run(user, workspace, settings)


@pytest.fixture
def finished_run(user: User, workspace: Workspace, settings: Any) -> HostedHarnessJob:
    run, _ = _finished_run(user, workspace, settings)
    return run


@pytest.fixture
def calls(finished_run):
    chosen, other = CallExecution.no_workspace_objects.filter(
        test_execution_id=finished_run.test_execution_id
    ).order_by("call_metadata__harness_scenario_key")
    return chosen, other


@pytest.fixture
def workflow():
    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ) as running,
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
    ):
        yield running, start


def _rerun(auth_client, run, call):
    return auth_client.post(
        f"/simulate/test-executions/{run.test_execution_id}/rerun-calls/",
        {"rerun_type": "call_and_eval", "call_execution_ids": [str(call.id)]},
        format="json",
    )


def _receipt(
    attempt: HostedHarnessAttempt, key: str, scenario_id: object
) -> dict[str, Any]:
    body = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.pk),
        "attempt_number": attempt.attempt_number,
        "scenario_key": key,
        "scenario_id": str(scenario_id),
        "scenario_attempt": 1,
        "world_index": 0,
        "status": "passed",
        "sub_goals": [],
        "evaluations": [],
        "call": CALL.copy(),
        "failure": None,
    }
    return {**body, "digest": canonical_digest(body)}


@contextmanager
def _receipt_closes_on_rerun(
    job: HostedHarnessJob, call: CallExecution
) -> Iterator[None]:
    attempt = job.attempts.get()
    allocation = job.scenario_executions.select_related("source_scenario").get(
        call_execution=call
    )
    body = _receipt(
        attempt, allocation.execution_key, allocation.source_scenario.scenario_id
    )
    serializer = HarnessResultReceiptSerializer(data=body)
    serializer.is_valid(raise_exception=True)

    def deliver():
        return ingest_result_receipt(
            attempt, serializer.validated_data, digest_body=body
        )

    # The control accepts the same receipt without changing which calls can resume.
    with transaction.atomic():
        with TestCase.captureOnCommitCallbacks() as callbacks:
            receipt, created = deliver()
        assert created and receipt.execution_id == allocation.pk
        assert callbacks
        transaction.set_rollback(True)

    yield

    def saved_state():
        calls = CallExecution.no_workspace_objects.filter(
            test_execution_id=job.test_execution_id
        )
        return (
            HostedHarnessJob.no_workspace_objects.values().get(pk=job.pk),
            TestExecution.no_workspace_objects.values().get(pk=job.test_execution_id),
            list(calls.order_by("pk").values()),
            list(job.result_receipts.order_by("pk").values()),
        )

    before = saved_state()
    with transaction.atomic():
        with (
            TestCase.captureOnCommitCallbacks() as callbacks,
            pytest.raises(HostedHarnessError) as refused,
        ):
            deliver()
        assert refused.value.status_code == 409
        assert refused.value.code == "attempt_superseded"
        assert not callbacks
    assert saved_state() == before


def _status(model, obj):
    return model.no_workspace_objects.values_list("status", flat=True).get(id=obj.id)


@pytest.mark.django_db
def test_rerun_attempt_keeps_its_full_infrastructure_retry_budget(
    auth_client, finished_run, calls, workflow
):
    chosen, other = calls

    with _receipt_closes_on_rerun(finished_run, chosen):
        response = _rerun(auth_client, finished_run, chosen)
        assert response.status_code == 202, response.content

    assert _status(CallExecution, chosen) == CallExecution.CallStatus.PENDING
    assert _status(CallExecution, other) == CallExecution.CallStatus.COMPLETED
    rerun_attempt = register_attempt(
        finished_run.id, endpoint_base_url=BASE_URL
    ).attempt
    assert rerun_attempt.attempt_number == 2
    # A first transient sandbox loss in the re-run gets a fresh attempt, the same
    # budget a new Run's first attempt has.
    gateway = HostedHarnessGateway.__new__(HostedHarnessGateway)
    assert gateway._should_retry(rerun_attempt, "infrastructure")


@pytest.mark.django_db
def test_a_rerun_records_that_the_hosted_harness_records_the_run(
    auth_client, finished_run, calls, workflow
):
    # A run started before runs recorded who records their results, so the
    # rerun's own write is what records it.
    chosen, _ = calls
    execution_id = finished_run.test_execution_id
    metadata = dict(
        TestExecution.no_workspace_objects.get(id=execution_id).execution_metadata
    )
    metadata.pop("result_sink", None)
    TestExecution.no_workspace_objects.filter(id=execution_id).update(
        execution_metadata=metadata
    )

    response = _rerun(auth_client, finished_run, chosen)

    assert response.status_code == 202, response.content
    execution = TestExecution.no_workspace_objects.get(id=execution_id)
    assert execution.execution_metadata["result_sink"] == "hosted_harness"


@pytest.mark.django_db
def test_rerun_is_refused_while_the_previous_workflow_is_still_exiting(
    auth_client, finished_run, calls, workflow
):
    running, start = workflow
    running.return_value = True
    chosen, _ = calls

    response = _rerun(auth_client, finished_run, chosen)

    assert response.status_code == 409, response.content
    assert response.json()["error"] == "rerun_in_progress"
    start.assert_not_called()
    assert _status(CallExecution, chosen) == CallExecution.CallStatus.COMPLETED
    finished_run.refresh_from_db()
    assert finished_run.state == HostedHarnessJob.State.COMPLETED
    assert finished_run.credentials_revoked_through == 0


@pytest.mark.django_db
def test_cancelled_rerun_settles_the_run_from_its_calls(
    auth_client, finished_run, calls, workflow, django_capture_on_commit_callbacks
):
    chosen, other = calls
    assert _rerun(auth_client, finished_run, chosen).status_code == 202
    rerun_attempt = register_attempt(
        finished_run.id, endpoint_base_url=BASE_URL
    ).attempt

    with django_capture_on_commit_callbacks(execute=True):
        _finish(rerun_attempt, "canceled", "sandbox-2")

    assert _status(CallExecution, chosen) == CallExecution.CallStatus.CANCELLED
    assert _status(CallExecution, other) == CallExecution.CallStatus.COMPLETED
    assert (
        _status(TestExecution, finished_run.test_execution)
        == TestExecution.ExecutionStatus.COMPLETED
    )


# Queries under asyncio.run() use their own connection, which sees only committed rows.
@pytest.mark.django_db(transaction=True)
def test_launch_failure_before_a_new_attempt_fails_the_chosen_call_with_its_reason(
    auth_client, finished_run, calls, workflow, monkeypatch
):
    from simulate.temporal.activities import hosted_harness_gateway as activities
    from simulate.temporal.types.hosted_harness_gateway import (
        HostedHarnessLaunchFailureInput,
    )

    async def _inline(fn, /, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(activities, "_run_db", _inline)
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    chosen, other = calls
    with _receipt_closes_on_rerun(finished_run, chosen):
        assert _rerun(auth_client, finished_run, chosen).status_code == 202
        recovery = asyncio.run(
            activities.record_hosted_harness_launch_failure(
                HostedHarnessLaunchFailureInput(job_id=str(finished_run.id))
            )
        )

    # The earlier attempt finished and was cleaned up; it is not resumed.
    assert recovery.attempt_id is None
    finished_run.refresh_from_db()
    assert finished_run.state == HostedHarnessJob.State.FAILED
    assert finished_run.failure["code"] == "hosted_launch_failed"
    assert finished_run.credentials_revoked_through == 1
    assert finished_run.current_attempt_number == 1
    chosen.refresh_from_db()
    assert chosen.status == CallExecution.CallStatus.FAILED
    assert (
        chosen.error_message
        == finished_run.failure["message"]
        == (
            "The hosted run could not launch after its bounded retries; no call was attempted."
        )
    )
    assert chosen.ended_reason == (
        "Stopped — an issue occurred while running this. Run it again; "
        "it doesn't count against the agent."
    )
    assert _status(CallExecution, other) == CallExecution.CallStatus.COMPLETED
    assert (
        _status(TestExecution, finished_run.test_execution)
        == TestExecution.ExecutionStatus.COMPLETED
    )


@pytest.mark.django_db
def test_unschedulable_rerun_fails_only_the_chosen_call(
    auth_client, finished_run, calls, workflow, django_capture_on_commit_callbacks
):
    _, start = workflow
    start.side_effect = RuntimeError("temporal unavailable")
    chosen, other = calls

    with (
        _receipt_closes_on_rerun(finished_run, chosen),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = _rerun(auth_client, finished_run, chosen)

    assert response.status_code == 503, response.content
    assert response.json()["error"] == "scheduler_unavailable"
    finished_run.refresh_from_db()
    assert finished_run.credentials_revoked_through == 1
    assert finished_run.current_attempt_number == 1
    chosen.refresh_from_db()
    assert chosen.status == CallExecution.CallStatus.FAILED
    assert chosen.ended_reason
    assert _status(CallExecution, other) == CallExecution.CallStatus.COMPLETED
    assert (
        _status(TestExecution, finished_run.test_execution)
        == TestExecution.ExecutionStatus.COMPLETED
    )


@pytest.mark.django_db
def test_running_the_saved_suite_again_returns_the_new_run_to_poll(
    auth_client, finished_run, workflow
):
    from simulate.views.run_test import _latest_repository_harness_execution

    _, start = workflow
    previous = _latest_repository_harness_execution(finished_run.run_test)
    executions = TestExecution.no_workspace_objects.filter(
        run_test_id=finished_run.run_test_id
    )
    before_ids = set(executions.values_list("id", flat=True))
    previous_status = _status(TestExecution, previous)
    previous_calls = list(
        CallExecution.no_workspace_objects.filter(test_execution_id=previous.id)
        .order_by("id")
        .values_list("id", "status", "call_metadata")
    )

    with (
        patch("simulate.views.run_test._voice_sim_gate_response", return_value=None),
        patch("simulate.views.run_test.check_scenarios_incomplete", return_value=None),
    ):
        response = auth_client.post(
            f"/simulate/run-tests/{finished_run.run_test_id}/execute/",
            {"scenario_ids": [str(value) for value in previous.scenario_ids]},
            format="json",
        )

    assert response.status_code == 200, response.content
    [queued_id] = set(executions.values_list("id", flat=True)) - before_ids
    assert response.json()["execution_id"] == str(queued_id)
    assert response.json()["execution_id"] != str(previous.id)
    assert (
        TestExecution.no_workspace_objects.get(id=queued_id).status
        == TestExecution.ExecutionStatus.PENDING
    )
    start.assert_called_once()
    assert _status(TestExecution, previous) == previous_status
    assert (
        list(
            CallExecution.no_workspace_objects.filter(test_execution_id=previous.id)
            .order_by("id")
            .values_list("id", "status", "call_metadata")
        )
        == previous_calls
    )


@pytest.mark.django_db
def test_a_rerun_does_not_inherit_a_place_the_old_attempt_lapsed_with(
    auth_client, finished_run, calls, workflow
):
    from datetime import timedelta

    from simulate.models import SandboxSlot
    from simulate.services import sandbox_admission

    two_days_ago = timezone.now() - timedelta(days=2)
    lapsed = SandboxSlot.no_workspace_objects.create(
        organization_id=finished_run.organization_id,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(finished_run.id),
        state=SandboxSlot.State.RELEASED,
        release_reason="lease_expired",
        provider_ref="",
        enqueued_at=two_days_ago,
        max_wait_alerted_at=two_days_ago,
        released_at=two_days_ago,
    )
    assert sandbox_admission._carried_wait(str(finished_run.id)) == (
        two_days_ago,
        two_days_ago,
    )
    chosen, _ = calls

    assert _rerun(auth_client, finished_run, chosen).status_code == 202

    lapsed.refresh_from_db()
    assert lapsed.release_reason != "lease_expired"
    assert sandbox_admission._carried_wait(str(finished_run.id)) == (None, None)
