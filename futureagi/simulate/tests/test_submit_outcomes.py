"""Tests for honest run submit outcomes (T12/T13), by-key lookup, and queued-run orphan sweeper."""

from __future__ import annotations

import socket
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from django.test import override_settings
from rest_framework.test import APIClient
from temporalio.client import WorkflowExecutionStatus
from temporalio.exceptions import (
    TimeoutError as TemporalTimeoutError,
)
from temporalio.exceptions import (
    WorkflowAlreadyStartedError,
)
from temporalio.service import RPCError, RPCStatusCode

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_rbac_regressions import _viewer_client
from simulate.constants.live_view import LiveRunStatus, RunSubmitOutcomeCode
from simulate.models import (
    CallExecution,
    HarnessRunManifest,
    HostedHarnessExecution,
    HostedHarnessJob,
    RunTest,
)
from simulate.models import (
    TestExecution as SimulationTestExecution,
)
from simulate.selectors.harness_submit import derive_live_run_status
from simulate.serializers.live_view import (
    HarnessRunSubmitResponseSerializer,
    RunByIdempotencyKeyResponseSerializer,
    RunNotCreatedErrorSerializer,
    RunSubmitUnconfirmedSerializer,
)
from simulate.services.harness_submit import (
    ORPHAN_QUEUED_RUN_GRACE,
    classify_dispatch_error,
    delete_unstarted_run,
    sweep_orphaned_queued_runs,
)
from simulate.services.hosted_harness import (
    create_hosted_job,
    create_selected_harness_run,
    provision_scenarios,
    register_attempt,
)
from simulate.tests.test_harness_provider import _v1_payload

pytestmark = pytest.mark.django_db

_CALLBACK_URL = "https://platform.example.test"


def _ready_environment(organization, workspace, *, key_suffix: str | None = None):
    """Create a completed authored environment ready for selected run submission."""
    environment, _ = create_hosted_job(
        organization,
        _v1_payload(scenario_count=2),
        idempotency_key=f"submit-outcomes-env-{key_suffix or uuid4().hex}",
        workspace=workspace,
    )
    attempt = register_attempt(environment.id, endpoint_base_url=_CALLBACK_URL).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Submit Outcomes Suite",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "scenario-a",
                    "name": "Scenario A",
                    "role": "customer",
                    "situation": "Situation A",
                    "outcome": "Outcome A",
                    "persona": {"name": "Alice"},
                },
                {
                    "scenario_key": "scenario-b",
                    "name": "Scenario B",
                    "role": "customer",
                    "situation": "Situation B",
                    "outcome": "Outcome B",
                    "persona": {"name": "Bob"},
                },
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    metadata = dict(payload.get("metadata") or {})
    metadata["authoring_object_key"] = "harness/environments/submit-outcomes.tar.gz"
    payload["metadata"] = metadata
    environment.payload = payload
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    return environment


def _row_counts() -> dict[str, int]:
    return {
        "jobs": HostedHarnessJob._base_manager.count(),
        "test_executions": SimulationTestExecution._base_manager.count(),
        "call_executions": CallExecution._base_manager.count(),
        "harness_executions": HostedHarnessExecution._base_manager.count(),
        "manifests": HarnessRunManifest._base_manager.count(),
        "run_tests": RunTest._base_manager.count(),
    }


def _assert_unconfirmed_body(body, *, environment, run, idempotency_key) -> None:
    """The unconfirmed 202 is the full created-run body plus code and idempotency_key.

    Every field the confirmed 202 always carried stays present, so a client that
    never reads ``code`` still gets the same created-run payload.
    """
    from simulate.serializers.harness_job import HarnessRunCreateResponseSerializer

    assert set(HarnessRunCreateResponseSerializer().fields) <= set(body), body
    assert body["code"] == RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED.value
    assert body["idempotency_key"] == idempotency_key
    assert body["environment_id"] == str(environment.id)
    assert body["job_id"] == str(run.id)
    assert body["run_id"] == str(run.run_id)
    assert body["run_test_id"] == str(run.run_test_id)
    assert body["test_execution_id"] == str(run.test_execution_id)
    unconfirmed = RunSubmitUnconfirmedSerializer(data=body)
    assert unconfirmed.is_valid(), unconfirmed.errors
    submit = HarnessRunSubmitResponseSerializer(data=body)
    assert submit.is_valid(), submit.errors


def _authenticated_client(user) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            ConnectionRefusedError("connection refused"),
            RunSubmitOutcomeCode.RUN_NOT_CREATED,
        ),
        (socket.gaierror(-2, "dns failure"), RunSubmitOutcomeCode.RUN_NOT_CREATED),
        (
            RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b""),
            RunSubmitOutcomeCode.RUN_NOT_CREATED,
        ),
        (
            RPCError("denied", RPCStatusCode.PERMISSION_DENIED, b""),
            RunSubmitOutcomeCode.RUN_NOT_CREATED,
        ),
        (
            RPCError("exhausted", RPCStatusCode.RESOURCE_EXHAUSTED, b""),
            RunSubmitOutcomeCode.RUN_NOT_CREATED,
        ),
        (
            RuntimeError("Failed client connect: Server connection error"),
            RunSubmitOutcomeCode.RUN_NOT_CREATED,
        ),
        (
            RuntimeError("scheduler unavailable"),
            RunSubmitOutcomeCode.RUN_NOT_CREATED,
        ),
        (
            TimeoutError("dispatch timed out"),
            RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED,
        ),
        (TimeoutError(), RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED),
        (
            TemporalTimeoutError("timed out", type=None, last_heartbeat_details=()),
            RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED,
        ),
        (
            RPCError("deadline exceeded", RPCStatusCode.DEADLINE_EXCEEDED, b""),
            RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED,
        ),
        (
            RPCError("unknown", RPCStatusCode.UNKNOWN, b""),
            RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED,
        ),
        (
            RPCError("cancelled", RPCStatusCode.CANCELLED, b""),
            RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED,
        ),
        (
            ConnectionResetError("reset by peer"),
            RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED,
        ),
        (
            WorkflowAlreadyStartedError(
                "hosted-harness-1", "HostedHarnessGatewayWorkflow"
            ),
            RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED,
        ),
        (ValueError("unexpected"), RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED),
    ],
)
def test_classify_dispatch_error(error, expected):
    assert classify_dispatch_error(error) == expected


def test_classify_dispatch_error_follows_exception_cause():
    refused = RuntimeError("dispatch wrapper")
    refused.__cause__ = ConnectionRefusedError("connection refused")
    assert classify_dispatch_error(refused) == RunSubmitOutcomeCode.RUN_NOT_CREATED

    timed_out = RuntimeError("dispatch wrapper")
    timed_out.__cause__ = TimeoutError("rpc timed out")
    assert (
        classify_dispatch_error(timed_out)
        == RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED
    )


@pytest.mark.parametrize(
    "dispatch_error",
    [
        ConnectionRefusedError("connection refused"),
        RPCError("temporal unavailable", RPCStatusCode.UNAVAILABLE, b""),
        RuntimeError("Failed client connect: Connection refused"),
    ],
    ids=["connection-refused", "rpc-unavailable", "client-connect-error"],
)
def test_t12_scheduler_refusal_cleans_up_rows_releases_key_and_returns_503(
    user, workspace, dispatch_error
):
    environment = _ready_environment(user.organization, workspace)
    client = _authenticated_client(user)
    before = _row_counts()
    idempotency_key = f"t12-refused-{uuid4().hex}"

    with (
        override_settings(
            HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL,
            SIMULATE_LIVE_VIEW_ENABLED=True,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            side_effect=dispatch_error,
        ) as start_workflow,
    ):
        response = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-a", "scenario-b"], "trials": 2},
            format="json",
            HTTP_IDEMPOTENCY_KEY=idempotency_key,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 503, response.content
    body = response.json()
    serializer = RunNotCreatedErrorSerializer(data=body)
    assert serializer.is_valid(), serializer.errors
    assert body["code"] == RunSubmitOutcomeCode.RUN_NOT_CREATED.value
    assert "Nothing was charged" in body["detail"]
    assert start_workflow.call_count == 1

    # Zero leftover rows across all tables (including hard-deleted check via _base_manager)
    # while preserving environment's RunTest.
    assert _row_counts() == before
    assert RunTest.no_workspace_objects.filter(id=environment.run_test_id).exists()

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        lookup = client.get(
            f"/simulate/api/harness-environments/{environment.id}/runs/by-idempotency-key/",
            {"key": idempotency_key},
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert lookup.status_code == 404

    # Releasing the idempotency key lets a retry with the exact same key succeed cleanly.
    with (
        override_settings(HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as retry_start,
    ):
        retried = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-a", "scenario-b"], "trials": 2},
            format="json",
            HTTP_IDEMPOTENCY_KEY=idempotency_key,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert retried.status_code == 202, retried.content
    assert retried.json()["total_calls"] == 4
    assert retry_start.call_count == 1
    assert environment.simulation_runs.count() == 1


def test_t12_compensating_cleanup_removes_protected_run_manifest(user, workspace):
    environment = _ready_environment(user.organization, workspace)
    before = _row_counts()
    run, created = create_selected_harness_run(
        environment,
        scenario_keys=["scenario-a"],
        trials=1,
        idempotency_key="manifest-cleanup-key",
    )
    assert created is True
    HarnessRunManifest.no_workspace_objects.create(
        organization=user.organization,
        digest="sha256:" + "a" * 64,
        document={"schema_version": "1"},
        job=run,
    )

    assert delete_unstarted_run(environment) is False
    assert delete_unstarted_run(run) is True
    assert _row_counts() == before


def test_t12_cleanup_guard_never_deletes_run_with_attempt_and_returns_unconfirmed(
    user, workspace
):
    environment = _ready_environment(user.organization, workspace)
    client = _authenticated_client(user)
    idempotency_key = f"t12-race-{uuid4().hex}"

    def _start_then_refuse(job_id, *_args, **_kwargs):
        register_attempt(job_id, endpoint_base_url=_CALLBACK_URL)
        raise ConnectionRefusedError("late refusal after attempt registered")

    with (
        override_settings(
            HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL,
            SIMULATE_LIVE_VIEW_ENABLED=True,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            side_effect=_start_then_refuse,
        ),
    ):
        response = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-a"], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY=idempotency_key,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 202, response.content
    run = environment.simulation_runs.get()
    _assert_unconfirmed_body(
        response.json(),
        environment=environment,
        run=run,
        idempotency_key=idempotency_key,
    )


@pytest.mark.parametrize(
    "timeout_error",
    [
        TimeoutError("temporal rpc timed out"),
        RPCError("deadline exceeded", RPCStatusCode.DEADLINE_EXCEEDED, b""),
        TemporalTimeoutError("timed out", type=None, last_heartbeat_details=()),
    ],
    ids=["timeout-error", "rpc-deadline-exceeded", "temporal-timeout"],
)
def test_t13_dispatch_timeout_keeps_rows_returns_202_unconfirmed_and_recovers(
    user, workspace, timeout_error
):
    environment = _ready_environment(user.organization, workspace)
    client = _authenticated_client(user)
    idempotency_key = f"t13-timeout-{uuid4().hex}"

    with (
        override_settings(
            HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL,
            SIMULATE_LIVE_VIEW_ENABLED=True,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            side_effect=timeout_error,
        ) as start_workflow,
    ):
        unconfirmed = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-a"], "trials": 2},
            format="json",
            HTTP_IDEMPOTENCY_KEY=idempotency_key,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert unconfirmed.status_code == 202, unconfirmed.content
    # Rows remain committed intact.
    run = environment.simulation_runs.get()
    unconfirmed_body = unconfirmed.json()
    _assert_unconfirmed_body(
        unconfirmed_body,
        environment=environment,
        run=run,
        idempotency_key=idempotency_key,
    )
    assert unconfirmed_body["trials"] == 2
    assert unconfirmed_body["total_calls"] == 2
    assert start_workflow.call_count == 1
    assert run.state == HostedHarnessJob.State.QUEUED
    assert run.test_execution.calls.count() == 2
    assert run.scenario_executions.count() == 2

    # Find-by-idempotency-key resolves the committed run cleanly.
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        found = client.get(
            f"/simulate/api/harness-environments/{environment.id}/runs/by-idempotency-key/",
            {"key": idempotency_key},
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert found.status_code == 200, found.content
    found_body = found.json()
    lookup_serializer = RunByIdempotencyKeyResponseSerializer(data=found_body)
    assert lookup_serializer.is_valid(), lookup_serializer.errors
    assert found_body == {
        "run_test_id": str(run.run_test_id),
        "test_execution_id": str(run.test_execution_id),
        "status": LiveRunStatus.QUEUED.value,
    }

    # Repeat POST with the exact same key and payload returns the existing run cleanly.
    with (
        override_settings(HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as repeat_start,
    ):
        repeated = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-a"], "trials": 2},
            format="json",
            HTTP_IDEMPOTENCY_KEY=idempotency_key,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        conflicting = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-a"], "trials": 3},
            format="json",
            HTTP_IDEMPOTENCY_KEY=idempotency_key,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert repeated.status_code == 202, repeated.content
    assert repeated.json()["job_id"] == str(run.id)
    assert repeated.json()["run_test_id"] == str(run.run_test_id)
    assert repeated.json()["test_execution_id"] == str(run.test_execution_id)
    assert repeat_start.call_count == 0
    assert environment.simulation_runs.count() == 1
    assert conflicting.status_code == 409


def test_by_idempotency_key_flag_off_org_workspace_isolation_and_viewer_access(
    user, workspace
):
    environment = _ready_environment(user.organization, workspace)
    other_environment = _ready_environment(user.organization, workspace)
    idempotency_key = f"scoped-key-{uuid4().hex}"
    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=["scenario-a"],
        trials=1,
        idempotency_key=idempotency_key,
    )
    client = _authenticated_client(user)
    url = (
        f"/simulate/api/harness-environments/{environment.id}/runs/by-idempotency-key/"
    )

    # Feature flag off -> 404 live_view_disabled even when run exists.
    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
    ):
        flag_off = client.get(
            url, {"key": idempotency_key}, HTTP_X_WORKSPACE_ID=str(workspace.id)
        )
    assert flag_off.status_code == 404
    assert flag_off.json()["code"] == "live_view_disabled"

    # Org allowlist enables lookup without global flag.
    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({str(user.organization.id)}),
    ):
        allowlisted = client.get(
            url, {"key": idempotency_key}, HTTP_X_WORKSPACE_ID=str(workspace.id)
        )
    assert allowlisted.status_code == 200
    assert allowlisted.json()["test_execution_id"] == str(run.test_execution_id)

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        # Missing / unknown query params -> 400.
        assert client.get(url, HTTP_X_WORKSPACE_ID=str(workspace.id)).status_code == 400
        assert (
            client.get(
                url,
                {"key": idempotency_key, "extra": "1"},
                HTTP_X_WORKSPACE_ID=str(workspace.id),
            ).status_code
            == 400
        )

        # Wrong environment in same org -> 404.
        wrong_env = client.get(
            f"/simulate/api/harness-environments/{other_environment.id}/runs/by-idempotency-key/",
            {"key": idempotency_key},
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        assert wrong_env.status_code == 404

        # Same org, different workspace -> 404.
        second_workspace = Workspace.no_workspace_objects.create(
            organization=user.organization,
            name=f"Other Workspace {uuid4().hex[:8]}",
            is_default=False,
            created_by=user,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=second_workspace,
        )
        cross_workspace = client.get(
            url,
            {"key": idempotency_key},
            HTTP_X_WORKSPACE_ID=str(second_workspace.id),
        )
        assert cross_workspace.status_code == 404

        # Cross-organization isolation -> 404.
        from accounts.models.organization_membership import OrganizationMembership
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        other_org = Organization.objects.create(name=f"Other Org {uuid4().hex[:6]}")
        other_user = User.objects.create_user(
            email=f"other-{uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other Org User",
            organization=other_org,
            organization_role=OrganizationRoles.OWNER,
        )
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=other_user,
            organization=other_org,
            defaults={
                "role": OrganizationRoles.OWNER,
                "level": Level.OWNER,
                "is_active": True,
            },
        )
        other_workspace = Workspace.no_workspace_objects.create(
            organization=other_org,
            name=f"Other Org WS {uuid4().hex[:8]}",
            is_default=True,
            created_by=other_user,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=other_user,
            workspace=other_workspace,
        )
        other_client = _authenticated_client(other_user)
        cross_org = other_client.get(
            url,
            {"key": idempotency_key},
            HTTP_X_WORKSPACE_ID=str(other_workspace.id),
        )
        assert cross_org.status_code == 404

        # Viewers in the same org + workspace are allowed to read.
        viewer = _viewer_client(user.organization, workspace)
        viewer_response = viewer.get(
            url, {"key": idempotency_key}, HTTP_X_WORKSPACE_ID=str(workspace.id)
        )
        assert viewer_response.status_code == 200, viewer_response.content
        assert viewer_response.json() == {
            "run_test_id": str(run.run_test_id),
            "test_execution_id": str(run.test_execution_id),
            "status": LiveRunStatus.QUEUED.value,
        }


@pytest.mark.parametrize(
    ("state", "cancel_requested_at", "cancel_confirmed_by", "failure", "expected"),
    [
        (HostedHarnessJob.State.QUEUED, None, "", None, LiveRunStatus.QUEUED),
        (HostedHarnessJob.State.PROVISIONING, None, "", None, LiveRunStatus.QUEUED),
        (HostedHarnessJob.State.RETRY_WAIT, None, "", None, LiveRunStatus.QUEUED),
        (HostedHarnessJob.State.RUNNING, None, "", None, LiveRunStatus.RUNNING),
        (HostedHarnessJob.State.FINALIZING, None, "", None, LiveRunStatus.RUNNING),
        (
            HostedHarnessJob.State.CLEANING_UP,
            datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
            "",
            None,
            LiveRunStatus.STOP_REQUESTED,
        ),
        (
            HostedHarnessJob.State.CLEANING_UP,
            datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
            HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED,
            None,
            LiveRunStatus.CLEANUP_FAILED,
        ),
        (
            HostedHarnessJob.State.CANCELED,
            datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
            HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT,
            None,
            LiveRunStatus.STOPPED,
        ),
        (
            HostedHarnessJob.State.CANCELED,
            datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
            HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_OPEN,
            None,
            LiveRunStatus.STOP_UNCONFIRMED,
        ),
        (
            HostedHarnessJob.State.CANCELED,
            datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
            HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED,
            None,
            LiveRunStatus.CLEANUP_FAILED,
        ),
        (
            HostedHarnessJob.State.CANCELED,
            datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
            "",
            None,
            LiveRunStatus.STOP_REQUESTED,
        ),
        (
            HostedHarnessJob.State.CANCELED,
            None,
            "",
            None,
            LiveRunStatus.STOP_UNCONFIRMED,
        ),
        (HostedHarnessJob.State.COMPLETED, None, "", None, LiveRunStatus.COMPLETED),
        (
            HostedHarnessJob.State.FAILED,
            None,
            "",
            {"domain": "agent", "code": "agent_error"},
            LiveRunStatus.FAILED,
        ),
        (
            HostedHarnessJob.State.FAILED,
            None,
            "",
            {"domain": "infrastructure", "code": "sandbox_disappeared"},
            LiveRunStatus.INTERRUPTED,
        ),
        (
            HostedHarnessJob.State.FAILED,
            None,
            "",
            {"domain": "connectivity", "code": "provider_rate_limited"},
            LiveRunStatus.INTERRUPTED,
        ),
    ],
)
def test_derive_live_run_status_covers_all_states(
    state, cancel_requested_at, cancel_confirmed_by, failure, expected
):
    job = SimpleNamespace(
        state=state,
        cancel_requested_at=cancel_requested_at,
        cancel_confirmed_by=cancel_confirmed_by,
        failure=failure,
    )
    assert derive_live_run_status(job) == expected


def _mock_temporal_client(describe_side_effect_by_workflow: dict[str, object]):
    """Build a mock Temporal client whose handle.describe() uses per-workflow behaviors."""
    mock_client = MagicMock()

    def _get_workflow_handle(workflow_id: str):
        handle = MagicMock()
        outcome = describe_side_effect_by_workflow[workflow_id]
        if isinstance(outcome, BaseException):
            handle.describe = AsyncMock(side_effect=outcome)
        else:
            handle.describe = AsyncMock(return_value=outcome)
        return handle

    mock_client.get_workflow_handle.side_effect = _get_workflow_handle
    return mock_client


def test_sweeper_redispatches_queued_orphan_after_two_minutes_and_skips_fresh_or_running(
    user, workspace
):
    frozen_start = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    environment = _ready_environment(user.organization, workspace)

    with patch("django.utils.timezone.now", return_value=frozen_start):
        orphan_run, _ = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-a"],
            trials=1,
            idempotency_key="orphan-run",
        )
        running_workflow_run, _ = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-b"],
            trials=1,
            idempotency_key="running-wf-run",
        )
        canceled_queued_run, _ = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-a"],
            trials=1,
            idempotency_key="canceled-queued-run",
        )
        HostedHarnessJob.no_workspace_objects.filter(id=canceled_queued_run.id).update(
            cancel_requested_at=frozen_start,
            updated_at=frozen_start,
        )

    # Just before the 2-minute threshold: nothing is swept and Temporal is untouched.
    before_cutoff = frozen_start + ORPHAN_QUEUED_RUN_GRACE - timedelta(seconds=1)
    with (
        override_settings(
            HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL,
            SIMULATE_LIVE_VIEW_ENABLED=True,
        ),
        patch("django.utils.timezone.now", return_value=before_cutoff),
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running"
        ) as describe_running,
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start_workflow,
    ):
        early_counts = sweep_orphaned_queued_runs()

    assert early_counts == {
        "checked": 0,
        "dispatched": 0,
        "already_running": 0,
        "skipped": 0,
        "errors": 0,
    }
    describe_running.assert_not_called()
    start_workflow.assert_not_called()

    # Past 2 minutes: orphan gets re-dispatched, already-running workflow is a no-op,
    # canceled-requested queued run is ignored.
    after_cutoff = frozen_start + ORPHAN_QUEUED_RUN_GRACE + timedelta(seconds=1)
    mock_client = _mock_temporal_client(
        {
            f"hosted-harness-{orphan_run.id}": RPCError(
                "workflow not found", RPCStatusCode.NOT_FOUND, b""
            ),
            f"hosted-harness-{running_workflow_run.id}": SimpleNamespace(
                status=WorkflowExecutionStatus.RUNNING
            ),
        }
    )
    with (
        override_settings(
            HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL,
            SIMULATE_LIVE_VIEW_ENABLED=True,
        ),
        patch("django.utils.timezone.now", return_value=after_cutoff),
        patch(
            "tfc.temporal.common.client.get_client",
            new=AsyncMock(return_value=mock_client),
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start_workflow,
    ):
        counts = sweep_orphaned_queued_runs()

    assert counts == {
        "checked": 2,
        "dispatched": 1,
        "already_running": 1,
        "skipped": 0,
        "errors": 0,
    }
    retry_cfg = orphan_run.payload["retry"]
    start_workflow.assert_called_once_with(
        str(orphan_run.id),
        _CALLBACK_URL,
        retry_cfg["max_infrastructure_attempts"],
        retry_cfg["initial_backoff_seconds"],
        retry_cfg["max_backoff_seconds"],
    )


def test_sweeper_isolates_per_job_errors_and_handles_missing_public_base_url(
    user, workspace
):
    frozen_start = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    environment = _ready_environment(user.organization, workspace)

    with patch("django.utils.timezone.now", return_value=frozen_start):
        first_run, _ = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-a"],
            trials=1,
            idempotency_key="sweep-err-1",
        )
        second_run, _ = create_selected_harness_run(
            environment,
            scenario_keys=["scenario-b"],
            trials=1,
            idempotency_key="sweep-err-2",
        )

    after_cutoff = frozen_start + ORPHAN_QUEUED_RUN_GRACE + timedelta(minutes=1)

    # Missing HARNESS_PUBLIC_BASE_URL exits cleanly without dispatching.
    with (
        override_settings(HARNESS_PUBLIC_BASE_URL=""),
        patch("django.utils.timezone.now", return_value=after_cutoff),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start_workflow,
    ):
        no_url_counts = sweep_orphaned_queued_runs()
    assert no_url_counts == {
        "checked": 0,
        "dispatched": 0,
        "already_running": 0,
        "skipped": 0,
        "errors": 0,
    }
    start_workflow.assert_not_called()

    # Error describing first job must not block sweeping the second job.
    mock_client = _mock_temporal_client(
        {
            f"hosted-harness-{first_run.id}": RPCError(
                "temporal unavailable", RPCStatusCode.UNAVAILABLE, b""
            ),
            f"hosted-harness-{second_run.id}": RPCError(
                "workflow not found", RPCStatusCode.NOT_FOUND, b""
            ),
        }
    )
    with (
        override_settings(
            HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL,
            SIMULATE_LIVE_VIEW_ENABLED=True,
        ),
        patch("django.utils.timezone.now", return_value=after_cutoff),
        patch(
            "tfc.temporal.common.client.get_client",
            new=AsyncMock(return_value=mock_client),
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start_workflow,
    ):
        counts = sweep_orphaned_queued_runs()

    assert counts == {
        "checked": 2,
        "dispatched": 1,
        "already_running": 0,
        "skipped": 0,
        "errors": 1,
    }
    assert start_workflow.call_count == 1
    assert start_workflow.call_args.args[0] == str(second_run.id)


def test_queued_orphan_sweeper_is_registered_in_temporal_schedules_and_worker():
    from simulate.tasks.hosted_harness_submit import (
        sweep_orphaned_queued_harness_runs,
    )
    from tfc.temporal.common import registry
    from tfc.temporal.drop_in.decorator import _ACTIVITY_WRAPPERS
    from tfc.temporal.schedules import ALL_SCHEDULES

    (config,) = [
        schedule
        for schedule in ALL_SCHEDULES
        if schedule.schedule_id == "sweep-orphaned-queued-harness-runs"
    ]
    assert (config.activity_name, config.interval_seconds, config.queue) == (
        sweep_orphaned_queued_harness_runs._activity_name,
        60,
        "default",
    )
    assert sweep_orphaned_queued_harness_runs._metadata["max_retries"] == 0
    assert "simulate.tasks.hosted_harness_submit" in registry.TEMPORAL_ACTIVITY_MODULES
    activities = registry.get_activities_for_queue("default")
    assert _ACTIVITY_WRAPPERS["sweep_orphaned_queued_harness_runs"] in activities

    with patch(
        "simulate.services.harness_submit.sweep_orphaned_queued_runs",
        return_value={
            "checked": 0,
            "dispatched": 0,
            "already_running": 0,
            "skipped": 0,
            "errors": 0,
        },
    ) as sweep_mock:
        result = sweep_orphaned_queued_harness_runs._original_func()
    assert result["dispatched"] == 0
    sweep_mock.assert_called_once_with()


@pytest.mark.parametrize(
    "dispatch_error",
    [
        RuntimeError("unexpected workflow dispatch error"),
        TimeoutError("temporal rpc timed out"),
        ConnectionRefusedError("connection refused"),
    ],
    ids=["unrecognized-runtime-error", "timeout-error", "connection-refused"],
)
def test_flag_off_dispatch_error_preserves_legacy_503_response(
    user, workspace, dispatch_error
):
    environment = _ready_environment(user.organization, workspace)
    client = _authenticated_client(user)
    idempotency_key = f"flag-off-dispatch-{uuid4().hex}"

    with (
        override_settings(
            HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL,
            SIMULATE_LIVE_VIEW_ENABLED=False,
            SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            side_effect=dispatch_error,
        ),
    ):
        response = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-a"], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY=idempotency_key,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 503, response.content
    assert response.json() == {"detail": "Hosted harness scheduler is unavailable"}
    run = environment.simulation_runs.get()
    assert run.state == HostedHarnessJob.State.FAILED
    assert (run.failure or {}).get("code") == "scheduler_unavailable"


def test_flag_on_unrecognized_dispatch_error_includes_committed_run_ids(
    user, workspace
):
    environment = _ready_environment(user.organization, workspace)
    client = _authenticated_client(user)
    idempotency_key = f"flag-on-unrecognized-{uuid4().hex}"

    with (
        override_settings(
            HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL,
            SIMULATE_LIVE_VIEW_ENABLED=True,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            side_effect=RuntimeError("unexpected workflow dispatch error"),
        ),
    ):
        response = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-a"], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY=idempotency_key,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 202, response.content
    run = environment.simulation_runs.get()
    _assert_unconfirmed_body(
        response.json(),
        environment=environment,
        run=run,
        idempotency_key=idempotency_key,
    )


@pytest.mark.django_db
def test_sweep_orphaned_queued_runs_dark_launch_gated_by_flag_and_org_allowlist(
    organization, workspace, user
):
    """Orphaned-run sweep returns early with 0 dispatches when flag is off, and respects org allowlist."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.utils import timezone

    from tfc.middleware.workspace_context import workspace_context

    other_org = Organization.objects.create(
        name="Sweep Other Org", display_name="Sweep Other Org"
    )
    other_ws = Workspace.objects.create(
        name="Sweep Other WS", organization=other_org, created_by=user
    )
    frozen_start = timezone.now() - ORPHAN_QUEUED_RUN_GRACE - timedelta(minutes=2)
    with workspace_context(workspace, organization=organization):
        env_a = _ready_environment(organization, workspace)
        with patch("django.utils.timezone.now", return_value=frozen_start):
            run_a, _ = create_selected_harness_run(
                env_a,
                scenario_keys=["scenario-a"],
                trials=1,
                idempotency_key=f"f2-orphan-a-{uuid4().hex}",
                apply_policy=False,
            )
    with workspace_context(other_ws, organization=other_org):
        env_b = _ready_environment(other_org, other_ws)
        with patch("django.utils.timezone.now", return_value=frozen_start):
            run_b, _ = create_selected_harness_run(
                env_b,
                scenario_keys=["scenario-a"],
                trials=1,
                idempotency_key=f"f2-orphan-b-{uuid4().hex}",
                apply_policy=False,
            )
    HostedHarnessJob.no_workspace_objects.filter(id__in=[run_a.id, run_b.id]).update(
        updated_at=frozen_start
    )

    # Flag completely OFF -> 0 queries, 0 dispatches
    with (
        override_settings(
            HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL,
            SIMULATE_LIVE_VIEW_ENABLED=False,
            SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start_off,
        CaptureQueriesContext(connection) as off_queries,
    ):
        counts_off = sweep_orphaned_queued_runs()

    assert counts_off == {
        "checked": 0,
        "dispatched": 0,
        "already_running": 0,
        "skipped": 0,
        "errors": 0,
    }
    assert len(off_queries) == 0
    start_off.assert_not_called()

    # Org allowlist enables ONLY organization (run_a), leaving other_org (run_b) untouched
    with (
        override_settings(
            HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL,
            SIMULATE_LIVE_VIEW_ENABLED=False,
            SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({str(organization.id)}),
        ),
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start_allowlist,
    ):
        counts_allow = sweep_orphaned_queued_runs()

    assert counts_allow["checked"] == 1
    assert counts_allow["dispatched"] == 1
    start_allowlist.assert_called_once()
    assert start_allowlist.call_args.args[0] == str(run_a.id)


@pytest.mark.django_db
def test_create_selected_harness_run_unexpected_error_returns_503_when_live_view_flag_off(
    user, workspace
):
    """Preserve origin/dev catch-all 503 when SIMULATE_LIVE_VIEW_ENABLED is OFF."""
    environment = _ready_environment(user.organization, workspace)
    client = _authenticated_client(user)
    idempotency_key = f"f3-flag-off-503-{uuid4().hex}"

    with (
        override_settings(
            HARNESS_PUBLIC_BASE_URL=_CALLBACK_URL,
            SIMULATE_LIVE_VIEW_ENABLED=False,
            SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
        ),
        patch(
            "simulate.services.hosted_harness.create_selected_harness_run",
            side_effect=RuntimeError("unexpected creation error"),
        ),
    ):
        response = client.post(
            f"/simulate/api/harness-environments/{environment.id}/run/",
            {"scenario_ids": ["scenario-a"], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY=idempotency_key,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 503
    assert response.json() == {"detail": "Hosted harness scheduler is unavailable"}
