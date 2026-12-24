"""Tests for run-level share links and public read-only shared run reports (LV-B13, T17, T18)."""

from __future__ import annotations

import ast
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _viewer_client
from simulate.constants.live_view import (
    LiveRunStatus,
    LiveTrialState,
    LiveTrialVerdict,
)
from simulate.models import (
    CallExecution,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    RunStopRecord,
    RunTest,
    Scenarios,
    SimulationRunShareLink,
    TestExecution,
)
from simulate.serializers.live_view import (
    RunShareResponseSerializer,
    SharedRunReportResponseSerializer,
)
from simulate.services.harness_cancel import confirm_cancel
from simulate.services.hosted_harness import (
    create_hosted_job,
    create_selected_harness_run,
    provision_scenarios,
    record_cleanup,
    register_attempt,
    request_cancellation,
)
from simulate.tests.test_harness_provider import _v1_payload
from tfc.constants.roles import OrganizationRoles

BASE_URL = "https://harness.example.test"


def _persona(
    key: str, *, name: str | None = None, persona_name: str = "Caller"
) -> dict:
    return {
        "scenario_key": key,
        "name": name or key,
        "role": "customer",
        "situation": f"{key} situation",
        "outcome": f"{key} outcome",
        "persona": {"name": persona_name},
    }


def _create_hosted_run(
    *,
    user,
    workspace,
    scenario_keys: tuple[str, ...] = ("billing-refund", "cancel-sub"),
    env_name: str = "Customer Support Line",
    job_state: str = HostedHarnessJob.State.COMPLETED,
    exec_status: str = TestExecution.ExecutionStatus.COMPLETED,
    connector: str = "vapi",
    source_kind: str | None = None,
) -> HostedHarnessJob:
    payload = _v1_payload(scenario_count=len(scenario_keys))
    payload["agent"] = {**(payload.get("agent") or {}), "connector": connector}
    if source_kind == "remote":
        payload["source"] = {
            "kind": "remote",
            "url": "https://agent.example/chat",
        }
    environment, _ = create_hosted_job(
        user.organization,
        payload,
        idempotency_key=f"env-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    environment.name = env_name
    environment.save(update_fields=["name", "updated_at"])

    authoring = register_attempt(environment.id, endpoint_base_url=BASE_URL).attempt
    provision_scenarios(
        authoring,
        {
            "operation": "provision",
            "name": f"Suite-{uuid.uuid4().hex[:6]}",
            "modality": "voice",
            "personas": [
                _persona(key, name=f"Scenario {key}", persona_name=f"Persona {key}")
                for key in scenario_keys
            ],
        },
    )
    environment.refresh_from_db()
    env_payload = dict(environment.payload)
    env_payload["metadata"] = {
        **(env_payload.get("metadata") or {}),
        "authoring_object_key": "harness/environments/authored.tar.gz",
    }
    environment.payload = env_payload
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=list(scenario_keys),
        trials=1,
        idempotency_key=f"run-{uuid.uuid4().hex}",
    )
    attempt = register_attempt(run.id, endpoint_base_url=BASE_URL).attempt
    if job_state in {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }:
        attempt.provider_ref = f"sandbox-{uuid.uuid4().hex[:8]}"
        attempt.terminal_stage = (
            "canceled"
            if job_state == HostedHarnessJob.State.CANCELED
            else (
                "failed" if job_state == HostedHarnessJob.State.FAILED else "completed"
            )
        )
        attempt.terminal_event_received = True
        attempt.save(
            update_fields=[
                "provider_ref",
                "terminal_stage",
                "terminal_event_received",
                "updated_at",
            ]
        )
        record_cleanup(
            attempt.id, provider_ref=attempt.provider_ref, verified_absent=True
        )

    now = timezone.now()
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=job_state,
        current_stage=job_state,
        terminal_at=now
        if job_state
        in {
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        }
        else None,
    )
    TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
        status=exec_status,
        completed_at=now
        if exec_status
        in {
            TestExecution.ExecutionStatus.COMPLETED,
            TestExecution.ExecutionStatus.FAILED,
            TestExecution.ExecutionStatus.CANCELLED,
        }
        else None,
    )
    run.refresh_from_db()
    return run


def _attach_receipt(
    run: HostedHarnessJob,
    call: CallExecution,
    *,
    receipt_status: str = "passed",
    turns: int = 4,
    failure: dict | None = None,
) -> HostedHarnessReceipt:
    harness_exec = HostedHarnessExecution.no_workspace_objects.select_related(
        "source_scenario"
    ).get(job=run, call_execution=call)
    now = timezone.now()
    call_started = now - timedelta(seconds=30)
    body = {
        "status": receipt_status,
        "scenario_key": harness_exec.execution_key,
        "call": {
            "started_at": call_started.isoformat(),
            "ended_at": now.isoformat(),
            "duration_ms": 30000,
            "turns": turns,
            "transcript_artifact": None,
            "recording_artifacts": [],
        },
        "failure": failure,
    }
    receipt = HostedHarnessReceipt.no_workspace_objects.create(
        job=run,
        attempt=run.attempts.order_by("attempt_number").first(),
        scenario=harness_exec.source_scenario,
        execution=harness_exec,
        attempt_number=1,
        digest="sha256:" + uuid.uuid4().hex.ljust(64, "0")[:64],
        status=receipt_status,
        body=body,
    )
    call.started_at = call_started
    call.completed_at = now
    call.ended_at = now
    call.conversation_metrics_data = {
        **(call.conversation_metrics_data or {}),
        "turn_count": turns,
    }
    call.call_metadata = {
        **(call.call_metadata or {}),
        "harness_outcome_status": receipt_status,
        "hosted_harness_receipt": body,
    }
    call.save(
        update_fields=[
            "started_at",
            "completed_at",
            "ended_at",
            "conversation_metrics_data",
            "call_metadata",
            "updated_at",
        ]
    )
    return receipt


def _create_classic_execution(
    *,
    organization: Organization,
    workspace: Workspace,
    exec_status: str = TestExecution.ExecutionStatus.COMPLETED,
    name: str = "Classic Voice Run",
) -> TestExecution:
    run_test = RunTest.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
    )
    now = timezone.now()
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=exec_status,
        started_at=now - timedelta(minutes=2),
        completed_at=now
        if exec_status
        in {
            TestExecution.ExecutionStatus.COMPLETED,
            TestExecution.ExecutionStatus.FAILED,
            TestExecution.ExecutionStatus.CANCELLED,
        }
        else None,
    )
    scenario = Scenarios.no_workspace_objects.create(
        name="Refund scenario",
        organization=organization,
        workspace=workspace,
        metadata={"must_pass": True, "persona": {"name": "Returning customer"}},
    )
    CallExecution.no_workspace_objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        started_at=now - timedelta(minutes=1),
        completed_at=now,
        ended_at=now,
        conversation_metrics_data={"turn_count": 5},
        call_metadata={"harness_outcome_status": "passed"},
    )
    return execution


def _auth_client_for(
    *, organization: Organization, workspace: Workspace, email: str
) -> APIClient:
    member = User.objects.create_user(
        email=email,
        password="testpassword123",
        organization=organization,
        role=OrganizationRoles.ADMIN.value,
    )
    client = APIClient()
    client.force_authenticate(user=member)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))
    return client


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_t18_share_lifecycle_create_public_read_and_revoke(
    auth_client, api_client, user, workspace
):
    run = _create_hosted_run(
        user=user,
        workspace=workspace,
        scenario_keys=("billing-refund", "cancel-sub", "escalate-bug", "never-ran"),
        job_state=HostedHarnessJob.State.CANCELED,
        exec_status=TestExecution.ExecutionStatus.CANCELLED,
    )
    now = timezone.now()
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        cancel_requested_at=now - timedelta(seconds=20),
        cancel_confirmed_at=now - timedelta(seconds=5),
        cancel_confirmed_by=HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_ENDED,
    )

    calls = list(
        CallExecution.no_workspace_objects.filter(
            test_execution_id=run.test_execution_id
        ).order_by("created_at", "id")
    )
    passed_call, failed_call, interrupted_call, not_started_call = calls

    passed_call.status = CallExecution.CallStatus.COMPLETED
    passed_call.call_metadata = {**(passed_call.call_metadata or {}), "must_pass": True}
    passed_call.save(update_fields=["status", "call_metadata"])
    _attach_receipt(run, passed_call, receipt_status="passed", turns=6)

    failed_call.status = CallExecution.CallStatus.COMPLETED
    failed_call.call_metadata = {**(failed_call.call_metadata or {}), "must_pass": True}
    failed_call.save(update_fields=["status", "call_metadata"])
    _attach_receipt(run, failed_call, receipt_status="failed", turns=3)

    interrupted_call.status = CallExecution.CallStatus.CANCELLED
    interrupted_call.started_at = now - timedelta(seconds=18)
    interrupted_call.completed_at = now - timedelta(seconds=5)
    interrupted_call.save(update_fields=["status", "started_at", "completed_at"])

    not_started_call.status = CallExecution.CallStatus.CANCELLED
    not_started_call.started_at = None
    not_started_call.completed_at = now - timedelta(seconds=5)
    not_started_call.save(update_fields=["status", "started_at", "completed_at"])

    share_url = f"/simulate/v3/test-executions/{run.test_execution_id}/share/"

    # Before creation, GET returns 404.
    assert auth_client.get(share_url).status_code == status.HTTP_404_NOT_FOUND

    # Create with 30-day expiry.
    create_resp = auth_client.post(share_url, {"expires_in_days": 30}, format="json")
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.content
    share_body = create_resp.json()
    assert RunShareResponseSerializer(data=share_body).is_valid(), share_body
    token = share_body["token"]
    assert len(token) >= 32
    assert share_body["url"] == f"https://app.futureagi.com/shared/runs/{token}"
    assert share_body["expires_at"] is not None
    assert share_body["created_at"] is not None

    # GET returns the active share link.
    get_resp = auth_client.get(share_url)
    assert get_resp.status_code == status.HTTP_200_OK
    assert get_resp.json() == share_body

    # Public read works unauthenticated.
    public_url = f"/simulate/v3/shared-runs/{token}/"
    public_resp = api_client.get(public_url)
    assert public_resp.status_code == status.HTTP_200_OK, public_resp.content
    assert public_resp["Cache-Control"] == "no-store"
    report = public_resp.json()

    validator = SharedRunReportResponseSerializer(data=report)
    assert validator.is_valid(), validator.errors
    assert report["test_execution_id"] == str(run.test_execution_id)
    assert report["environment_name"] == "Customer Support Line"
    assert report["ordinal"] >= 1
    assert report["status"] == LiveRunStatus.STOPPED.value
    assert report["shared_at"] == share_body["created_at"]
    assert report["expires_at"] == share_body["expires_at"]
    assert len(report["stops"]) == 1
    assert report["stops"][0]["status"] == "confirmed"
    assert report["stops"][0]["confirmed_by"] == "provider_call_ended"

    counts = report["counts"]
    assert counts == {
        "total": 4,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 2,
        "passed": 1,
        "failed": 1,
        "not_scored": 0,
        "interrupted": 1,
        "not_started": 1,
    }
    assert counts["done"] == counts["passed"] + counts["failed"] + counts["not_scored"]
    assert report["critical"] == {"total": 2, "passed": 1, "failed": 1}

    trials_by_id = {row["call_execution_id"]: row for row in report["trials"]}
    assert trials_by_id[str(passed_call.id)]["state"] == LiveTrialState.DONE.value
    assert trials_by_id[str(passed_call.id)]["verdict"] == LiveTrialVerdict.PASSED.value
    assert trials_by_id[str(passed_call.id)]["turn_count"] == 6
    assert trials_by_id[str(failed_call.id)]["state"] == LiveTrialState.DONE.value
    assert trials_by_id[str(failed_call.id)]["verdict"] == LiveTrialVerdict.FAILED.value
    assert (
        trials_by_id[str(interrupted_call.id)]["state"]
        == LiveTrialState.INTERRUPTED.value
    )
    assert trials_by_id[str(interrupted_call.id)]["verdict"] is None
    assert (
        trials_by_id[str(not_started_call.id)]["state"]
        == LiveTrialState.NOT_STARTED.value
    )
    assert trials_by_id[str(not_started_call.id)]["verdict"] is None

    # Public route is strictly read-only.
    assert api_client.post(public_url, {}, format="json").status_code == (
        status.HTTP_405_METHOD_NOT_ALLOWED
    )
    assert api_client.delete(public_url).status_code == (
        status.HTTP_405_METHOD_NOT_ALLOWED
    )

    # Revoke immediately invalidates the public link.
    delete_resp = auth_client.delete(share_url)
    assert delete_resp.status_code == status.HTTP_204_NO_CONTENT
    assert api_client.get(public_url).status_code == status.HTTP_404_NOT_FOUND
    assert auth_client.get(share_url).status_code == status.HTTP_404_NOT_FOUND

    # Repeated revoke is idempotent.
    assert auth_client.delete(share_url).status_code == status.HTTP_204_NO_CONTENT


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_t17_share_payload_never_exposes_listen_url_or_secrets(
    auth_client, api_client, user, workspace
):
    run = _create_hosted_run(
        user=user,
        workspace=workspace,
        scenario_keys=("sensitive-call", "unscorable-call", "job-failure-call"),
        job_state=HostedHarnessJob.State.FAILED,
        exec_status=TestExecution.ExecutionStatus.FAILED,
    )
    # Plant secrets and listen URLs in internal DB columns, job.failure.code, and events.
    payload_with_secrets = dict(run.payload)
    payload_with_secrets["secrets"] = {"vapi_api_key": "sk-job-payload-secret"}
    run.payload = payload_with_secrets
    run.failure = {
        "domain": "infrastructure",
        "code": "sk-job-code-canary-222",
        "message": "wss://vapi.secret/job-failure-msg",
    }
    run.save(update_fields=["payload", "failure"])

    call, unscorable_call, job_failure_call = list(
        CallExecution.no_workspace_objects.filter(
            test_execution_id=run.test_execution_id
        ).order_by("created_at", "id")
    )
    call.status = CallExecution.CallStatus.COMPLETED
    call.monitor_call_data = {"listenUrl": "wss://vapi.secret/monitor-1234"}
    call.provider_call_data = {
        "vapi": {
            "monitor": {"listenUrl": "wss://vapi.secret/provider-9999"},
            "apiKey": "sk-live-secret-key",
        }
    }
    call.error_message = "secret_cred=abc123 wss://vapi.secret/error-msg"
    call.call_metadata = {
        **(call.call_metadata or {}),
        "listen_url": "wss://vapi.secret/meta-7777",
        "api_key": "super-secret-token",
    }
    call.save(
        update_fields=[
            "status",
            "monitor_call_data",
            "provider_call_data",
            "error_message",
            "call_metadata",
        ]
    )
    _attach_receipt(
        run,
        call,
        receipt_status="errored",
        turns=2,
        failure={
            "domain": "connectivity",
            "code": "provider_rate_limited",
            "message": "429 on wss://vapi.secret/leak-msg Bearer tok_secret_xyz",
        },
    )

    unscorable_call.status = CallExecution.CallStatus.COMPLETED
    unscorable_call.save(update_fields=["status"])
    _attach_receipt(
        run,
        unscorable_call,
        receipt_status="errored",
        turns=5,
        failure={
            "domain": "grading",
            "code": "wss://vapi.secret/code-canary-111",
            "message": "judge timeout with Bearer tok_secret_xyz",
        },
    )

    job_failure_call.status = CallExecution.CallStatus.FAILED
    job_failure_call.started_at = timezone.now() - timedelta(seconds=10)
    job_failure_call.completed_at = timezone.now()
    job_failure_call.save(update_fields=["status", "started_at", "completed_at"])

    attempt = run.attempts.order_by("attempt_number").first()
    HostedHarnessEvent.no_workspace_objects.create(
        attempt=attempt,
        sequence=1,
        stage="running",
        event_type="call_monitor",
        payload={
            "scenario_key": "sensitive-call",
            "provider": "vapi",
            "listen_url": "wss://vapi.secret/event-8888",
        },
        digest="sha256:" + "1" * 64,
        emitted_at=timezone.now(),
        accepted=True,
    )

    create_resp = auth_client.post(
        f"/simulate/v3/test-executions/{run.test_execution_id}/share/",
        {},
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    token = create_resp.json()["token"]

    public_resp = api_client.get(f"/simulate/v3/shared-runs/{token}/")
    assert public_resp.status_code == status.HTTP_200_OK
    report = public_resp.json()

    # Exact allow-listed top-level schema only.
    assert set(report.keys()) == set(SharedRunReportResponseSerializer().fields.keys())
    forbidden_keys = {
        "listen",
        "listen_live",
        "listen_url",
        "stop",
        "resume",
        "secrets",
        "credentials",
        "payload",
        "epoch",
    }
    assert set(report.keys()).isdisjoint(forbidden_keys)

    # Gate G1 #2: connectivity/provider_rate_limited and infra job failure map to interrupted
    # (verdict=None); completed-but-unscorable grading failure maps to done/unmeasured (not_scored).
    assert report["counts"]["interrupted"] == 2
    assert report["counts"]["not_scored"] == 1
    assert report["counts"]["done"] == 1
    assert report["counts"]["failed"] == 0

    trials_by_id = {row["call_execution_id"]: row for row in report["trials"]}
    assert trials_by_id[str(call.id)]["state"] == LiveTrialState.INTERRUPTED.value
    assert trials_by_id[str(call.id)]["verdict"] is None
    assert trials_by_id[str(call.id)]["ended_reason"] == {
        "code": "provider_rate_limited",
        "domain": "connectivity",
        "text": "Provider rate-limited calls and interrupted this trial.",
    }
    assert trials_by_id[str(unscorable_call.id)]["state"] == LiveTrialState.DONE.value
    assert (
        trials_by_id[str(unscorable_call.id)]["verdict"]
        == LiveTrialVerdict.UNMEASURED.value
    )
    assert trials_by_id[str(unscorable_call.id)]["ended_reason"] == {
        "code": "unknown_failure",
        "domain": "grading",
        "text": "Trial finished but could not be graded.",
    }
    assert (
        trials_by_id[str(job_failure_call.id)]["state"]
        == LiveTrialState.INTERRUPTED.value
    )
    assert trials_by_id[str(job_failure_call.id)]["ended_reason"] == {
        "code": "unknown_failure",
        "domain": "infrastructure",
        "text": "Interrupted by an infrastructure failure.",
    }

    serialized = json.dumps(report)
    for forbidden in (
        "listen_url",
        "listenUrl",
        "listen_live",
        "vapi.secret",
        "code-canary-111",
        "sk-job-code-canary-222",
        "sk-job-payload-secret",
        "sk-live-secret-key",
        "super-secret-token",
        "tok_secret_xyz",
        "secret_cred",
    ):
        assert forbidden not in serialized


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_share_refresh_rotates_token_and_revokes_previous(
    auth_client, api_client, user, workspace
):
    execution = _create_classic_execution(
        organization=user.organization, workspace=workspace
    )
    share_url = f"/simulate/v3/test-executions/{execution.id}/share/"

    first_resp = auth_client.post(share_url, {"expires_in_days": 30}, format="json")
    assert first_resp.status_code == status.HTTP_201_CREATED
    first_token = first_resp.json()["token"]

    second_resp = auth_client.post(share_url, {"expires_in_days": 7}, format="json")
    assert second_resp.status_code == status.HTTP_201_CREATED
    second_token = second_resp.json()["token"]
    assert second_token != first_token

    assert (
        api_client.get(f"/simulate/v3/shared-runs/{first_token}/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        api_client.get(f"/simulate/v3/shared-runs/{second_token}/").status_code
        == status.HTTP_200_OK
    )
    assert auth_client.get(share_url).json()["token"] == second_token
    assert (
        SimulationRunShareLink.no_workspace_objects.filter(
            test_execution=execution, is_active=True
        ).count()
        == 1
    )


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_expired_and_unknown_tokens_return_404_without_mutating_on_read(
    auth_client, api_client, user, workspace
):
    execution = _create_classic_execution(
        organization=user.organization, workspace=workspace
    )
    share_url = f"/simulate/v3/test-executions/{execution.id}/share/"

    create_resp = auth_client.post(share_url, {"expires_in_days": 1}, format="json")
    assert create_resp.status_code == status.HTTP_201_CREATED
    token = create_resp.json()["token"]

    # Expire the link in the database.
    expired_at = timezone.now() - timedelta(seconds=1)
    SimulationRunShareLink.no_workspace_objects.filter(token=token).update(
        expires_at=expired_at
    )

    assert (
        api_client.get(f"/simulate/v3/shared-runs/{token}/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert auth_client.get(share_url).status_code == status.HTTP_404_NOT_FOUND

    # Reads must not mutate the database row.
    link = SimulationRunShareLink.no_workspace_objects.get(token=token)
    assert link.is_active is True

    # Unknown and oversized tokens return 404.
    assert (
        api_client.get("/simulate/v3/shared-runs/nonexistent-token/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        api_client.get(f"/simulate/v3/shared-runs/{'x' * 80}/").status_code
        == status.HTTP_404_NOT_FOUND
    )


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
@pytest.mark.parametrize(
    ("job_state", "exec_status", "cancel_requested"),
    [
        (HostedHarnessJob.State.QUEUED, TestExecution.ExecutionStatus.PENDING, False),
        (HostedHarnessJob.State.RUNNING, TestExecution.ExecutionStatus.RUNNING, False),
        (
            HostedHarnessJob.State.CLEANING_UP,
            TestExecution.ExecutionStatus.CANCELLING,
            True,
        ),
        (
            HostedHarnessJob.State.COMPLETED,
            TestExecution.ExecutionStatus.EVALUATING,
            False,
        ),
        (
            HostedHarnessJob.State.CANCELED,
            TestExecution.ExecutionStatus.CANCELLED,
            True,
        ),
    ],
)
def test_active_or_unsettled_hosted_run_refuses_share_with_409(
    auth_client, user, workspace, job_state, exec_status, cancel_requested
):
    run = _create_hosted_run(
        user=user,
        workspace=workspace,
        scenario_keys=("active-case",),
        job_state=job_state,
        exec_status=exec_status,
        connector="vapi",
    )
    if cancel_requested:
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            cancel_requested_at=timezone.now(),
            cancel_confirmed_by="",
        )

    resp = auth_client.post(
        f"/simulate/v3/test-executions/{run.test_execution_id}/share/",
        {"expires_in_days": 7},
        format="json",
    )
    assert resp.status_code == status.HTTP_409_CONFLICT, resp.content
    assert resp.json()["code"] == "run_not_finished"
    assert not SimulationRunShareLink.no_workspace_objects.filter(
        test_execution_id=run.test_execution_id
    ).exists()


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_resumed_run_hides_existing_public_share_while_active(
    auth_client, api_client, user, workspace
):
    execution = _create_classic_execution(
        organization=user.organization,
        workspace=workspace,
        exec_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    create_resp = auth_client.post(
        f"/simulate/v3/test-executions/{execution.id}/share/",
        {},
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    token = create_resp.json()["token"]
    assert (
        api_client.get(f"/simulate/v3/shared-runs/{token}/").status_code
        == status.HTTP_200_OK
    )

    # Simulate the run being resumed back into RUNNING.
    TestExecution.no_workspace_objects.filter(id=execution.id).update(
        status=TestExecution.ExecutionStatus.RUNNING
    )
    assert (
        api_client.get(f"/simulate/v3/shared-runs/{token}/").status_code
        == status.HTTP_404_NOT_FOUND
    )


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_platform_failure_maps_to_interrupted_and_endpoint_cancel_to_stop_unconfirmed(
    auth_client, api_client, user, workspace
):
    interrupted_run = _create_hosted_run(
        user=user,
        workspace=workspace,
        scenario_keys=("infra-lost",),
        job_state=HostedHarnessJob.State.FAILED,
        exec_status=TestExecution.ExecutionStatus.FAILED,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=interrupted_run.id).update(
        failure={
            "domain": "infrastructure",
            "code": "sandbox_disappeared",
            "message": "sandbox gone",
        }
    )
    share_1 = auth_client.post(
        f"/simulate/v3/test-executions/{interrupted_run.test_execution_id}/share/",
        {},
        format="json",
    )
    assert share_1.status_code == status.HTTP_201_CREATED
    report_1 = api_client.get(
        f"/simulate/v3/shared-runs/{share_1.json()['token']}/"
    ).json()
    assert report_1["status"] == LiveRunStatus.INTERRUPTED.value

    endpoint_run = _create_hosted_run(
        user=user,
        workspace=workspace,
        scenario_keys=("endpoint-stop",),
        job_state=HostedHarnessJob.State.CANCELED,
        exec_status=TestExecution.ExecutionStatus.CANCELLED,
        connector="hosted_agent",
        source_kind="remote",
    )
    HostedHarnessJob.no_workspace_objects.filter(id=endpoint_run.id).update(
        cancel_requested_at=timezone.now(),
        cancel_confirmed_by="",
    )
    share_2 = auth_client.post(
        f"/simulate/v3/test-executions/{endpoint_run.test_execution_id}/share/",
        {},
        format="json",
    )
    assert share_2.status_code == status.HTTP_201_CREATED
    report_2 = api_client.get(
        f"/simulate/v3/shared-runs/{share_2.json()['token']}/"
    ).json()
    assert report_2["status"] == LiveRunStatus.STOP_UNCONFIRMED.value


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_rbac_viewer_can_read_share_but_cannot_create_or_revoke(
    auth_client, organization, workspace
):
    execution = _create_classic_execution(
        organization=organization, workspace=workspace
    )
    share_url = f"/simulate/v3/test-executions/{execution.id}/share/"

    create_resp = auth_client.post(share_url, {"expires_in_days": 14}, format="json")
    assert create_resp.status_code == status.HTTP_201_CREATED
    token = create_resp.json()["token"]

    viewer = _viewer_client(organization, workspace)
    viewer_get = viewer.get(share_url)
    assert viewer_get.status_code == status.HTTP_200_OK
    assert viewer_get.json()["token"] == token

    assert (
        viewer.post(share_url, {"expires_in_days": 7}, format="json").status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert viewer.delete(share_url).status_code == status.HTTP_403_FORBIDDEN

    anon = APIClient()
    assert anon.get(share_url).status_code == status.HTTP_401_UNAUTHORIZED
    assert (
        anon.post(share_url, {}, format="json").status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert anon.delete(share_url).status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_cross_org_and_cross_workspace_isolation_and_public_access_with_other_session(
    auth_client, user, organization, workspace
):
    execution = _create_classic_execution(
        organization=organization, workspace=workspace
    )
    share_url = f"/simulate/v3/test-executions/{execution.id}/share/"
    create_resp = auth_client.post(share_url, {}, format="json")
    assert create_resp.status_code == status.HTTP_201_CREATED
    token = create_resp.json()["token"]

    # Different organization cannot read, create, or revoke.
    other_org = Organization.objects.create(name="Other Org")
    other_org_owner = User.objects.create_user(
        email=f"other-org-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        organization=other_org,
        role=OrganizationRoles.ADMIN.value,
    )
    other_org_workspace = Workspace.objects.create(
        name="Other Default",
        organization=other_org,
        created_by=other_org_owner,
        is_default=True,
    )
    other_org_client = APIClient()
    other_org_client.force_authenticate(user=other_org_owner)
    other_org_client.credentials(HTTP_X_WORKSPACE_ID=str(other_org_workspace.id))
    assert other_org_client.get(share_url).status_code == status.HTTP_404_NOT_FOUND
    assert (
        other_org_client.post(share_url, {}, format="json").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert other_org_client.delete(share_url).status_code == status.HTTP_404_NOT_FOUND

    # Non-default workspace in the SAME org cannot touch another workspace's run.
    second_workspace = Workspace.objects.create(
        name="Isolated Workspace",
        organization=organization,
        created_by=user,
        is_default=False,
    )
    other_ws_client = _auth_client_for(
        organization=organization,
        workspace=second_workspace,
        email=f"other-ws-{uuid.uuid4().hex[:8]}@example.com",
    )
    assert other_ws_client.get(share_url).status_code == status.HTTP_404_NOT_FOUND
    assert (
        other_ws_client.post(share_url, {}, format="json").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert other_ws_client.delete(share_url).status_code == status.HTTP_404_NOT_FOUND

    # Public report still resolves cleanly even when caller sends another org's auth
    # or an invalid/expired bearer token.
    public_url = f"/simulate/v3/shared-runs/{token}/"
    assert other_org_client.get(public_url).status_code == status.HTTP_200_OK

    stale_client = APIClient()
    stale_client.credentials(HTTP_AUTHORIZATION="Bearer invalid.stale.token")
    assert stale_client.get(public_url).status_code == status.HTTP_200_OK


@pytest.mark.django_db
@override_settings(FRONTEND_BASE_URL="https://app.futureagi.com")
def test_feature_flag_global_off_and_phased_org_allowlist(
    auth_client, api_client, organization, workspace
):
    execution = _create_classic_execution(
        organization=organization, workspace=workspace
    )
    share_url = f"/simulate/v3/test-executions/{execution.id}/share/"

    # Flag completely off -> 404 live_view_disabled on every share route.
    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
    ):
        for resp in (
            auth_client.get(share_url),
            auth_client.post(share_url, {}, format="json"),
            auth_client.delete(share_url),
            api_client.get("/simulate/v3/shared-runs/any-token/"),
        ):
            assert resp.status_code == status.HTTP_404_NOT_FOUND
            assert resp.json()["code"] == "live_view_disabled"

    # Phased org allowlist: allowed org can share and public report works unauthenticated.
    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({str(organization.id)}),
    ):
        created = auth_client.post(share_url, {}, format="json")
        assert created.status_code == status.HTTP_201_CREATED
        token = created.json()["token"]
        assert (
            api_client.get(f"/simulate/v3/shared-runs/{token}/").status_code
            == status.HTTP_200_OK
        )

    # Removing the org from allowlist immediately disables the public link.
    other_org_id = str(uuid.uuid4())
    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({other_org_id}),
    ):
        assert (
            api_client.get(f"/simulate/v3/shared-runs/{token}/").status_code
            == status.HTTP_404_NOT_FOUND
        )


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="",
    APP_BASE_URL="",
)
def test_share_request_validation_and_url_fallback(
    auth_client, organization, workspace
):
    execution = _create_classic_execution(
        organization=organization, workspace=workspace
    )
    share_url = f"/simulate/v3/test-executions/{execution.id}/share/"

    assert (
        auth_client.post(share_url, {"expires_in_days": 0}, format="json").status_code
        == status.HTTP_400_BAD_REQUEST
    )
    assert (
        auth_client.post(share_url, {"expires_in_days": 366}, format="json").status_code
        == status.HTTP_400_BAD_REQUEST
    )
    assert (
        auth_client.post(share_url, {"extra_field": True}, format="json").status_code
        == status.HTTP_400_BAD_REQUEST
    )

    resp = auth_client.post(share_url, {"expires_in_days": None}, format="json")
    assert resp.status_code == status.HTTP_201_CREATED
    body = resp.json()
    assert body["expires_at"] is None
    assert RunShareResponseSerializer(data=body).is_valid(), body
    assert body["url"].endswith(f"/shared/runs/{body['token']}")


def test_run_share_modules_have_no_ee_imports():
    simulate_dir = Path(__file__).resolve().parents[1]
    modules = (
        "models/run_share_link.py",
        "selectors/run_share.py",
        "services/run_share.py",
        "migrations/0213_simulation_run_share_link.py",
    )
    for rel_path in modules:
        tree = ast.parse((simulate_dir / rel_path).read_text())
        ee_imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                ee_imports.extend(
                    alias.name
                    for alias in node.names
                    if alias.name.split(".")[0] == "ee"
                )
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                if (node.module or "").split(".")[0] == "ee":
                    ee_imports.append(node.module)
        assert ee_imports == [], f"{rel_path} imported ee: {ee_imports}"


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_soft_deleted_execution_or_unknown_execution_returns_404(
    auth_client, api_client, organization, workspace
):
    unknown_url = f"/simulate/v3/test-executions/{uuid.uuid4()}/share/"
    assert auth_client.get(unknown_url).status_code == status.HTTP_404_NOT_FOUND
    assert (
        auth_client.post(unknown_url, {}, format="json").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert auth_client.delete(unknown_url).status_code == status.HTTP_404_NOT_FOUND

    execution = _create_classic_execution(
        organization=organization, workspace=workspace
    )
    create_resp = auth_client.post(
        f"/simulate/v3/test-executions/{execution.id}/share/", {}, format="json"
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    token = create_resp.json()["token"]
    assert (
        api_client.get(f"/simulate/v3/shared-runs/{token}/").status_code
        == status.HTTP_200_OK
    )

    TestExecution.no_workspace_objects.filter(id=execution.id).update(deleted=True)
    assert (
        api_client.get(f"/simulate/v3/shared-runs/{token}/").status_code
        == status.HTTP_404_NOT_FOUND
    )


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_shared_report_query_count_is_bounded_without_n_plus_one(
    auth_client, api_client, user, workspace, django_assert_max_num_queries
):
    scenario_keys = tuple(f"scale-scenario-{idx}" for idx in range(10))
    run = _create_hosted_run(
        user=user,
        workspace=workspace,
        scenario_keys=scenario_keys,
        job_state=HostedHarnessJob.State.COMPLETED,
        exec_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    for call in CallExecution.no_workspace_objects.filter(
        test_execution_id=run.test_execution_id
    ):
        call.status = CallExecution.CallStatus.COMPLETED
        call.save(update_fields=["status"])
        _attach_receipt(run, call, receipt_status="passed", turns=3)

    create_resp = auth_client.post(
        f"/simulate/v3/test-executions/{run.test_execution_id}/share/",
        {},
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    token = create_resp.json()["token"]

    with django_assert_max_num_queries(15):
        resp = api_client.get(f"/simulate/v3/shared-runs/{token}/")
    assert resp.status_code == status.HTTP_200_OK
    report = resp.json()
    assert report["counts"]["total"] == 10
    assert report["counts"]["passed"] == 10
    assert len(report["trials"]) == 10


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_shared_report_preserves_stop_history_across_stop_resume_and_complete(
    auth_client, api_client, user, workspace
):
    t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    run = _create_hosted_run(
        user=user,
        workspace=workspace,
        scenario_keys=("resume-a", "resume-b"),
        job_state=HostedHarnessJob.State.RUNNING,
        exec_status=TestExecution.ExecutionStatus.RUNNING,
        connector="hosted_agent",
    )
    first_call, second_call = list(
        CallExecution.no_workspace_objects.filter(
            test_execution_id=run.test_execution_id
        ).order_by("created_at", "id")
    )
    first_call.status = CallExecution.CallStatus.COMPLETED
    first_call.save(update_fields=["status"])
    _attach_receipt(run, first_call, receipt_status="passed", turns=4)

    # First stop at T0, confirmed at T0 + 1m -> persists RunStopRecord #1.
    with patch("django.utils.timezone.now", return_value=t0):
        request_cancellation(run, "user_canceled")
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.CANCELED,
        current_stage="canceled",
        terminal_at=t0 + timedelta(seconds=30),
    )
    TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.CANCELLED,
        completed_at=t0 + timedelta(seconds=30),
    )
    run.refresh_from_db()
    with patch("django.utils.timezone.now", return_value=t0 + timedelta(minutes=1)):
        confirm_cancel(run)

    # Resume unfinished call via rerun-calls (clears HostedHarnessJob.cancel_* fields).
    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
    ):
        resume_resp = auth_client.post(
            f"/simulate/test-executions/{run.test_execution_id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "unfinished_only": True},
            format="json",
        )
    assert resume_resp.status_code == status.HTTP_202_ACCEPTED, resume_resp.content
    run.refresh_from_db()
    assert run.cancel_requested_at is None

    # Complete the resumed call and settle the run as COMPLETED.
    second_call.refresh_from_db()
    second_call.status = CallExecution.CallStatus.COMPLETED
    second_call.save(update_fields=["status"])
    _attach_receipt(run, second_call, receipt_status="passed", turns=5)
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
        terminal_at=t0 + timedelta(minutes=3),
    )
    TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.COMPLETED,
        completed_at=t0 + timedelta(minutes=3),
    )

    share_resp = auth_client.post(
        f"/simulate/v3/test-executions/{run.test_execution_id}/share/",
        {},
        format="json",
    )
    assert share_resp.status_code == status.HTTP_201_CREATED, share_resp.content
    report = api_client.get(
        f"/simulate/v3/shared-runs/{share_resp.json()['token']}/"
    ).json()

    assert SharedRunReportResponseSerializer(data=report).is_valid(), report
    assert report["status"] == LiveRunStatus.COMPLETED.value
    assert len(report["stops"]) == 1
    assert report["stops"][0]["status"] == RunStopRecord.Status.CONFIRMED
    assert (
        report["stops"][0]["confirmed_by"]
        == HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT
    )
    assert report["stops"][0]["requested_at"] == t0.isoformat()


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_shared_report_preserves_multiple_stops_newest_first_across_resume(
    auth_client, api_client, user, workspace
):
    t0 = datetime(2026, 12, 4, 11, 0, 0, tzinfo=UTC)
    run = _create_hosted_run(
        user=user,
        workspace=workspace,
        scenario_keys=("multi-stop-a", "multi-stop-b"),
        job_state=HostedHarnessJob.State.RUNNING,
        exec_status=TestExecution.ExecutionStatus.RUNNING,
        connector="hosted_agent",
    )
    first_call, second_call = list(
        CallExecution.no_workspace_objects.filter(
            test_execution_id=run.test_execution_id
        ).order_by("created_at", "id")
    )
    first_call.status = CallExecution.CallStatus.COMPLETED
    first_call.save(update_fields=["status"])
    _attach_receipt(run, first_call, receipt_status="passed", turns=3)

    # First stop at T0, confirmed at T0 + 1m.
    with patch("django.utils.timezone.now", return_value=t0):
        request_cancellation(run, "user_canceled")
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.CANCELED,
        current_stage="canceled",
        terminal_at=t0 + timedelta(seconds=30),
    )
    TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.CANCELLED,
        completed_at=t0 + timedelta(seconds=30),
    )
    run.refresh_from_db()
    with patch("django.utils.timezone.now", return_value=t0 + timedelta(minutes=1)):
        confirm_cancel(run)

    # Resume unfinished call in place.
    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
    ):
        resume_resp = auth_client.post(
            f"/simulate/test-executions/{run.test_execution_id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "unfinished_only": True},
            format="json",
        )
    assert resume_resp.status_code == status.HTTP_202_ACCEPTED, resume_resp.content

    # Second stop at T0 + 5m, confirmed at T0 + 6m.
    t_second = t0 + timedelta(minutes=5)
    run.refresh_from_db()
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.RUNNING,
        current_stage="running",
    )
    run.refresh_from_db()
    with patch("django.utils.timezone.now", return_value=t_second):
        request_cancellation(run, "ttl_exceeded")
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.CANCELED,
        current_stage="canceled",
        terminal_at=t_second + timedelta(seconds=30),
    )
    TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.CANCELLED,
        completed_at=t_second + timedelta(seconds=30),
    )
    second_call.refresh_from_db()
    second_call.status = CallExecution.CallStatus.CANCELLED
    second_call.save(update_fields=["status"])
    run.refresh_from_db()
    with patch(
        "django.utils.timezone.now", return_value=t_second + timedelta(minutes=1)
    ):
        confirm_cancel(run)

    share_resp = auth_client.post(
        f"/simulate/v3/test-executions/{run.test_execution_id}/share/",
        {},
        format="json",
    )
    assert share_resp.status_code == status.HTTP_201_CREATED, share_resp.content
    report = api_client.get(
        f"/simulate/v3/shared-runs/{share_resp.json()['token']}/"
    ).json()

    assert SharedRunReportResponseSerializer(data=report).is_valid(), report
    assert report["status"] == LiveRunStatus.STOPPED.value
    assert len(report["stops"]) == 2
    assert report["stops"][0]["requested_at"] == t_second.isoformat()
    assert report["stops"][1]["requested_at"] == t0.isoformat()
    assert report["stops"][0]["status"] == RunStopRecord.Status.CONFIRMED
    assert report["stops"][1]["status"] == RunStopRecord.Status.CONFIRMED


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_cleanup_failed_in_cleaning_up_job_state_is_shareable_as_cleanup_failed(
    auth_client, api_client, user, workspace
):
    run = _create_hosted_run(
        user=user,
        workspace=workspace,
        scenario_keys=("cleanup-failed-case",),
        job_state=HostedHarnessJob.State.CLEANING_UP,
        exec_status=TestExecution.ExecutionStatus.CANCELLING,
        connector="auto",
    )
    now = timezone.now()
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        cancel_requested_at=now,
        cancel_confirmed_at=now,
        cancel_confirmed_by=HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED,
    )

    create_resp = auth_client.post(
        f"/simulate/v3/test-executions/{run.test_execution_id}/share/",
        {},
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.content
    report = api_client.get(
        f"/simulate/v3/shared-runs/{create_resp.json()['token']}/"
    ).json()
    assert report["status"] == LiveRunStatus.CLEANUP_FAILED.value


@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_shared_report_populates_trial_duration_ms_from_receipt_and_call_fallbacks(
    auth_client, api_client, user, workspace
):
    run = _create_hosted_run(
        user=user,
        workspace=workspace,
        scenario_keys=("receipt-dur", "call-dur-sec"),
        job_state=HostedHarnessJob.State.COMPLETED,
        exec_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    calls = list(run.test_execution.calls.order_by("created_at"))
    call_receipt, call_fallback = calls

    # Case 1: wall-clock timestamps only 200ms apart (would round to 0s),
    # while authoritative receipt call.duration_ms is 4200 ms.
    receipt = _attach_receipt(run, call_receipt, receipt_status="passed", turns=2)
    t_now = timezone.now()
    receipt.body["call"]["started_at"] = (
        t_now - timedelta(milliseconds=200)
    ).isoformat()
    receipt.body["call"]["ended_at"] = t_now.isoformat()
    receipt.body["call"]["duration_ms"] = 4200
    receipt.save(update_fields=["body", "updated_at"])
    call_receipt.started_at = t_now - timedelta(milliseconds=200)
    call_receipt.ended_at = t_now
    call_receipt.completed_at = t_now
    call_receipt.call_metadata = {
        **(call_receipt.call_metadata or {}),
        "hosted_harness_receipt": receipt.body,
    }
    call_receipt.save(
        update_fields=[
            "started_at",
            "ended_at",
            "completed_at",
            "call_metadata",
            "updated_at",
        ]
    )

    # Case 2: no receipt duration_ms, call.duration_seconds=18 with sub-second timestamps.
    call_fallback.started_at = t_now - timedelta(milliseconds=100)
    call_fallback.ended_at = t_now
    call_fallback.completed_at = t_now
    call_fallback.duration_seconds = 18
    call_fallback.status = CallExecution.CallStatus.COMPLETED
    call_fallback.save(
        update_fields=[
            "started_at",
            "ended_at",
            "completed_at",
            "duration_seconds",
            "status",
            "updated_at",
        ]
    )

    create_resp = auth_client.post(
        f"/simulate/v3/test-executions/{run.test_execution_id}/share/",
        {},
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.content
    report = api_client.get(
        f"/simulate/v3/shared-runs/{create_resp.json()['token']}/"
    ).json()
    assert SharedRunReportResponseSerializer(data=report).is_valid(), report
    trials_by_id = {row["call_execution_id"]: row for row in report["trials"]}
    assert trials_by_id[str(call_receipt.id)]["duration_ms"] == 4200
    assert trials_by_id[str(call_fallback.id)]["duration_ms"] == 18000


@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_shared_report_never_leaks_description_summary_or_evidence_for_machine_key_scenario(
    auth_client, api_client, user, workspace
):
    from simulate.models import HarnessSuiteVersion, HostedHarnessScenario
    from simulate.models.harness_versioning import VersionOrigin, VersionStatus

    run = _create_hosted_run(
        user=user,
        workspace=workspace,
        scenario_keys=("evidence-5c9e632b011d", "case-002"),
        job_state=HostedHarnessJob.State.COMPLETED,
        exec_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    pinned_documents = {
        "scenarios": [
            {
                "scenario_key": "evidence-5c9e632b011d",
                "name": "evidence-5c9e632b011d",
                "description": "PRIVATE_SUITE_DOC_DESCRIPTION",
                "summary": "PRIVATE_SUITE_DOC_SUMMARY",
                "evidence": {
                    "title": "PRIVATE_SUITE_DOC_EVIDENCE_TITLE",
                    "description": "PRIVATE_SUITE_DOC_EVIDENCE_DESC",
                },
            },
            {
                "scenario_key": "case-002",
                "name": "case-002",
                "description": "PRIVATE_SAFE_SUITE_DOC_DESCRIPTION",
            },
        ]
    }
    if run.suite_version_id is not None:
        HarnessSuiteVersion.no_workspace_objects.filter(id=run.suite_version_id).update(
            documents=pinned_documents
        )
    else:
        suite_version = HarnessSuiteVersion.no_workspace_objects.create(
            job=run.environment or run,
            organization=user.organization,
            workspace=workspace,
            version_number=99,
            status=VersionStatus.ACTIVE,
            origin=VersionOrigin.AUTHORING,
            hash="sha256:" + "e" * 64,
            archive_object_key="harness/non-leak-suite.tar.gz",
            archive_sha256="e" * 64,
            archive_size=64,
            scenario_count=2,
            documents=pinned_documents,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            suite_version=suite_version
        )
        run.refresh_from_db()

    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run)
        .select_related("source_scenario", "call_execution", "call_execution__scenario")
        .order_by("execution_key")
    )
    by_key = {row.source_scenario.scenario_key: row for row in executions}
    leaky_exec = by_key["evidence-5c9e632b011d"]
    safe_exec = by_key["case-002"]

    HostedHarnessScenario.no_workspace_objects.filter(
        id=leaky_exec.source_scenario_id
    ).update(name="evidence-5c9e632b011d")
    Scenarios.no_workspace_objects.filter(
        id=leaky_exec.call_execution.scenario_id
    ).update(
        name="evidence-5c9e632b011d",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        metadata={
            "description": "PRIVATE_SCENARIO_META_DESCRIPTION",
            "summary": "PRIVATE_SCENARIO_META_SUMMARY",
            "evidence": {
                "title": "PRIVATE_SCENARIO_EVIDENCE_TITLE",
                "description": "PRIVATE_SCENARIO_EVIDENCE_DESC",
            },
        },
    )
    CallExecution.no_workspace_objects.filter(id=leaky_exec.call_execution_id).update(
        call_metadata={
            **(leaky_exec.call_execution.call_metadata or {}),
            "description": "PRIVATE_CALL_META_DESCRIPTION",
            "summary": "PRIVATE_CALL_META_SUMMARY",
            "evidence": {
                "title": "PRIVATE_CALL_EVIDENCE_TITLE",
                "summary": "PRIVATE_CALL_EVIDENCE_SUMMARY",
            },
        }
    )

    HostedHarnessScenario.no_workspace_objects.filter(
        id=safe_exec.source_scenario_id
    ).update(name="case-002")
    CallExecution.no_workspace_objects.filter(id=safe_exec.call_execution_id).update(
        call_metadata={
            **(safe_exec.call_execution.call_metadata or {}),
            "description": "PRIVATE_SAFE_CALL_DESCRIPTION",
            "display_name": "Public Refund Policy Check",
        }
    )

    for row in executions:
        row.call_execution.refresh_from_db()
        _attach_receipt(run, row.call_execution, receipt_status="passed", turns=2)

    create_resp = auth_client.post(
        f"/simulate/v3/test-executions/{run.test_execution_id}/share/",
        {},
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.content
    report = api_client.get(
        f"/simulate/v3/shared-runs/{create_resp.json()['token']}/"
    ).json()
    assert SharedRunReportResponseSerializer(data=report).is_valid(), report

    serialized = json.dumps(report)
    for secret in (
        "PRIVATE_SUITE_DOC_DESCRIPTION",
        "PRIVATE_SUITE_DOC_SUMMARY",
        "PRIVATE_SUITE_DOC_EVIDENCE_TITLE",
        "PRIVATE_SUITE_DOC_EVIDENCE_DESC",
        "PRIVATE_SAFE_SUITE_DOC_DESCRIPTION",
        "PRIVATE_SCENARIO_META_DESCRIPTION",
        "PRIVATE_SCENARIO_META_SUMMARY",
        "PRIVATE_SCENARIO_EVIDENCE_TITLE",
        "PRIVATE_SCENARIO_EVIDENCE_DESC",
        "PRIVATE_CALL_META_DESCRIPTION",
        "PRIVATE_CALL_META_SUMMARY",
        "PRIVATE_CALL_EVIDENCE_TITLE",
        "PRIVATE_CALL_EVIDENCE_SUMMARY",
        "PRIVATE_SAFE_CALL_DESCRIPTION",
    ):
        assert secret not in serialized

    names_by_call = {
        row["call_execution_id"]: row["scenario_name"] for row in report["trials"]
    }
    assert names_by_call[str(leaky_exec.call_execution_id)] == "evidence-5c9e632b011d"
    assert (
        names_by_call[str(safe_exec.call_execution_id)] == "Public Refund Policy Check"
    )


@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_scenario_name_precedence_matches_across_results_live_view_and_shared_report(
    auth_client, api_client, user, workspace
):
    from simulate.models import HostedHarnessScenario
    from simulate.selectors.live_run import build_live_run_snapshot
    from simulate.services.run_results_v3 import build_call_rows

    run = _create_hosted_run(
        user=user,
        workspace=workspace,
        scenario_keys=("edited-script-case", "suite-placeholder-case"),
        job_state=HostedHarnessJob.State.COMPLETED,
        exec_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run)
        .select_related("source_scenario", "call_execution", "call_execution__scenario")
        .order_by("execution_key")
    )
    by_key = {row.source_scenario.scenario_key: row for row in executions}
    script_exec = by_key["edited-script-case"]
    dataset_exec = by_key["suite-placeholder-case"]

    edited_script_scenario = Scenarios.objects.create(
        name="Edited Per-Call Refund Title",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=user.organization,
        workspace=workspace,
    )
    CallExecution.no_workspace_objects.filter(id=script_exec.call_execution_id).update(
        scenario=edited_script_scenario
    )
    HostedHarnessScenario.no_workspace_objects.filter(
        id=script_exec.source_scenario_id
    ).update(name="Original Suite Refund Title")

    HostedHarnessScenario.no_workspace_objects.filter(
        id=dataset_exec.source_scenario_id
    ).update(name="Authoritative Suite Scenario Title")
    Scenarios.no_workspace_objects.filter(
        id=dataset_exec.call_execution.scenario_id
    ).update(
        name="Suite Placeholder Name",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
    )

    for row in executions:
        _attach_receipt(run, row.call_execution, receipt_status="passed", turns=2)

    test_execution = TestExecution.no_workspace_objects.get(id=run.test_execution_id)
    calls = list(
        CallExecution.no_workspace_objects.filter(
            test_execution=test_execution
        ).select_related("scenario")
    )
    results_rows, _ = build_call_rows(test_execution, calls)
    results_by_id = {row["id"]: row["scenario"] for row in results_rows}

    live_snapshot = build_live_run_snapshot(test_execution)
    live_by_id = {
        row["call_execution_id"]: row["scenario_name"]
        for row in live_snapshot["trials"]
    }

    create_resp = auth_client.post(
        f"/simulate/v3/test-executions/{run.test_execution_id}/share/",
        {},
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.content
    shared_report = api_client.get(
        f"/simulate/v3/shared-runs/{create_resp.json()['token']}/"
    ).json()
    share_by_id = {
        row["call_execution_id"]: row["scenario_name"]
        for row in shared_report["trials"]
    }

    script_call_id = str(script_exec.call_execution_id)
    dataset_call_id = str(dataset_exec.call_execution_id)

    assert results_by_id[script_call_id] == "Edited Per-Call Refund Title"
    assert live_by_id[script_call_id] == "Edited Per-Call Refund Title"
    assert share_by_id[script_call_id] == "Edited Per-Call Refund Title"

    assert results_by_id[dataset_call_id] == "Authoritative Suite Scenario Title"
    assert live_by_id[dataset_call_id] == "Authoritative Suite Scenario Title"
    assert share_by_id[dataset_call_id] == "Authoritative Suite Scenario Title"


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_non_hosted_dataset_scenario_preserves_human_name_in_shared_report(
    auth_client, api_client, user, workspace
):
    from simulate.selectors.live_run import build_live_run_snapshot
    from simulate.services.run_results_v3 import build_call_rows

    run_test = RunTest.no_workspace_objects.create(
        name="Classic Support Line",
        organization=user.organization,
        workspace=workspace,
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )
    scenario = Scenarios.objects.create(
        name="Classic Voice Billing Refund",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=user.organization,
        workspace=workspace,
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={},
    )

    create_resp = auth_client.post(
        f"/simulate/v3/test-executions/{execution.id}/share/",
        {},
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.content
    report = api_client.get(
        f"/simulate/v3/shared-runs/{create_resp.json()['token']}/"
    ).json()
    assert SharedRunReportResponseSerializer(data=report).is_valid(), report
    assert len(report["trials"]) == 1
    assert report["trials"][0]["scenario_name"] == "Classic Voice Billing Refund"
    assert report["trials"][0]["scenario_name"] != str(call.id)

    live_snapshot = build_live_run_snapshot(execution)
    assert live_snapshot["trials"][0]["scenario_name"] == "Classic Voice Billing Refund"

    results_rows, _ = build_call_rows(execution, [call])
    assert results_rows[0]["scenario"] == "Classic Voice Billing Refund"


@pytest.mark.django_db
@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=True,
    FRONTEND_BASE_URL="https://app.futureagi.com",
)
def test_shared_run_report_view_caches_valid_report_invalidates_on_revoke_and_throttles(
    auth_client, api_client, user, workspace
):
    """SharedRunReportView caches per token (15s TTL), evicts on revoke/rotate, and enforces rate limit."""
    from django.core.cache import cache

    from simulate.selectors import run_share as run_share_selectors
    from simulate.views.run_live import SharedRunReportThrottle

    cache.clear()
    execution = _create_classic_execution(
        organization=user.organization,
        workspace=workspace,
        exec_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    share_url = f"/simulate/v3/test-executions/{execution.id}/share/"
    create_resp = auth_client.post(share_url, {}, format="json")
    assert create_resp.status_code == status.HTTP_201_CREATED
    token_1 = create_resp.json()["token"]
    public_url_1 = f"/simulate/v3/shared-runs/{token_1}/"

    with patch(
        "simulate.views.run_live.build_shared_run_report",
        wraps=run_share_selectors.build_shared_run_report,
    ) as build_spy:
        first = api_client.get(public_url_1)
        second = api_client.get(public_url_1)

    assert first.status_code == status.HTTP_200_OK
    assert second.status_code == status.HTTP_200_OK
    assert first.json() == second.json()
    assert build_spy.call_count == 1

    # Rotate link -> old token evicted immediately (instant 404), new token works
    rotate_resp = auth_client.post(share_url, {}, format="json")
    assert rotate_resp.status_code == status.HTTP_201_CREATED
    token_2 = rotate_resp.json()["token"]
    assert token_2 != token_1
    assert api_client.get(public_url_1).status_code == status.HTTP_404_NOT_FOUND

    public_url_2 = f"/simulate/v3/shared-runs/{token_2}/"
    assert api_client.get(public_url_2).status_code == status.HTTP_200_OK

    # Revoke link -> instant 404 even while within 15s cache window
    assert auth_client.delete(share_url).status_code == status.HTTP_204_NO_CONTENT
    assert api_client.get(public_url_2).status_code == status.HTTP_404_NOT_FOUND

    # Enforce AnonRateThrottle (429 when rate exceeded)
    recreate_resp = auth_client.post(share_url, {}, format="json")
    token_3 = recreate_resp.json()["token"]
    public_url_3 = f"/simulate/v3/shared-runs/{token_3}/"
    cache.clear()
    with patch.object(SharedRunReportThrottle, "rate", "2/min"):
        r1 = api_client.get(public_url_3)
        r2 = api_client.get(public_url_3)
        r3 = api_client.get(public_url_3)
    assert (r1.status_code, r2.status_code, r3.status_code) == (200, 200, 429)


def test_derive_trial_outcome_errored_eval_with_passed_receipt_stays_unmeasured():
    """When evals are configured and one errored (call_outcome=inconclusive), share report matches live view (unmeasured) even if receipt passed."""
    from types import SimpleNamespace

    from simulate.constants.live_view import LiveTrialState, LiveTrialVerdict
    from simulate.models import CallExecution
    from simulate.selectors.live_run import _resolve_scored_receipt_verdict
    from simulate.selectors.run_share import _derive_trial_outcome

    eval_id = str(uuid.uuid4())
    eval_cfg = SimpleNamespace(
        id=eval_id,
        name="Goal check",
        eval_template=SimpleNamespace(
            config={"eval_type": "binary", "threshold": 0.5},
            eval_type="binary",
            name="Goal check",
        ),
        config={},
        weight=1.0,
    )
    call = SimpleNamespace(
        status=CallExecution.CallStatus.COMPLETED,
        started_at=timezone.now(),
        eval_outputs={eval_id: {"status": "error", "reason": "provider timeout"}},
        call_metadata={
            "hosted_harness_receipt": {"status": "passed"},
        },
    )
    eval_configs = {eval_id: eval_cfg}
    eval_specs = {}

    live_verdict = _resolve_scored_receipt_verdict(
        receipt_status="passed",
        harness_outcome="",
        failure_domain="",
        call_execution=call,
        eval_configs=eval_configs,
        eval_specs=eval_specs,
    )
    state, share_verdict, _reason = _derive_trial_outcome(
        call=call,
        outcome="inconclusive",
        receipt_body={"status": "passed"},
        job=None,
        eval_configs=eval_configs,
        eval_specs=eval_specs,
    )

    assert live_verdict == LiveTrialVerdict.UNMEASURED
    assert state == LiveTrialState.DONE
    assert share_verdict == LiveTrialVerdict.UNMEASURED


def test_derive_trial_outcome_no_evals_receipt_passed_returns_passed():
    """When no evals are configured/output and receipt passed (no harness_outcome_status), share report and live view both return passed."""
    from types import SimpleNamespace

    from simulate.constants.live_view import LiveTrialState, LiveTrialVerdict
    from simulate.models import CallExecution
    from simulate.selectors.live_run import _resolve_scored_receipt_verdict
    from simulate.selectors.run_share import _derive_trial_outcome

    call = SimpleNamespace(
        status=CallExecution.CallStatus.COMPLETED,
        started_at=timezone.now(),
        eval_outputs={},
        call_metadata={
            "hosted_harness_receipt": {"status": "passed"},
        },
    )

    live_verdict = _resolve_scored_receipt_verdict(
        receipt_status="passed",
        harness_outcome="",
        failure_domain="",
        call_execution=call,
        eval_configs={},
        eval_specs={},
    )
    state, share_verdict, reason = _derive_trial_outcome(
        call=call,
        outcome="inconclusive",
        receipt_body={"status": "passed"},
        job=None,
        eval_configs={},
        eval_specs={},
    )

    assert live_verdict == LiveTrialVerdict.PASSED
    assert state == LiveTrialState.DONE
    assert share_verdict == LiveTrialVerdict.PASSED
    assert reason is None


@pytest.mark.parametrize(
    "stored_domain,state,verdict",
    [
        ("simulator", LiveTrialState.INTERRUPTED, None),
        ("artifact", LiveTrialState.DONE, LiveTrialVerdict.UNMEASURED),
    ],
)
def test_missing_evidence_never_reads_as_a_simulator_error_in_the_shared_report(
    stored_domain, state, verdict
):
    from types import SimpleNamespace

    from simulate.selectors.run_share import _derive_trial_outcome

    receipt = {
        "status": "errored",
        "failure": {"domain": stored_domain, "code": "evidence_missing"},
    }
    call = SimpleNamespace(
        status=CallExecution.CallStatus.COMPLETED,
        started_at=timezone.now(),
        eval_outputs={},
        call_metadata={"hosted_harness_receipt": receipt},
    )

    shown_state, shown_verdict, reason = _derive_trial_outcome(
        call=call,
        outcome="error",
        receipt_body=receipt,
        job=None,
        eval_configs={},
        eval_specs={},
    )

    assert (shown_state, shown_verdict) == (state, verdict)
    assert reason == {
        "code": "evidence_missing",
        "domain": stored_domain,
        "text": "Trial could not be graded because required tool evidence was missing.",
    }
