"""Regression and TDD coverage for LV-B8 (B15, B16, B18, B19; T9, T10, T11)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import structlog
from asgiref.sync import sync_to_async
from django.db import DatabaseError
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from simulate.models import (
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessJob,
    RunStopRecord,
    RunTest,
    TestExecution,
)
from simulate.serializers.harness_job import RunStopSerializer
from simulate.services.harness_cancel import (
    CLEANUP_GRACE,
    CLEANUP_RETRY_WINDOW,
    PROVIDER_CHECK_WINDOW,
    Confirmation,
    ProviderCalls,
    ProviderCallsActive,
    cancel_status,
    cleanup_retry_exhausted,
    confirm_cancel,
    record_overdue_cleanup_failure,
    stop_histories,
    stop_history,
    stop_kind,
    stop_summary,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    create_hosted_job,
    delete_environment,
    register_attempt,
    request_cancellation,
)
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    LaunchCancelledError,
    SandboxNotFoundError,
    check_launch_cancelled,
    launch_cancellation_scope,
)
from simulate.services.hosted_harness_ingestion import ingest_manifest
from simulate.tasks.hosted_harness_cancel import (
    confirm_hosted_harness_provider_cancel,
    deferred_cancel_hosted_harness_job,
    schedule_deferred_harness_cancel,
)
from simulate.temporal.activities import hosted_harness_gateway as gateway_activities
from simulate.temporal.constants import (
    HOSTED_HARNESS_CLEANUP_RETRY_WINDOW_MINUTES,
    HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS,
    QUEUE_DEFAULT,
    QUEUE_RUNNER,
)
from simulate.temporal.types.hosted_harness_gateway import (
    DeferredHostedHarnessCancelInput,
    HostedHarnessAttemptInput,
    HostedHarnessGatewayInput,
    HostedHarnessLaunchOutput,
    HostedHarnessPollOutput,
)
from simulate.temporal.workflows.hosted_harness_gateway_workflow import (
    DeferredHostedHarnessCancelWorkflow,
    HostedHarnessGatewayWorkflow,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload
from simulate.tests.test_harness_agent_versions import (  # noqa: F401 - fixture
    scheduled as scheduled,
)
from simulate.tests.test_harness_cancel import (
    _LIVEKIT,
    _PHONE,
    _RETELL,
    _VAPI,
    _VAPI_PHONE,
    _canceled,
)
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_rerun_calls_in_run import (  # noqa: F401 - fixtures
    calls as calls,
)
from simulate.tests.test_rerun_calls_in_run import (
    finished_run as finished_run,
)
from simulate.tests.test_rerun_calls_in_run import (
    workflow as workflow,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("readiness_on")]

_T0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)


def _gateway_input(job_id: str) -> HostedHarnessGatewayInput:
    return HostedHarnessGatewayInput(
        job_id=job_id,
        endpoint_base_url="https://example.test",
        max_infrastructure_attempts=2,
        initial_backoff_seconds=1,
        max_backoff_seconds=2,
    )


class TestStopKindResolutionT9:
    """B15 / T9: connector is checked before source kind."""

    @pytest.mark.parametrize("source", ["github", "archive"])
    @pytest.mark.parametrize(
        ("agent", "expected_provider"),
        [
            (_VAPI, "Vapi"),
            (_RETELL, "Retell"),
        ],
    )
    def test_code_agent_with_provider_connector_resolves_to_provider_and_schedules_check(
        self,
        user,
        workspace,
        storage,
        django_capture_on_commit_callbacks,
        source,
        agent,
        expected_provider,
    ):
        job = _canceled(
            user,
            workspace,
            storage,
            f"t9-{source}-{agent['connector']}",
            agent=agent,
            source=source,
        )

        assert stop_kind(job.payload) == RunStopRecord.Kind.PROVIDER
        summary = stop_summary(job)
        assert summary is not None
        assert summary["kind"] == RunStopRecord.Kind.PROVIDER
        assert summary["provider"] == expected_provider

        with (
            patch(
                "simulate.tasks.hosted_harness_cancel.schedule_provider_call_check"
            ) as schedule,
            django_capture_on_commit_callbacks(execute=True),
        ):
            confirm_cancel(job)

        schedule.assert_called_once_with(str(job.id))
        job.refresh_from_db()
        assert job.cancel_confirmed_by == ""
        assert cancel_status(job) == RunStopRecord.Status.REQUESTED

    @pytest.mark.parametrize("source", ["github", "archive"])
    def test_code_agent_with_phone_telephony_resolves_to_provider(
        self, user, workspace, storage, source
    ):
        job = _canceled(
            user,
            workspace,
            storage,
            f"t9-phone-{source}",
            agent=_VAPI_PHONE,
            source=source,
        )

        assert stop_kind(job.payload) == RunStopRecord.Kind.PROVIDER
        confirm_cancel(job)
        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.PROVIDER_CALL_ENDED

    @pytest.mark.parametrize("source", ["github", "archive"])
    @pytest.mark.parametrize(
        "agent",
        [
            None,
            {"connector": "auto"},
            {"connector": "hosted_agent"},
            {"connector": "mcp_client"},
            {"connector": "http"},
        ],
    )
    def test_sandbox_source_without_provider_connector_resolves_to_sandbox(
        self, user, workspace, storage, source, agent
    ):
        suffix = (agent or {}).get("connector") or "none"
        job = _canceled(
            user,
            workspace,
            storage,
            f"t9-sbx-{source}-{suffix}",
            agent=agent,
            source=source,
        )

        assert stop_kind(job.payload) == RunStopRecord.Kind.SANDBOX
        summary = stop_summary(job)
        assert summary is not None
        assert summary["kind"] == RunStopRecord.Kind.SANDBOX
        assert summary["provider"] is None

        confirm_cancel(job)
        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.SANDBOX_ABSENT

    def test_livekit_with_github_source_schedules_provider_room_check(
        self, user, workspace, storage, django_capture_on_commit_callbacks
    ):
        job = _canceled(
            user, workspace, storage, "t9-lk-gh", agent=_LIVEKIT, source="github"
        )

        assert stop_kind(job.payload) == RunStopRecord.Kind.SANDBOX
        summary = stop_summary(job)
        assert summary is not None
        assert summary["provider"] == "LiveKit"

        with (
            patch(
                "simulate.tasks.hosted_harness_cancel.schedule_provider_call_check"
            ) as schedule,
            django_capture_on_commit_callbacks(execute=True),
        ):
            confirm_cancel(job)

        schedule.assert_called_once_with(str(job.id))

    @pytest.mark.parametrize(
        "agent",
        [{"connector": "http"}, {"connector": "remote"}, {}],
    )
    def test_remote_endpoint_resolves_to_endpoint_and_is_never_confirmed(
        self, user, workspace, storage, django_capture_on_commit_callbacks, agent
    ):
        suffix = agent.get("connector") or "empty"
        job = _canceled(
            user,
            workspace,
            storage,
            f"t9-ep-{suffix}",
            agent=agent,
            source="remote",
        )

        assert stop_kind(job.payload) == RunStopRecord.Kind.ENDPOINT
        summary = stop_summary(job)
        assert summary is not None
        assert summary["kind"] == RunStopRecord.Kind.ENDPOINT
        assert summary["provider"] is None

        with (
            patch(
                "simulate.tasks.hosted_harness_cancel.schedule_provider_call_check"
            ) as schedule,
            django_capture_on_commit_callbacks(execute=True),
        ):
            confirm_cancel(job)

        schedule.assert_not_called()
        job.refresh_from_db()
        assert job.cancel_confirmed_at is None
        assert job.cancel_confirmed_by == ""
        assert cancel_status(job) == RunStopRecord.Status.REQUESTED
        assert _PHONE["connector"] == "phone"


class TestStopHistoryPersistenceT10:
    """B16 / T10: RunStopRecord persists across resume, rerun, and repeated stops."""

    def test_stop_history_survives_resume_and_second_stop_newest_first(
        self,
        auth_client,
        finished_run,
        calls,  # noqa: F811
        workflow,  # noqa: F811
    ):
        job = finished_run
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.RUNNING,
            current_stage="running",
            cancel_requested_at=None,
            cancel_confirmed_at=None,
            cancel_confirmed_by="",
        )
        TestExecution.no_workspace_objects.filter(id=job.test_execution_id).update(
            status=TestExecution.ExecutionStatus.RUNNING
        )
        job.refresh_from_db()

        # First stop at T0, confirmed at T0 + 1m.
        with patch("django.utils.timezone.now", return_value=_T0):
            request_cancellation(job, "user_canceled")
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.CANCELED
        )
        TestExecution.no_workspace_objects.filter(id=job.test_execution_id).update(
            status=TestExecution.ExecutionStatus.CANCELLED
        )
        job.refresh_from_db()
        with patch(
            "django.utils.timezone.now", return_value=_T0 + timedelta(minutes=1)
        ):
            confirm_cancel(job)

        job.refresh_from_db()
        history_after_first = stop_history(job)
        assert len(history_after_first) == 1
        assert history_after_first[0]["status"] == RunStopRecord.Status.CONFIRMED
        assert history_after_first[0]["confirmed_by"] == Confirmation.SANDBOX_ABSENT
        assert history_after_first[0]["requested_at"] == _T0.isoformat()

        # Resume in place: clears HostedHarnessJob.cancel_* fields, preserves RunStopRecord.
        resumed = auth_client.post(
            f"/simulate/test-executions/{job.test_execution_id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "unfinished_only": True},
            format="json",
        )
        assert resumed.status_code == 202, resumed.content

        job.refresh_from_db()
        assert job.cancel_requested_at is None
        assert job.cancel_confirmed_at is None
        assert job.cancel_confirmed_by == ""
        assert stop_summary(job) is None

        history_after_resume = stop_history(job)
        assert len(history_after_resume) == 1
        assert history_after_resume[0] == history_after_first[0]
        assert stop_histories([job.test_execution_id]) == {
            str(job.test_execution_id): history_after_first
        }

        # Second stop at T0 + 5m, cleanup_failed at T0 + 16m.
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.RUNNING,
            current_stage="running",
        )
        job.refresh_from_db()
        t_second = _T0 + timedelta(minutes=5)
        with patch("django.utils.timezone.now", return_value=t_second):
            request_cancellation(job, "user_canceled")

        attempt = job.attempts.order_by("-attempt_number").first()
        assert attempt is not None
        with patch(
            "django.utils.timezone.now", return_value=t_second + timedelta(minutes=11)
        ):
            assert record_overdue_cleanup_failure(attempt.id) is True

        history_after_second = stop_history(job)
        assert len(history_after_second) == 2
        # Newest first: second stop (cleanup_failed), then first stop (confirmed).
        assert history_after_second[0]["status"] == RunStopRecord.Status.CLEANUP_FAILED
        assert history_after_second[0]["confirmed_by"] == Confirmation.CLEANUP_FAILED
        assert history_after_second[0]["requested_at"] == t_second.isoformat()
        assert history_after_second[1] == history_after_first[0]

        for entry in history_after_second:
            serializer = RunStopSerializer(data=entry)
            assert serializer.is_valid(), serializer.errors

    def test_repeated_request_cancellation_while_cleaning_up_is_idempotent(
        self, organization
    ):
        job, _ = create_hosted_job(
            organization, hosted_job_payload(), idempotency_key="t10-idempotent"
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
        job.refresh_from_db()

        with patch("django.utils.timezone.now", return_value=_T0):
            request_cancellation(job, "user_canceled")

        # Repeated cancel request 30s later must not reset cancel_requested_at or duplicate rows.
        with patch(
            "django.utils.timezone.now", return_value=_T0 + timedelta(seconds=30)
        ):
            request_cancellation(job, "user_canceled")

        job.refresh_from_db()
        assert job.cancel_requested_at == _T0
        assert RunStopRecord.no_workspace_objects.filter(job=job).count() == 1

        # Once cleanup_failed is recorded at +11m, a retry calling request_cancellation keeps it.
        attempt = register_attempt(
            job.id, endpoint_base_url="https://example.test", provider_ref="sbx-1"
        ).attempt
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.CLEANING_UP,
            cancel_requested_at=_T0,
        )
        with patch(
            "django.utils.timezone.now", return_value=_T0 + timedelta(minutes=11)
        ):
            assert record_overdue_cleanup_failure(attempt.id) is True
        with patch(
            "django.utils.timezone.now", return_value=_T0 + timedelta(minutes=12)
        ):
            request_cancellation(job, "user_canceled")

        job.refresh_from_db()
        assert job.cancel_requested_at == _T0
        assert job.cancel_confirmed_by == Confirmation.CLEANUP_FAILED
        assert RunStopRecord.no_workspace_objects.filter(job=job).count() == 1

    def test_provider_unchecked_reason_persisted_on_stop_record(
        self, user, workspace, storage
    ):
        job = _canceled(
            user, workspace, storage, "t10-unchecked", agent=_VAPI, source="github"
        )
        RunStopRecord.no_workspace_objects.filter(job=job).delete()
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.RUNNING,
            cancel_requested_at=None,
            cancel_confirmed_at=None,
            cancel_confirmed_by="",
        )
        job.refresh_from_db()
        with patch("django.utils.timezone.now", return_value=_T0):
            request_cancellation(job, "user_canceled")
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.CANCELED
        )

        with (
            patch(
                "simulate.services.harness_cancel.provider_calls",
                return_value=ProviderCalls.NO_KEY,
            ),
            patch(
                "django.utils.timezone.now", return_value=_T0 + timedelta(seconds=10)
            ),
        ):
            result = confirm_hosted_harness_provider_cancel._original_func(str(job.id))

        assert result["confirmed"] is False
        [record] = stop_history(job)
        assert record["status"] == RunStopRecord.Status.UNCONFIRMED
        assert record["kind"] == RunStopRecord.Kind.PROVIDER
        assert record["provider"] == "Vapi"
        assert record["confirmed_by"] == Confirmation.PROVIDER_UNCHECKED
        assert record["reason"] == RunStopRecord.UncheckedReason.NO_KEY
        serializer = RunStopSerializer(data=record)
        assert serializer.is_valid(), serializer.errors

    def test_stop_history_legacy_fallback_when_no_stop_records_exist(
        self, user, workspace, storage
    ):
        job = _canceled(user, workspace, storage, "t10-legacy", source="github")
        RunStopRecord.no_workspace_objects.filter(job=job).delete()

        history = stop_history(job)
        assert len(history) == 1
        assert history[0] == stop_summary(job)

    def test_legacy_confirmed_stop_without_record_survives_resume_and_second_stop(
        self,
        auth_client,
        finished_run,
        calls,  # noqa: F811
        workflow,  # noqa: F811
    ):
        job = finished_run
        t1 = _T0
        t1_confirmed = _T0 + timedelta(seconds=12)
        t2 = _T0 + timedelta(minutes=8)

        RunStopRecord.no_workspace_objects.filter(job=job).delete()
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.CANCELED,
            cancel_requested_at=t1,
            cancel_reason="user_canceled",
            cancel_confirmed_at=t1_confirmed,
            cancel_confirmed_by=Confirmation.PROVIDER_CALL_ENDED,
            terminal_at=t1_confirmed,
        )
        TestExecution.no_workspace_objects.filter(id=job.test_execution_id).update(
            status=TestExecution.ExecutionStatus.CANCELLED
        )
        job.refresh_from_db()
        assert RunStopRecord.no_workspace_objects.filter(job=job).count() == 0

        resumed = auth_client.post(
            f"/simulate/test-executions/{job.test_execution_id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "unfinished_only": True},
            format="json",
        )
        assert resumed.status_code == 202, resumed.content

        job.refresh_from_db()
        assert job.cancel_requested_at is None
        assert job.cancel_confirmed_at is None
        assert job.cancel_confirmed_by == ""
        assert stop_summary(job) is None
        assert RunStopRecord.no_workspace_objects.filter(job=job).count() == 1

        after_resume = stop_history(job)
        assert len(after_resume) == 1
        assert after_resume[0]["status"] == RunStopRecord.Status.CONFIRMED
        assert after_resume[0]["requested_at"] == t1.isoformat()
        assert after_resume[0]["confirmed_at"] == t1_confirmed.isoformat()
        assert after_resume[0]["confirmed_by"] == Confirmation.PROVIDER_CALL_ENDED

        with patch("django.utils.timezone.now", return_value=t2):
            request_cancellation(job, "user_canceled")

        job.refresh_from_db()
        both = stop_history(job)
        assert len(both) == 2
        assert RunStopRecord.no_workspace_objects.filter(job=job).count() == 2
        assert both[0]["requested_at"] == t2.isoformat()
        assert both[0]["status"] == RunStopRecord.Status.REQUESTED
        assert both[0]["confirmed_at"] is None
        assert both[1]["requested_at"] == t1.isoformat()
        assert both[1]["status"] == RunStopRecord.Status.CONFIRMED
        assert both[1]["confirmed_at"] == t1_confirmed.isoformat()
        assert both[1]["confirmed_by"] == Confirmation.PROVIDER_CALL_ENDED
        for entry in both:
            serializer = RunStopSerializer(data=entry)
            assert serializer.is_valid(), serializer.errors


class TestThresholdsAndBoundedCleanupT11:
    """B18 / T11: 5m provider unconfirmed, 10m cleanup_failed, 30m retry cap + alert."""

    def test_five_minute_provider_unconfirmed_threshold_time_frozen(
        self, user, workspace, storage
    ):
        assert PROVIDER_CHECK_WINDOW == timedelta(minutes=5)
        job = _canceled(
            user, workspace, storage, "t11-5m", agent=_VAPI, source="github"
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            cancel_requested_at=_T0
        )

        with (
            patch(
                "simulate.services.harness_cancel.provider_calls",
                return_value=ProviderCalls.ACTIVE,
            ),
            patch(
                "django.utils.timezone.now",
                return_value=_T0 + timedelta(minutes=4, seconds=59),
            ),
            pytest.raises(ProviderCallsActive),
        ):
            confirm_hosted_harness_provider_cancel._original_func(str(job.id))

        job.refresh_from_db()
        assert cancel_status(job) == RunStopRecord.Status.REQUESTED

        with (
            patch(
                "simulate.services.harness_cancel.provider_calls",
                return_value=ProviderCalls.ACTIVE,
            ),
            patch(
                "django.utils.timezone.now",
                return_value=_T0 + timedelta(minutes=5, seconds=1),
            ),
        ):
            result = confirm_hosted_harness_provider_cancel._original_func(str(job.id))

        assert result["confirmed"] is False
        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.PROVIDER_CALL_OPEN
        assert cancel_status(job) == RunStopRecord.Status.UNCONFIRMED

    def test_ten_minute_cleanup_failed_and_thirty_minute_cap_with_alert_time_frozen(
        self, user, workspace, storage
    ):
        assert CLEANUP_GRACE == timedelta(minutes=10)
        assert CLEANUP_RETRY_WINDOW == timedelta(minutes=30)
        assert HOSTED_HARNESS_CLEANUP_RETRY_WINDOW_MINUTES == 30

        job = _canceled(user, workspace, storage, "t11-30m", source="github")
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.CLEANING_UP,
            cancel_requested_at=_T0,
        )
        attempt = job.attempts.get(attempt_number=job.current_attempt_number)

        with patch(
            "django.utils.timezone.now",
            return_value=_T0 + timedelta(minutes=9, seconds=59),
        ):
            assert record_overdue_cleanup_failure(attempt.id) is False
            assert cleanup_retry_exhausted(attempt.id) is False

        with patch(
            "django.utils.timezone.now",
            return_value=_T0 + timedelta(minutes=10),
        ):
            assert record_overdue_cleanup_failure(attempt.id) is True
            assert cleanup_retry_exhausted(attempt.id) is False
        job.refresh_from_db()
        assert cancel_status(job) == RunStopRecord.Status.CLEANUP_FAILED

        with patch(
            "django.utils.timezone.now",
            return_value=_T0 + timedelta(minutes=29, seconds=59),
        ):
            assert cleanup_retry_exhausted(attempt.id) is False

        with (
            structlog.testing.capture_logs() as captured,
            patch(
                "django.utils.timezone.now",
                return_value=_T0 + timedelta(minutes=30),
            ),
        ):
            assert cleanup_retry_exhausted(attempt.id) is True

        alerts = [
            entry
            for entry in captured
            if entry.get("event") == "hosted_harness_cleanup_retry_exhausted"
        ]
        assert len(alerts) == 1
        assert alerts[0]["log_level"] == "warning"
        assert alerts[0]["alert"] is True
        assert alerts[0]["job_id"] == str(job.id)
        assert alerts[0]["cleanup_retry_window_minutes"] == 30

    @pytest.mark.django_db(transaction=True)
    def test_cancel_activity_stops_retrying_at_thirty_minutes(self, organization):
        job, _ = create_hosted_job(
            organization, hosted_job_payload(), idempotency_key="t11-act-30m"
        )
        attempt = register_attempt(
            job.id, endpoint_base_url="https://example.test", provider_ref="sbx-stuck"
        ).attempt
        with patch("django.utils.timezone.now", return_value=_T0):
            request_cancellation(job, "user_canceled")

        class FailingGateway:
            def __init__(self, *, require_provider=True):
                pass

            def cancel(self, *_args, **_kwargs):
                raise HostedHarnessError(
                    "sandbox_cleanup_unverified", "still present", retryable=True
                )

        with (
            patch(
                "simulate.services.hosted_harness_gateway.HostedHarnessGateway",
                FailingGateway,
            ),
            patch(
                "django.utils.timezone.now",
                return_value=_T0 + timedelta(minutes=11),
            ),
        ):
            mid = asyncio.run(
                gateway_activities.cancel_hosted_harness_attempt(
                    HostedHarnessAttemptInput(attempt_id=str(attempt.id))
                )
            )
        assert mid == HostedHarnessPollOutput(done=False, state="cleaning_up")
        job.refresh_from_db()
        assert cancel_status(job) == RunStopRecord.Status.CLEANUP_FAILED

        with (
            patch(
                "simulate.services.hosted_harness_gateway.HostedHarnessGateway",
                FailingGateway,
            ),
            structlog.testing.capture_logs() as captured,
            patch(
                "django.utils.timezone.now",
                return_value=_T0 + timedelta(minutes=30),
            ),
        ):
            final = asyncio.run(
                gateway_activities.cancel_hosted_harness_attempt(
                    HostedHarnessAttemptInput(attempt_id=str(attempt.id))
                )
            )

        assert final == HostedHarnessPollOutput(
            done=True, state=HostedHarnessJob.State.CANCELED
        )
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.CANCELED
        assert job.cancel_confirmed_by == Confirmation.CLEANUP_FAILED
        assert any(
            entry.get("event") == "hosted_harness_cleanup_retry_exhausted"
            and entry.get("alert") is True
            for entry in captured
        )

    @pytest.mark.asyncio
    async def test_workflow_cleanup_retry_loop_stops_at_thirty_minutes_and_alerts(
        self, temporal_test_server_options, caplog
    ):
        class StuckCleanupActivities:
            def __init__(self) -> None:
                self.cancel_calls = 0

            @activity.defn(name="launch_hosted_harness_job")
            async def launch(
                self, _input: HostedHarnessGatewayInput
            ) -> HostedHarnessLaunchOutput:
                return HostedHarnessLaunchOutput(attempt_id="attempt-stuck")

            @activity.defn(name="poll_hosted_harness_attempt")
            async def poll(
                self, _input: HostedHarnessAttemptInput
            ) -> HostedHarnessPollOutput:
                return HostedHarnessPollOutput(
                    done=False, state="cleaning_up", cancel_requested=True
                )

            @activity.defn(name="cancel_hosted_harness_attempt")
            async def cancel(
                self, _input: HostedHarnessAttemptInput
            ) -> HostedHarnessPollOutput:
                self.cancel_calls += 1
                return HostedHarnessPollOutput(done=False, state="cleaning_up")

        acts = StuckCleanupActivities()
        with caplog.at_level("WARNING"):
            async with await WorkflowEnvironment.start_time_skipping(
                **temporal_test_server_options
            ) as env:
                async with Worker(
                    env.client,
                    task_queue=QUEUE_RUNNER,
                    workflows=[HostedHarnessGatewayWorkflow],
                    activities=[acts.launch, acts.poll, acts.cancel],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ):
                    result = await env.client.execute_workflow(
                        HostedHarnessGatewayWorkflow.run,
                        _gateway_input("job-stuck-cleanup"),
                        id=f"hosted-stuck-cleanup-{uuid.uuid4()}",
                        task_queue=QUEUE_RUNNER,
                    )

        assert result.state == "cleaning_up"
        # 30 minutes at 15s intervals = 120 intervals + initial attempt = 121 bounded attempts.
        assert acts.cancel_calls == 121
        assert "hosted_harness_cleanup_retry_exhausted" in caplog.text


class TestCancelDuringLaunchAndSignalSafetyB19:
    """B19: 15s cancel detection during launch + no inline sandbox deletion on signal failure."""

    @pytest.mark.asyncio
    async def test_workflow_cancels_in_flight_launch_activity_within_15s(
        self, temporal_test_server_options
    ):
        assert HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS == 15
        launch_started = asyncio.Event()
        signal_dispatched = asyncio.Event()
        launch_cancelled = asyncio.Event()
        observed_heartbeat_timeout: list[timedelta | None] = []
        cancel_inputs: list[HostedHarnessAttemptInput] = []

        class SlowLaunchActivities:
            @activity.defn(name="launch_hosted_harness_job")
            async def launch(
                self, _input: HostedHarnessGatewayInput
            ) -> HostedHarnessLaunchOutput:
                observed_heartbeat_timeout.append(activity.info().heartbeat_timeout)
                launch_started.set()
                try:
                    await signal_dispatched.wait()
                    activity.heartbeat("launching")
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    launch_cancelled.set()
                    raise
                return HostedHarnessLaunchOutput(attempt_id="unreachable")

            @activity.defn(name="cancel_hosted_harness_attempt")
            async def cancel(
                self, input: HostedHarnessAttemptInput
            ) -> HostedHarnessPollOutput:
                cancel_inputs.append(input)
                return HostedHarnessPollOutput(done=True, state="canceled")

        acts = SlowLaunchActivities()
        async with await WorkflowEnvironment.start_time_skipping(
            **temporal_test_server_options
        ) as env:
            async with Worker(
                env.client,
                task_queue=QUEUE_RUNNER,
                workflows=[HostedHarnessGatewayWorkflow],
                activities=[acts.launch, acts.cancel],
                workflow_runner=UnsandboxedWorkflowRunner(),
                default_heartbeat_throttle_interval=timedelta(milliseconds=10),
                max_heartbeat_throttle_interval=timedelta(milliseconds=10),
            ):
                handle = await env.client.start_workflow(
                    HostedHarnessGatewayWorkflow.run,
                    _gateway_input("job-cancel-during-launch"),
                    id=f"hosted-launch-cancel-{uuid.uuid4()}",
                    task_queue=QUEUE_RUNNER,
                )
                await asyncio.wait_for(launch_started.wait(), timeout=5)
                await handle.signal(HostedHarnessGatewayWorkflow.cancel)
                assert await handle.query(
                    HostedHarnessGatewayWorkflow.is_cancel_requested
                )
                signal_dispatched.set()
                await asyncio.wait_for(launch_cancelled.wait(), timeout=5)
                result = await asyncio.wait_for(handle.result(), timeout=10)

        assert observed_heartbeat_timeout == [timedelta(seconds=15)]
        assert launch_cancelled.is_set()
        assert result.state == "canceled"
        assert len(cancel_inputs) == 1
        assert cancel_inputs[0].job_id == "job-cancel-during-launch"

    @pytest.mark.django_db(transaction=True)
    def test_launch_activity_detects_db_cancel_during_launch_without_signal(
        self, organization, monkeypatch
    ):
        job, _ = create_hosted_job(
            organization, hosted_job_payload(), idempotency_key="b19-db-launch-cancel"
        )
        aborted = threading.Event()
        exited = threading.Event()
        cancel_written = threading.Event()

        async def _drive():
            loop = asyncio.get_running_loop()
            started = asyncio.Event()
            next_tick = asyncio.Event()
            observed_intervals: list[float] = []

            orig_sleep = asyncio.sleep

            async def _fake_sleep(seconds: float) -> None:
                observed_intervals.append(seconds)
                await next_tick.wait()
                await orig_sleep(0)

            class BlockingGateway:
                def launch(self, target_job, *, endpoint_base_url):
                    loop.call_soon_threadsafe(started.set)
                    try:
                        cancel_written.wait(timeout=5)
                        from simulate.services.hosted_harness_gateway import (
                            check_launch_cancelled,
                        )

                        try:
                            check_launch_cancelled(target_job.id)
                        except LaunchCancelledError:
                            aborted.set()
                            raise
                    finally:
                        exited.set()

            monkeypatch.setattr(gateway_activities.asyncio, "sleep", _fake_sleep)
            with patch(
                "simulate.services.hosted_harness_gateway.HostedHarnessGateway",
                BlockingGateway,
            ):
                task = asyncio.create_task(
                    gateway_activities.launch_hosted_harness_job(
                        _gateway_input(str(job.id))
                    )
                )
                try:
                    await asyncio.wait_for(started.wait(), timeout=5)
                    await sync_to_async(request_cancellation)(job, "user_canceled")
                    cancel_written.set()
                    next_tick.set()
                    return await asyncio.wait_for(task, timeout=5), observed_intervals
                finally:
                    cancel_written.set()
                    next_tick.set()

        output, intervals = asyncio.run(_drive())

        assert exited.wait(timeout=2)
        assert output.canceled is True
        assert aborted.is_set()
        assert all(interval <= 15 for interval in intervals)

    def test_gateway_launch_deletes_sandbox_and_never_starts_guest_when_cancelled(
        self, organization, monkeypatch
    ):
        sandbox_payload = {
            **hosted_job_payload(),
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }
        job, _ = create_hosted_job(
            organization, sandbox_payload, idempotency_key="b19-create-cancel"
        )
        cancel_event = threading.Event()
        deleted_refs: list[str] = []
        session_executed = False

        class FakeSandbox:
            id = "sbx-aborted-launch"

            def __init__(self) -> None:
                self.fs = SimpleNamespace(upload_file=lambda *_a, **_k: None)
                self.process = SimpleNamespace(
                    exec=lambda *_a, **_k: SimpleNamespace(exit_code=0, result=""),
                    create_session=lambda *_a, **_k: None,
                    execute_session_command=self._exec_session,
                )

            def _exec_session(self, *_args, **_kwargs):
                nonlocal session_executed
                session_executed = True
                return SimpleNamespace(cmd_id="cmd-1")

        class FakeClient:
            name = "daytona"
            runtime_name = "default-runtime"
            runtime_digest = ""
            create_timeout_seconds = 30
            max_egress_domains = 50

            def create(self, *_args, **_kwargs):
                # Cancel arrives while sandbox creation is in progress!
                request_cancellation(job, "user_canceled")
                cancel_event.set()
                return FakeSandbox()

        gateway = object.__new__(HostedHarnessGateway)
        gateway.client = FakeClient()

        def fake_delete_and_record(attempt, *, retry_pending=False, **_kwargs):
            deleted_refs.append(str(attempt.provider_ref))
            assert retry_pending is False
            HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
                state=HostedHarnessAttempt.State.CANCELED,
                cleanup_verified_at=_T0,
            )
            HostedHarnessJob.no_workspace_objects.filter(id=attempt.job_id).update(
                state=HostedHarnessJob.State.CANCELED
            )
            attempt.job.refresh_from_db()
            return attempt.job

        monkeypatch.setattr(gateway, "_delete_and_record", fake_delete_and_record)
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            lambda _self, _job: (b"tar", "deadbeef"),
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
            lambda _self, _job: {},
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._prepare_assembly",
            lambda _job: (None, None),
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._authoring_archive_for",
            lambda _job: None,
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._platform_simulator_material",
            lambda: {},
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._read_connected_profile",
            lambda _job: None,
        )
        monkeypatch.setattr(
            "simulate.services.harness_agent_versions.stamp_built_commit",
            lambda _job, _sha: None,
        )

        with launch_cancellation_scope(cancel_event):
            attempt = gateway.launch(job, endpoint_base_url="https://example.test")

        assert deleted_refs == ["sbx-aborted-launch"]
        assert session_executed is False
        attempt.refresh_from_db()
        job.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.CANCELED
        assert job.state == HostedHarnessJob.State.CANCELED
        assert cancel_status(job) == RunStopRecord.Status.CONFIRMED

    def test_test_execution_cancel_signal_failure_does_not_delete_sandbox_inline(
        self, organization, monkeypatch
    ):
        from simulate.views.run_test import TestExecutionCancelView

        run = RunTest.objects.create(
            name="Signal failure cancel", organization=organization
        )
        execution = TestExecution.objects.create(run_test=run)
        job, _ = create_hosted_job(
            organization,
            hosted_job_payload(),
            idempotency_key="b19-exec-signal-fail",
        )
        job.test_execution = execution
        job.state = HostedHarnessJob.State.RUNNING
        job.save(update_fields=["test_execution", "state"])

        monkeypatch.setattr(
            "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
            lambda _job_id: (_ for _ in ()).throw(RuntimeError("temporal unavailable")),
        )
        with (
            patch.object(HostedHarnessGateway, "cancel") as inline_cancel,
            patch(
                "simulate.tasks.hosted_harness_cancel.schedule_deferred_harness_cancel",
                return_value=True,
            ) as defer_cancel,
        ):
            result = TestExecutionCancelView()._cancel_with_temporal(execution)

        assert result["success"] is True
        inline_cancel.assert_not_called()
        defer_cancel.assert_called_once_with(str(job.id), reason="user_canceled")
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.CLEANING_UP
        assert job.cancel_requested_at is not None
        assert RunStopRecord.no_workspace_objects.filter(job=job).count() == 1

    def test_test_execution_cancel_post_handles_hosted_job_when_temporal_flag_is_false(
        self, user, workspace, auth_client
    ):
        from django.test import override_settings

        from simulate.services.test_executor import TestExecutor

        run = RunTest.objects.create(
            name="Hosted stop without temporal flag",
            organization=user.organization,
            workspace=workspace,
        )
        execution = TestExecution.objects.create(
            run_test=run,
            status=TestExecution.ExecutionStatus.RUNNING,
        )
        job, _ = create_hosted_job(
            user.organization,
            hosted_job_payload(),
            idempotency_key="hosted-cancel-no-temporal-flag",
            workspace=workspace,
        )
        job.test_execution = execution
        job.state = HostedHarnessJob.State.RUNNING
        job.save(update_fields=["test_execution", "state"])

        with (
            override_settings(TEMPORAL_TEST_EXECUTION_ENABLED=False),
            patch(
                "simulate.temporal.client.cancel_hosted_harness_gateway_workflow"
            ) as cancel_gateway,
            patch.object(TestExecutor, "cancel_test") as legacy_cancel,
        ):
            response = auth_client.post(
                f"/simulate/test-executions/{execution.id}/cancel/"
            )

        assert response.status_code == 200
        assert response.json()["success"] is True
        assert (
            response.json()["message"]
            == "Cancellation signal sent to hosted simulation"
        )
        cancel_gateway.assert_called_once_with(str(job.id))
        legacy_cancel.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.CLEANING_UP
        assert job.cancel_requested_at is not None
        assert job.cancel_reason == "user_canceled"
        assert RunStopRecord.no_workspace_objects.filter(job=job).count() == 1

        # Signal failure with TEMPORAL_TEST_EXECUTION_ENABLED=False still defers cleanup.
        run_fail = RunTest.objects.create(
            name="Hosted stop defer without temporal flag",
            organization=user.organization,
            workspace=workspace,
        )
        execution_fail = TestExecution.objects.create(
            run_test=run_fail,
            status=TestExecution.ExecutionStatus.RUNNING,
        )
        job_fail, _ = create_hosted_job(
            user.organization,
            hosted_job_payload(),
            idempotency_key="hosted-cancel-defer-no-temporal-flag",
            workspace=workspace,
        )
        job_fail.test_execution = execution_fail
        job_fail.state = HostedHarnessJob.State.RUNNING
        job_fail.save(update_fields=["test_execution", "state"])

        with (
            override_settings(TEMPORAL_TEST_EXECUTION_ENABLED=False),
            patch(
                "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
                side_effect=RuntimeError("temporal unavailable"),
            ),
            patch(
                "simulate.tasks.hosted_harness_cancel.schedule_deferred_harness_cancel",
                return_value=True,
            ) as defer_cancel,
            patch.object(TestExecutor, "cancel_test") as legacy_cancel_fail,
        ):
            response_fail = auth_client.post(
                f"/simulate/test-executions/{execution_fail.id}/cancel/"
            )

        assert response_fail.status_code == 200
        assert response_fail.json()["success"] is True
        assert (
            response_fail.json()["message"] == "Cancellation recorded; cleanup deferred"
        )
        defer_cancel.assert_called_once_with(str(job_fail.id), reason="user_canceled")
        legacy_cancel_fail.assert_not_called()
        job_fail.refresh_from_db()
        assert job_fail.state == HostedHarnessJob.State.CLEANING_UP
        assert RunStopRecord.no_workspace_objects.filter(job=job_fail).count() == 1

        # Non-hosted executions still route to legacy TestExecutor when Temporal is off.
        classic_run = RunTest.objects.create(
            name="Classic run without temporal flag",
            organization=user.organization,
            workspace=workspace,
        )
        classic_execution = TestExecution.objects.create(
            run_test=classic_run,
            status=TestExecution.ExecutionStatus.RUNNING,
        )
        with (
            override_settings(TEMPORAL_TEST_EXECUTION_ENABLED=False),
            patch.object(
                TestExecutor,
                "cancel_test",
                return_value={
                    "success": True,
                    "message": "Legacy cancelled",
                    "test_execution_id": str(classic_execution.id),
                },
            ) as classic_cancel,
        ):
            classic_response = auth_client.post(
                f"/simulate/test-executions/{classic_execution.id}/cancel/"
            )

        assert classic_response.status_code == 200
        assert classic_response.json()["message"] == "Legacy cancelled"
        classic_cancel.assert_called_once_with(
            run_test_id=str(classic_run.id), test_execution_id=classic_execution.id
        )

    def test_harness_provider_cancel_signal_failure_defers_without_inline_delete(
        self, user, workspace, auth_client, monkeypatch
    ):
        job, _ = create_hosted_job(
            user.organization,
            hosted_job_payload(),
            idempotency_key="b19-provider-signal-fail",
            workspace=workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
        monkeypatch.setattr(
            "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
            lambda _job_id: (_ for _ in ()).throw(RuntimeError("temporal unavailable")),
        )

        with (
            patch.object(HostedHarnessGateway, "cancel") as inline_cancel,
            patch(
                "simulate.tasks.hosted_harness_cancel.schedule_deferred_harness_cancel",
                return_value=True,
            ) as defer_cancel,
        ):
            response = auth_client.post(
                f"/simulate/api/harness-jobs/{job.id}/cancel/",
                {"reason": "user_canceled"},
                format="json",
                HTTP_X_WORKSPACE_ID=str(workspace.id),
            )

        assert response.status_code == 200, response.content
        inline_cancel.assert_not_called()
        defer_cancel.assert_called_once_with(str(job.id), reason="user_canceled")
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.CLEANING_UP
        assert RunStopRecord.no_workspace_objects.filter(job=job).count() == 1

        # If deferred scheduling itself also fails, still never deletes inline and returns 503.
        job2, _ = create_hosted_job(
            user.organization,
            hosted_job_payload(),
            idempotency_key="b19-provider-defer-fail",
            workspace=workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job2.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
        with (
            patch.object(HostedHarnessGateway, "cancel") as inline_cancel2,
            patch(
                "simulate.tasks.hosted_harness_cancel.schedule_deferred_harness_cancel",
                return_value=False,
            ) as defer_cancel2,
        ):
            response2 = auth_client.post(
                f"/simulate/api/harness-jobs/{job2.id}/cancel/",
                {"reason": "user_canceled"},
                format="json",
                HTTP_X_WORKSPACE_ID=str(workspace.id),
            )

        assert response2.status_code == 503
        inline_cancel2.assert_not_called()
        defer_cancel2.assert_called_once_with(str(job2.id), reason="user_canceled")
        job2.refresh_from_db()
        assert job2.state == HostedHarnessJob.State.CLEANING_UP
        assert RunStopRecord.no_workspace_objects.filter(job=job2).count() == 1

    def test_delete_environment_signal_failure_defers_without_inline_delete(
        self, organization, workspace, monkeypatch
    ):
        env_job, _ = create_hosted_job(
            organization,
            hosted_job_payload(),
            idempotency_key="b19-delete-env-signal-fail",
            workspace=workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=env_job.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
        env_job.refresh_from_db()

        monkeypatch.setattr(
            "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
            lambda _job_id: (_ for _ in ()).throw(RuntimeError("temporal unavailable")),
        )
        with (
            patch.object(HostedHarnessGateway, "cancel") as inline_cancel,
            patch(
                "simulate.tasks.hosted_harness_cancel.schedule_deferred_harness_cancel",
                return_value=True,
            ) as defer_cancel,
        ):
            delete_environment(env_job)

        inline_cancel.assert_not_called()
        defer_cancel.assert_called_once_with(
            str(env_job.id), reason="environment_deleted"
        )

    @pytest.mark.django_db(transaction=True)
    def test_poll_activity_detects_db_cancel_when_signal_was_missed(self, organization):
        job, _ = create_hosted_job(
            organization, hosted_job_payload(), idempotency_key="b19-poll-db-cancel"
        )
        attempt = register_attempt(
            job.id, endpoint_base_url="https://example.test", provider_ref="sbx-poll"
        ).attempt
        request_cancellation(job, "user_canceled")

        output = asyncio.run(
            gateway_activities.poll_hosted_harness_attempt(
                HostedHarnessAttemptInput(attempt_id=str(attempt.id))
            )
        )

        assert output == HostedHarnessPollOutput(
            done=False,
            state="cleaning_up",
            retryable=False,
            cancel_requested=True,
        )

    def test_deferred_cancel_task_retries_signal_first_then_falls_back_in_worker(
        self, organization
    ):
        job, _ = create_hosted_job(
            organization, hosted_job_payload(), idempotency_key="b19-deferred-signal"
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
        request_cancellation(job, "user_canceled")

        with (
            patch(
                "simulate.temporal.client.cancel_hosted_harness_gateway_workflow"
            ) as signal_wf,
            patch.object(HostedHarnessGateway, "cancel") as worker_cancel,
        ):
            res = deferred_cancel_hosted_harness_job._original_func(
                str(job.id), "user_canceled"
            )

        assert res["signaled"] is True
        signal_wf.assert_called_once_with(str(job.id))
        worker_cancel.assert_not_called()

        # When workflow is gone, the worker runs HostedHarnessGateway.cancel(await_seal=True).
        with patch(
            "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
            side_effect=RuntimeError("workflow not found"),
        ):
            res2 = deferred_cancel_hosted_harness_job._original_func(
                str(job.id), "user_canceled"
            )

        assert res2["signaled"] is False
        assert res2["state"] == HostedHarnessJob.State.CANCELED
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.CANCELED

    @pytest.mark.django_db(transaction=True)
    def test_cancel_during_blocked_create_retains_ownership_and_retries_failed_first_delete(
        self, organization, monkeypatch
    ):
        sandbox_payload = {
            **hosted_job_payload(),
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }
        job, _ = create_hosted_job(
            organization, sandbox_payload, idempotency_key="b19-blocked-create-race"
        )

        create_entered = threading.Event()
        release_create = threading.Event()
        first_delete_failed = threading.Event()
        delete_calls: list[str] = []
        session_executed = False
        deleted = False

        class FakeSandbox:
            id = "sbx-blocked-create-race"

            def __init__(self) -> None:
                self.fs = SimpleNamespace(upload_file=lambda *_a, **_k: None)
                self.process = SimpleNamespace(
                    exec=lambda *_a, **_k: SimpleNamespace(exit_code=0, result=""),
                    create_session=lambda *_a, **_k: None,
                    execute_session_command=self._exec_session,
                )

            def _exec_session(self, *_args, **_kwargs):
                nonlocal session_executed
                session_executed = True
                return SimpleNamespace(cmd_id="cmd-1")

        sandbox = FakeSandbox()

        class FakeClient:
            name = "daytona"
            runtime_name = "default-runtime"
            runtime_digest = ""
            create_timeout_seconds = 30
            max_egress_domains = 50

            def create(self, *_args, **_kwargs):
                create_entered.set()
                assert release_create.wait(timeout=30), "create was never released"
                return sandbox

            def get(self, provider_ref, **_kwargs):
                if deleted or provider_ref != sandbox.id:
                    raise SandboxNotFoundError(provider_ref)
                return sandbox

            def delete(self, sbx, **_kwargs):
                nonlocal deleted
                delete_calls.append(str(sbx.id))
                if len(delete_calls) == 1:
                    first_delete_failed.set()
                    raise RuntimeError("transient provider delete 503")
                deleted = True
                return True

        fake_client = FakeClient()
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.get_sandbox_provider",
            lambda: fake_client,
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            lambda _self, _job: (b"tar", "deadbeef"),
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
            lambda _self, _job: {},
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._prepare_assembly",
            lambda _job: (None, None),
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._authoring_archive_for",
            lambda _job: None,
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._platform_simulator_material",
            lambda: {},
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._read_connected_profile",
            lambda _job: None,
        )
        monkeypatch.setattr(
            "simulate.services.harness_agent_versions.stamp_built_commit",
            lambda _job, _sha: None,
        )
        monkeypatch.setattr(
            "simulate.services.phone_telephony.cleanup_hosted_phone_rooms",
            lambda _job: None,
        )
        monkeypatch.setattr(
            "simulate.tasks.hosted_harness_usage.schedule_usage_seal",
            lambda _attempt_id: True,
        )
        monkeypatch.setattr(
            gateway_activities, "_LAUNCH_HEARTBEAT_INTERVAL_SECONDS", 0.2
        )
        monkeypatch.setattr(gateway_activities, "_LAUNCH_CANCEL_UNWIND_SECONDS", 0.1)

        cancel_saw_pending = asyncio.Event()
        allow_post_delete_retry = asyncio.Event()

        @activity.defn(name="cancel_hosted_harness_attempt")
        async def observed_cancel(
            inp: HostedHarnessAttemptInput,
        ) -> HostedHarnessPollOutput:
            outcome = await gateway_activities.cancel_hosted_harness_attempt(inp)
            if not outcome.done and not cancel_saw_pending.is_set():
                cancel_saw_pending.set()
                await allow_post_delete_retry.wait()
            return outcome

        async def _drive():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                async with Worker(
                    env.client,
                    task_queue=QUEUE_RUNNER,
                    workflows=[HostedHarnessGatewayWorkflow],
                    activities=[
                        gateway_activities.launch_hosted_harness_job,
                        observed_cancel,
                    ],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                    default_heartbeat_throttle_interval=timedelta(milliseconds=10),
                    max_heartbeat_throttle_interval=timedelta(milliseconds=10),
                ):
                    handle = await env.client.start_workflow(
                        HostedHarnessGatewayWorkflow.run,
                        _gateway_input(str(job.id)),
                        id=f"hosted-harness-blocked-create-{job.id}",
                        task_queue=QUEUE_RUNNER,
                    )
                    assert await sync_to_async(
                        create_entered.wait, thread_sensitive=False
                    )(30)

                    await sync_to_async(request_cancellation, thread_sensitive=False)(
                        job, "user_canceled"
                    )
                    await handle.signal(HostedHarnessGatewayWorkflow.cancel)

                    # First cancel attempt runs while create() is still blocked:
                    # it must NOT mark cleanup_verified_at or confirm the stop.
                    await asyncio.wait_for(cancel_saw_pending.wait(), timeout=30)

                    def _snapshot_while_pending():
                        attempt = HostedHarnessAttempt.no_workspace_objects.get(
                            job=job, attempt_number=1
                        )
                        current_job = HostedHarnessJob.no_workspace_objects.get(
                            id=job.id
                        )
                        return attempt, current_job

                    pending_attempt, pending_job = await sync_to_async(
                        _snapshot_while_pending, thread_sensitive=False
                    )()
                    assert pending_attempt.provider_ref in (None, "")
                    assert (
                        pending_attempt.state == HostedHarnessAttempt.State.PROVISIONING
                    )
                    assert pending_attempt.cleanup_verified_at is None
                    assert pending_job.state == HostedHarnessJob.State.CLEANING_UP
                    assert cancel_status(pending_job) == RunStopRecord.Status.REQUESTED
                    assert delete_calls == []

                    # Release create(): launch thread saves provider_ref and its first delete fails.
                    release_create.set()
                    assert await sync_to_async(
                        first_delete_failed.wait, thread_sensitive=False
                    )(30)

                    after_fail_attempt, after_fail_job = await sync_to_async(
                        _snapshot_while_pending, thread_sensitive=False
                    )()
                    assert after_fail_attempt.provider_ref == sandbox.id
                    assert after_fail_attempt.cleanup_verified_at is None
                    assert after_fail_job.state == HostedHarnessJob.State.CLEANING_UP
                    assert (
                        cancel_status(after_fail_job) == RunStopRecord.Status.REQUESTED
                    )

                    # Now allow the workflow cancel loop to retry and finish deletion.
                    allow_post_delete_retry.set()
                    return await asyncio.wait_for(handle.result(), timeout=30)

        try:
            output = asyncio.run(_drive())
        finally:
            release_create.set()
            allow_post_delete_retry.set()

        assert output.state == HostedHarnessJob.State.CANCELED
        assert delete_calls == [sandbox.id, sandbox.id]
        assert session_executed is False
        job.refresh_from_db()
        attempt = HostedHarnessAttempt.no_workspace_objects.get(
            job=job, attempt_number=1
        )
        assert attempt.provider_ref == sandbox.id
        assert attempt.cleanup_verified_at is not None
        assert attempt.state == HostedHarnessAttempt.State.CANCELED
        assert job.state == HostedHarnessJob.State.CANCELED
        assert cancel_status(job) == RunStopRecord.Status.CONFIRMED
        summary = stop_summary(job)
        assert summary is not None
        assert summary["confirmed_by"] == Confirmation.SANDBOX_ABSENT

    @pytest.mark.django_db(transaction=True)
    def test_deferred_cancel_workflow_retries_through_10m_cleanup_failed_and_30m_exhaustion(
        self, organization, monkeypatch
    ):
        sandbox_payload = {
            **hosted_job_payload(),
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }
        job, _ = create_hosted_job(
            organization, sandbox_payload, idempotency_key="b19-deferred-durable"
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.RUNNING
        )

        # Verify schedule_deferred_harness_cancel launches the durable workflow.
        with patch(
            "simulate.temporal.client.start_deferred_hosted_harness_cancel_workflow",
            return_value=f"hosted-harness-cancel-deferred-{job.id}",
        ) as start_wf:
            assert schedule_deferred_harness_cancel(str(job.id), reason="user_canceled")
        start_wf.assert_called_once_with(str(job.id), reason="user_canceled")

        attempts = 0
        status_at_8m: str | None = None
        status_at_11m: str | None = None
        virtual_clock: dict[str, datetime] = {"now": _T0}

        def _virtual_now() -> datetime:
            return virtual_clock["now"]

        monkeypatch.setattr("django.utils.timezone.now", _virtual_now)
        monkeypatch.setattr(
            "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
            lambda _job_id: (_ for _ in ()).throw(RuntimeError("workflow not found")),
        )
        monkeypatch.setattr(
            HostedHarnessGateway,
            "cancel",
            lambda _self, _job, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("sandbox delete failed immediately")
            ),
        )

        @activity.defn(name="deferred_cancel_hosted_harness_attempt")
        async def timed_deferred_attempt(
            inp: DeferredHostedHarnessCancelInput,
        ) -> HostedHarnessPollOutput:
            nonlocal attempts, status_at_8m, status_at_11m
            attempts += 1
            virtual_clock["now"] = activity.info().current_attempt_scheduled_time
            outcome = await gateway_activities.deferred_cancel_hosted_harness_attempt(
                inp
            )
            elapsed = virtual_clock["now"] - requested_at
            if status_at_8m is None and elapsed >= timedelta(minutes=8):
                current = await sync_to_async(
                    HostedHarnessJob.no_workspace_objects.get
                )(id=job.id)
                status_at_8m = cancel_status(current)
            if status_at_11m is None and elapsed >= timedelta(minutes=11):
                current = await sync_to_async(
                    HostedHarnessJob.no_workspace_objects.get
                )(id=job.id)
                status_at_11m = cancel_status(current)
            return outcome

        requested_at = _T0

        async def _drive():
            nonlocal requested_at
            async with await WorkflowEnvironment.start_time_skipping() as env:
                requested_at = await env.get_current_time()
                virtual_clock["now"] = requested_at
                await sync_to_async(request_cancellation)(job, "user_canceled")
                async with Worker(
                    env.client,
                    task_queue=QUEUE_RUNNER,
                    workflows=[DeferredHostedHarnessCancelWorkflow],
                    activities=[timed_deferred_attempt],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ):
                    return await env.client.execute_workflow(
                        DeferredHostedHarnessCancelWorkflow.run,
                        DeferredHostedHarnessCancelInput(
                            job_id=str(job.id), reason="user_canceled"
                        ),
                        id=f"hosted-harness-cancel-deferred-{job.id}",
                        task_queue=QUEUE_RUNNER,
                    )

        with structlog.testing.capture_logs() as captured_logs:
            result = asyncio.run(_drive())

        assert result.state == HostedHarnessJob.State.CANCELED
        # Must keep retrying well past the old 6-attempt / 7m45s ceiling through 30m.
        assert attempts >= 100
        assert status_at_8m == RunStopRecord.Status.REQUESTED
        assert status_at_11m == RunStopRecord.Status.CLEANUP_FAILED
        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.CLEANUP_FAILED
        [record] = stop_history(job)
        assert record["status"] == RunStopRecord.Status.CLEANUP_FAILED
        exhausted_logs = [
            entry
            for entry in captured_logs
            if entry.get("event") == "hosted_harness_cleanup_retry_exhausted"
            and entry.get("alert") is True
        ]
        assert len(exhausted_logs) == 1

    @pytest.mark.django_db(transaction=True)
    def test_deferred_cancel_workflow_governed_by_cancel_requested_at_when_started_late(
        self, organization, monkeypatch
    ):
        sandbox_payload = {
            **hosted_job_payload(),
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }
        job, _ = create_hosted_job(
            organization, sandbox_payload, idempotency_key="b19-deferred-late-start"
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.RUNNING
        )

        virtual_clock: dict[str, datetime] = {"now": _T0}
        monkeypatch.setattr("django.utils.timezone.now", lambda: virtual_clock["now"])
        monkeypatch.setattr(
            "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
            lambda _job_id: (_ for _ in ()).throw(RuntimeError("workflow not found")),
        )
        monkeypatch.setattr(
            HostedHarnessGateway,
            "cancel",
            lambda _self, _job, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("sandbox delete failed immediately")
            ),
        )

        attempt_times: list[datetime] = []

        @activity.defn(name="deferred_cancel_hosted_harness_attempt")
        async def timed_deferred_attempt(
            inp: DeferredHostedHarnessCancelInput,
        ) -> HostedHarnessPollOutput:
            scheduled_at = activity.info().current_attempt_scheduled_time
            attempt_times.append(scheduled_at)
            virtual_clock["now"] = scheduled_at
            return await gateway_activities.deferred_cancel_hosted_harness_attempt(inp)

        async def _drive():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                workflow_start = await env.get_current_time()
                # Stop was requested 20 minutes BEFORE the deferred workflow started.
                virtual_clock["now"] = workflow_start - timedelta(minutes=20)
                await sync_to_async(request_cancellation)(job, "user_canceled")
                virtual_clock["now"] = workflow_start
                async with Worker(
                    env.client,
                    task_queue=QUEUE_RUNNER,
                    workflows=[DeferredHostedHarnessCancelWorkflow],
                    activities=[timed_deferred_attempt],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ):
                    return await env.client.execute_workflow(
                        DeferredHostedHarnessCancelWorkflow.run,
                        DeferredHostedHarnessCancelInput(
                            job_id=str(job.id), reason="user_canceled"
                        ),
                        id=f"hosted-harness-cancel-deferred-late-{job.id}",
                        task_queue=QUEUE_RUNNER,
                    )

        with structlog.testing.capture_logs() as captured_logs:
            result = asyncio.run(_drive())

        assert result.state == HostedHarnessJob.State.CANCELED
        assert len(attempt_times) >= 35
        workflow_duration = attempt_times[-1] - attempt_times[0]
        # Exhausts after ~10m of workflow time (30m from cancel_requested_at), not 30m from start!
        assert timedelta(minutes=9) <= workflow_duration <= timedelta(minutes=12)
        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.CLEANUP_FAILED
        assert any(
            entry.get("event") == "hosted_harness_cleanup_retry_exhausted"
            and entry.get("alert") is True
            for entry in captured_logs
        )

    @pytest.mark.django_db(transaction=True)
    def test_retried_launch_after_normal_manifest_ingestion_completes_without_stop_record(
        self, organization, monkeypatch
    ):
        sandbox_payload = {
            **hosted_job_payload(),
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }
        run_test = RunTest.objects.create(
            name="manifest-retry-run", organization=organization
        )
        execution = TestExecution.objects.create(run_test=run_test)
        job, _ = create_hosted_job(
            organization,
            sandbox_payload,
            idempotency_key="b19-manifest-retry",
        )
        job.test_execution = execution
        job.run_test = run_test
        job.save(update_fields=["test_execution", "run_test"])
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://example.test",
            provider_ref="sbx-completed-normal",
        ).attempt
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            state=HostedHarnessAttempt.State.RUNNING,
            terminal_stage="completed",
            terminal_event_received=True,
        )
        attempt.refresh_from_db()

        artifacts = [
            HostedHarnessArtifact.no_workspace_objects.create(
                job=job,
                kind=kind,
                sha256=digest_char * 64,
                size=1,
                content_type="application/octet-stream",
                object_key=f"test/{job.id}/{kind}",
            )
            for kind, digest_char in (("build", "a"), ("result", "b"), ("log", "c"))
        ]
        canonical = {
            "job_id": str(job.id),
            "attempt_id": str(attempt.id),
            "attempt_number": attempt.attempt_number,
            "complete": True,
            "entries": [
                {
                    "artifact_id": f"sha256:{artifact.sha256}",
                    "kind": artifact.kind,
                    "size": artifact.size,
                }
                for artifact in artifacts
            ],
        }
        body = {**canonical, "digest": canonical_digest(canonical)}
        ingest_manifest(attempt, body)

        attempt.refresh_from_db()
        job.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.CLEANING_UP
        assert job.state == HostedHarnessJob.State.CLEANING_UP
        assert job.cancel_requested_at is None

        deleted_refs: list[str] = []
        cancel_activity_calls = 0
        launch_outputs: list[HostedHarnessLaunchOutput] = []

        class FakeSandbox:
            id = "sbx-completed-normal"

            def __init__(self) -> None:
                self.fs = SimpleNamespace(
                    download_file=self._download_file,
                )
                self.process = SimpleNamespace(
                    exec=lambda *_a, **_k: SimpleNamespace(exit_code=0, result=""),
                    get_session_command=lambda *_a, **_k: SimpleNamespace(
                        exit_code=0, status="completed"
                    ),
                )

            def _download_file(self, path, *_args, **_kwargs):
                if str(path).endswith("entrypoint-command-id"):
                    return b"cmd-1"
                raise FileNotFoundError(path)

        sandbox = FakeSandbox()

        class FakeClient:
            name = "daytona"
            runtime_name = "default-runtime"
            runtime_digest = ""
            create_timeout_seconds = 30
            max_egress_domains = 50

            def get(self, provider_ref, **_kwargs):
                if provider_ref != sandbox.id or provider_ref in deleted_refs:
                    raise SandboxNotFoundError(provider_ref)
                return sandbox

            def delete(self, sbx, **_kwargs):
                deleted_refs.append(str(sbx.id))
                return True

        fake_client = FakeClient()
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.get_sandbox_provider",
            lambda: fake_client,
        )
        monkeypatch.setattr(
            "simulate.tasks.hosted_harness_usage.schedule_usage_seal",
            lambda _attempt_id: True,
        )
        monkeypatch.setattr(
            HostedHarnessGateway,
            "_capture_diagnostics",
            lambda *_a, **_k: None,
        )

        @activity.defn(name="launch_hosted_harness_job")
        async def observed_launch(
            inp: HostedHarnessGatewayInput,
        ) -> HostedHarnessLaunchOutput:
            out = await gateway_activities.launch_hosted_harness_job(inp)
            launch_outputs.append(out)
            return out

        @activity.defn(name="cancel_hosted_harness_attempt")
        async def observed_cancel(
            inp: HostedHarnessAttemptInput,
        ) -> HostedHarnessPollOutput:
            nonlocal cancel_activity_calls
            cancel_activity_calls += 1
            return await gateway_activities.cancel_hosted_harness_attempt(inp)

        async def _drive():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                async with Worker(
                    env.client,
                    task_queue=QUEUE_RUNNER,
                    workflows=[HostedHarnessGatewayWorkflow],
                    activities=[
                        observed_launch,
                        gateway_activities.poll_hosted_harness_attempt,
                        observed_cancel,
                    ],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ):
                    return await asyncio.wait_for(
                        env.client.execute_workflow(
                            HostedHarnessGatewayWorkflow.run,
                            _gateway_input(str(job.id)),
                            id=f"hosted-harness-manifest-retry-{job.id}",
                            task_queue=QUEUE_RUNNER,
                        ),
                        timeout=30,
                    )

        result = asyncio.run(_drive())

        assert len(launch_outputs) == 1
        assert launch_outputs[0].attempt_id == str(attempt.id)
        assert launch_outputs[0].canceled is False
        assert cancel_activity_calls == 0
        assert result.state == HostedHarnessJob.State.COMPLETED
        assert deleted_refs == ["sbx-completed-normal"]

        attempt.refresh_from_db()
        job.refresh_from_db()
        assert attempt.terminal_stage == "completed"
        assert attempt.state == HostedHarnessAttempt.State.COMPLETED
        assert job.state == HostedHarnessJob.State.COMPLETED
        assert job.cancel_requested_at is None
        assert RunStopRecord.no_workspace_objects.filter(job=job).count() == 0
        assert stop_history(job) == []
        assert stop_summary(job) is None

    @pytest.mark.django_db(transaction=True)
    def test_launch_watcher_db_error_during_provisioning_does_not_cancel_launch(
        self, organization, monkeypatch
    ):
        sandbox_payload = {
            **hosted_job_payload(),
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }
        job, _ = create_hosted_job(
            organization, sandbox_payload, idempotency_key="b19-watcher-db-error"
        )
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://example.test",
            provider_ref="sbx-healthy",
        ).attempt
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            state=HostedHarnessAttempt.State.RUNNING
        )
        attempt.refresh_from_db()

        provisioning_entered = threading.Event()
        watcher_recovered = threading.Event()
        watcher_calls = 0
        launch_completed = False

        def flaky_watcher_query(_job_id: str) -> bool:
            nonlocal watcher_calls
            assert provisioning_entered.wait(timeout=10)
            watcher_calls += 1
            if watcher_calls == 1:
                raise DatabaseError("transient postgres disconnect")
            watcher_recovered.set()
            return False

        def fake_launch(_self, _job, *, endpoint_base_url: str):
            nonlocal launch_completed
            provisioning_entered.set()
            assert watcher_recovered.wait(timeout=10)
            # Watcher DB error must NOT have set cancel_event.
            check_launch_cancelled(job.id)
            launch_completed = True
            attempt.refresh_from_db()
            attempt.job = HostedHarnessJob.no_workspace_objects.get(id=job.id)
            return attempt

        orig_sleep = asyncio.sleep

        async def fast_sleep(_delay: float) -> None:
            await orig_sleep(0)

        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.get_sandbox_provider",
            lambda: SimpleNamespace(name="daytona"),
        )
        monkeypatch.setattr(
            gateway_activities, "_is_job_cancel_requested", flaky_watcher_query
        )
        monkeypatch.setattr(HostedHarnessGateway, "launch", fake_launch)
        monkeypatch.setattr(gateway_activities.asyncio, "sleep", fast_sleep)

        output = asyncio.run(
            gateway_activities.launch_hosted_harness_job(_gateway_input(str(job.id)))
        )

        assert watcher_calls >= 2
        assert launch_completed is True
        assert output.canceled is False
        assert output.attempt_id == str(attempt.id)
        job.refresh_from_db()
        assert job.state != HostedHarnessJob.State.CANCELED
        assert job.cancel_requested_at is None
        assert RunStopRecord.no_workspace_objects.filter(job=job).count() == 0
        assert stop_history(job) == []
        assert stop_summary(job) is None

    @pytest.mark.django_db(transaction=True)
    def test_launch_watcher_crash_does_not_set_cancel_event_or_cancel_launch(
        self, organization, monkeypatch
    ):
        sandbox_payload = {
            **hosted_job_payload(),
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }
        job, _ = create_hosted_job(
            organization, sandbox_payload, idempotency_key="b19-watcher-crash"
        )
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://example.test",
            provider_ref="sbx-healthy-2",
        ).attempt
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            state=HostedHarnessAttempt.State.RUNNING
        )
        attempt.refresh_from_db()

        real_watcher = gateway_activities._watch_launch_cancel
        orig_sleep = asyncio.sleep
        observed_sleep_delays: list[float] = []
        post_crash_heartbeats = 0
        watcher_invocations = 0
        provisioning_entered = threading.Event()
        post_crash_heartbeats_ready = threading.Event()
        release_sleep_loop: asyncio.Event | None = None
        active_loop: asyncio.AbstractEventLoop | None = None

        async def flaky_then_real_watcher(
            job_id: str,
            cancel_event: threading.Event,
            stop_watcher: threading.Event,
        ) -> bool:
            nonlocal watcher_invocations
            await sync_to_async(provisioning_entered.wait, thread_sensitive=False)(10)
            watcher_invocations += 1
            if watcher_invocations == 1:
                raise RuntimeError("unexpected watcher error")
            return await real_watcher(job_id, cancel_event, stop_watcher)

        def record_heartbeat(detail: str) -> None:
            nonlocal post_crash_heartbeats
            assert detail == "launching"
            if watcher_invocations >= 1:
                post_crash_heartbeats += 1
            if watcher_invocations >= 2 and post_crash_heartbeats >= 5:
                post_crash_heartbeats_ready.set()

        async def virtual_sleep(delay: float) -> None:
            observed_sleep_delays.append(delay)
            if post_crash_heartbeats_ready.is_set() and release_sleep_loop is not None:
                await release_sleep_loop.wait()
            await orig_sleep(0)

        def fake_launch(_self, _job, *, endpoint_base_url: str):
            provisioning_entered.set()
            try:
                assert post_crash_heartbeats_ready.wait(timeout=10)
                check_launch_cancelled(job.id)
                attempt.refresh_from_db()
                attempt.job = HostedHarnessJob.no_workspace_objects.get(id=job.id)
                return attempt
            finally:
                if active_loop is not None and release_sleep_loop is not None:
                    active_loop.call_soon_threadsafe(release_sleep_loop.set)

        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.get_sandbox_provider",
            lambda: SimpleNamespace(name="daytona"),
        )
        monkeypatch.setattr(
            gateway_activities, "_watch_launch_cancel", flaky_then_real_watcher
        )
        monkeypatch.setattr(gateway_activities.activity, "in_activity", lambda: True)
        monkeypatch.setattr(gateway_activities.activity, "heartbeat", record_heartbeat)
        monkeypatch.setattr(gateway_activities.asyncio, "sleep", virtual_sleep)
        monkeypatch.setattr(HostedHarnessGateway, "launch", fake_launch)

        async def _run():
            nonlocal active_loop, release_sleep_loop
            active_loop = asyncio.get_running_loop()
            release_sleep_loop = asyncio.Event()
            return await gateway_activities.launch_hosted_harness_job(
                _gateway_input(str(job.id))
            )

        output = asyncio.run(_run())

        assert watcher_invocations >= 2
        assert post_crash_heartbeats >= 5
        assert observed_sleep_delays
        assert all(
            delay == gateway_activities._LAUNCH_HEARTBEAT_INTERVAL_SECONDS
            for delay in observed_sleep_delays
        )
        assert (
            (post_crash_heartbeats - 1)
            * gateway_activities._LAUNCH_HEARTBEAT_INTERVAL_SECONDS
            > HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS
        )
        assert output.canceled is False
        assert output.attempt_id == str(attempt.id)
        job.refresh_from_db()
        assert job.state != HostedHarnessJob.State.CANCELED
        assert job.cancel_requested_at is None
        assert RunStopRecord.no_workspace_objects.filter(job=job).count() == 0

    @pytest.mark.django_db(transaction=True)
    def test_launch_watcher_crash_restarts_heartbeats_and_detects_later_cancellation(
        self, organization, monkeypatch
    ):
        sandbox_payload = {
            **hosted_job_payload(),
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }
        job, _ = create_hosted_job(
            organization,
            sandbox_payload,
            idempotency_key="b19-watcher-crash-later-cancel",
        )

        real_watcher = gateway_activities._watch_launch_cancel
        orig_sleep = asyncio.sleep
        observed_sleep_delays: list[float] = []
        post_crash_heartbeats = 0
        watcher_invocations = 0
        launch_saw_cancel_error = False
        provisioning_entered = threading.Event()
        post_crash_heartbeats_ready = threading.Event()
        watcher_detected_cancel = threading.Event()
        cancel_requested_event: asyncio.Event | None = None
        active_loop: asyncio.AbstractEventLoop | None = None

        async def flaky_then_real_watcher(
            job_id: str,
            cancel_event: threading.Event,
            stop_watcher: threading.Event,
        ) -> bool:
            nonlocal watcher_invocations
            await sync_to_async(provisioning_entered.wait, thread_sensitive=False)(10)
            watcher_invocations += 1
            if watcher_invocations <= 2:
                raise RuntimeError(f"unexpected watcher error #{watcher_invocations}")
            canceled = await real_watcher(job_id, cancel_event, stop_watcher)
            if canceled:
                watcher_detected_cancel.set()
            return canceled

        def record_heartbeat(detail: str) -> None:
            nonlocal post_crash_heartbeats
            assert detail == "launching"
            if watcher_invocations >= 1:
                post_crash_heartbeats += 1
            if watcher_invocations >= 3 and post_crash_heartbeats >= 5:
                post_crash_heartbeats_ready.set()

        async def virtual_sleep(delay: float) -> None:
            observed_sleep_delays.append(delay)
            if (
                post_crash_heartbeats_ready.is_set()
                and cancel_requested_event is not None
                and not cancel_requested_event.is_set()
            ):
                await cancel_requested_event.wait()
            await orig_sleep(0)

        def fake_launch(_self, _job, *, endpoint_base_url: str):
            nonlocal launch_saw_cancel_error
            provisioning_entered.set()
            try:
                assert post_crash_heartbeats_ready.wait(timeout=10)
                check_launch_cancelled(job.id)
                current_job = HostedHarnessJob.no_workspace_objects.get(id=job.id)
                request_cancellation(current_job, "user_canceled")
            finally:
                if active_loop is not None and cancel_requested_event is not None:
                    active_loop.call_soon_threadsafe(cancel_requested_event.set)
            assert watcher_detected_cancel.wait(timeout=10)
            try:
                check_launch_cancelled(job.id)
            except LaunchCancelledError:
                launch_saw_cancel_error = True
                raise
            raise AssertionError("expected LaunchCancelledError after explicit cancel")

        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.get_sandbox_provider",
            lambda: SimpleNamespace(name="daytona"),
        )
        monkeypatch.setattr(
            gateway_activities, "_watch_launch_cancel", flaky_then_real_watcher
        )
        monkeypatch.setattr(gateway_activities.activity, "in_activity", lambda: True)
        monkeypatch.setattr(gateway_activities.activity, "heartbeat", record_heartbeat)
        monkeypatch.setattr(gateway_activities.asyncio, "sleep", virtual_sleep)
        monkeypatch.setattr(HostedHarnessGateway, "launch", fake_launch)

        async def _run():
            nonlocal active_loop, cancel_requested_event
            active_loop = asyncio.get_running_loop()
            cancel_requested_event = asyncio.Event()
            return await gateway_activities.launch_hosted_harness_job(
                _gateway_input(str(job.id))
            )

        output = asyncio.run(_run())

        assert watcher_invocations == 3
        assert post_crash_heartbeats >= 5
        assert observed_sleep_delays
        assert all(
            delay == gateway_activities._LAUNCH_HEARTBEAT_INTERVAL_SECONDS
            for delay in observed_sleep_delays
        )
        assert (
            (post_crash_heartbeats - 1)
            * gateway_activities._LAUNCH_HEARTBEAT_INTERVAL_SECONDS
            > HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS
        )
        assert launch_saw_cancel_error is True
        assert output.canceled is True
        job.refresh_from_db()
        assert job.cancel_requested_at is not None
        assert job.cancel_reason == "user_canceled"
        stops = stop_history(job)
        assert len(stops) == 1
        assert stops[0]["status"] == RunStopRecord.Status.REQUESTED

    @pytest.mark.django_db(transaction=True)
    def test_launch_heartbeats_and_cancel_poll_survive_default_executor_saturation(
        self, organization, monkeypatch
    ):
        sandbox_payload = {
            **hosted_job_payload(),
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }
        job, _ = create_hosted_job(
            organization,
            sandbox_payload,
            idempotency_key="b19-default-executor-saturation",
        )

        real_is_cancel_requested = gateway_activities._is_job_cancel_requested
        real_watcher = gateway_activities._watch_launch_cancel
        orig_sleep = asyncio.sleep
        observed_sleep_delays: list[float] = []
        observed_poll_threads: list[str] = []
        heartbeats_during_saturation = 0
        launch_thread_name = ""
        launch_saw_cancel_error = False
        provisioning_entered = threading.Event()
        saturation_verified = threading.Event()
        watcher_detected_cancel = threading.Event()
        cancel_requested_event: asyncio.Event | None = None
        active_loop: asyncio.AbstractEventLoop | None = None

        def tracked_cancel_query(job_id: str) -> bool:
            assert provisioning_entered.wait(timeout=10)
            observed_poll_threads.append(threading.current_thread().name)
            return real_is_cancel_requested(job_id)

        async def tracked_watcher(
            job_id: str,
            cancel_event: threading.Event,
            stop_watcher: threading.Event,
        ) -> bool:
            canceled = await real_watcher(job_id, cancel_event, stop_watcher)
            if canceled:
                watcher_detected_cancel.set()
            return canceled

        def record_heartbeat(detail: str) -> None:
            nonlocal heartbeats_during_saturation
            assert detail == "launching"
            if provisioning_entered.is_set():
                heartbeats_during_saturation += 1
            if heartbeats_during_saturation >= 5 and len(observed_poll_threads) >= 2:
                saturation_verified.set()

        async def virtual_sleep(delay: float) -> None:
            observed_sleep_delays.append(delay)
            if (
                saturation_verified.is_set()
                and cancel_requested_event is not None
                and not cancel_requested_event.is_set()
            ):
                await cancel_requested_event.wait()
            await orig_sleep(0)

        def fake_launch(_self, _job, *, endpoint_base_url: str):
            nonlocal launch_thread_name, launch_saw_cancel_error
            launch_thread_name = threading.current_thread().name
            provisioning_entered.set()
            try:
                assert saturation_verified.wait(timeout=10)
                check_launch_cancelled(job.id)
                current_job = HostedHarnessJob.no_workspace_objects.get(id=job.id)
                request_cancellation(current_job, "user_canceled")
            finally:
                if active_loop is not None and cancel_requested_event is not None:
                    active_loop.call_soon_threadsafe(cancel_requested_event.set)
            assert watcher_detected_cancel.wait(timeout=10)
            try:
                check_launch_cancelled(job.id)
            except LaunchCancelledError:
                launch_saw_cancel_error = True
                raise
            raise AssertionError("expected LaunchCancelledError after explicit cancel")

        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.get_sandbox_provider",
            lambda: SimpleNamespace(name="daytona"),
        )
        monkeypatch.setattr(
            gateway_activities, "_is_job_cancel_requested", tracked_cancel_query
        )
        monkeypatch.setattr(gateway_activities, "_watch_launch_cancel", tracked_watcher)
        monkeypatch.setattr(gateway_activities.activity, "in_activity", lambda: True)
        monkeypatch.setattr(gateway_activities.activity, "heartbeat", record_heartbeat)
        monkeypatch.setattr(gateway_activities.asyncio, "sleep", virtual_sleep)
        monkeypatch.setattr(HostedHarnessGateway, "launch", fake_launch)

        async def _run():
            nonlocal active_loop, cancel_requested_event
            active_loop = asyncio.get_running_loop()
            cancel_requested_event = asyncio.Event()
            saturated_default_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="test-saturated-default",
            )
            active_loop.set_default_executor(saturated_default_executor)
            try:
                return await gateway_activities.launch_hosted_harness_job(
                    _gateway_input(str(job.id))
                )
            finally:
                saturated_default_executor.shutdown(wait=True)

        output = asyncio.run(_run())

        assert launch_thread_name.startswith("test-saturated-default")
        assert len(observed_poll_threads) >= 2
        assert all(
            thread_name.startswith("harness-cancel-poll")
            for thread_name in observed_poll_threads
        )
        assert heartbeats_during_saturation >= 5
        assert observed_sleep_delays
        assert all(
            delay == gateway_activities._LAUNCH_HEARTBEAT_INTERVAL_SECONDS
            for delay in observed_sleep_delays
        )
        assert (
            (heartbeats_during_saturation - 1)
            * gateway_activities._LAUNCH_HEARTBEAT_INTERVAL_SECONDS
            > HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS
        )
        assert launch_saw_cancel_error is True
        assert output.canceled is True
        job.refresh_from_db()
        assert job.cancel_requested_at is not None
        assert job.cancel_reason == "user_canceled"

    @pytest.mark.django_db(transaction=True)
    def test_launch_heartbeats_continue_and_no_queries_accumulate_during_blocked_db_poll(
        self, organization, monkeypatch
    ):
        sandbox_payload = {
            **hosted_job_payload(),
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }
        job, _ = create_hosted_job(
            organization,
            sandbox_payload,
            idempotency_key="b19-blocked-db-poll-heartbeats",
        )

        real_is_cancel_requested = gateway_activities._is_job_cancel_requested
        real_watcher = gateway_activities._watch_launch_cancel
        orig_sleep = asyncio.sleep
        poll_lock = threading.Lock()
        total_poll_starts = 0
        active_polls = 0
        max_concurrent_polls = 0
        observed_sleep_delays: list[float] = []
        heartbeats_while_poll_blocked = 0
        launch_saw_cancel_error = False
        provisioning_entered = threading.Event()
        poll_started = threading.Event()
        release_poll = threading.Event()
        heartbeats_during_blocked_poll_ready = threading.Event()
        watcher_detected_cancel = threading.Event()
        cancel_written_event: asyncio.Event | None = None
        active_loop: asyncio.AbstractEventLoop | None = None

        def blocked_cancel_query(job_id: str) -> bool:
            nonlocal total_poll_starts, active_polls, max_concurrent_polls
            assert provisioning_entered.wait(timeout=10)
            with poll_lock:
                total_poll_starts += 1
                active_polls += 1
                max_concurrent_polls = max(max_concurrent_polls, active_polls)
            poll_started.set()
            try:
                assert release_poll.wait(timeout=10)
                return real_is_cancel_requested(job_id)
            finally:
                with poll_lock:
                    active_polls -= 1

        async def tracked_watcher(
            job_id: str,
            cancel_event: threading.Event,
            stop_watcher: threading.Event,
        ) -> bool:
            canceled = await real_watcher(job_id, cancel_event, stop_watcher)
            if canceled:
                watcher_detected_cancel.set()
            return canceled

        def record_heartbeat(detail: str) -> None:
            nonlocal heartbeats_while_poll_blocked
            assert detail == "launching"
            if poll_started.is_set() and not release_poll.is_set():
                heartbeats_while_poll_blocked += 1
            if heartbeats_while_poll_blocked >= 5:
                heartbeats_during_blocked_poll_ready.set()

        async def virtual_sleep(delay: float) -> None:
            observed_sleep_delays.append(delay)
            if (
                heartbeats_during_blocked_poll_ready.is_set()
                and cancel_written_event is not None
                and not cancel_written_event.is_set()
            ):
                await cancel_written_event.wait()
            await orig_sleep(0)

        def fake_launch(_self, _job, *, endpoint_base_url: str):
            nonlocal launch_saw_cancel_error
            provisioning_entered.set()
            try:
                assert heartbeats_during_blocked_poll_ready.wait(timeout=10)
                check_launch_cancelled(job.id)
                with poll_lock:
                    assert total_poll_starts == 1
                    assert active_polls == 1
                current_job = HostedHarnessJob.no_workspace_objects.get(id=job.id)
                request_cancellation(current_job, "user_canceled")
            finally:
                release_poll.set()
                if active_loop is not None and cancel_written_event is not None:
                    active_loop.call_soon_threadsafe(cancel_written_event.set)
            assert watcher_detected_cancel.wait(timeout=10)
            try:
                check_launch_cancelled(job.id)
            except LaunchCancelledError:
                launch_saw_cancel_error = True
                raise
            raise AssertionError("expected LaunchCancelledError after poll unblocked")

        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.get_sandbox_provider",
            lambda: SimpleNamespace(name="daytona"),
        )
        monkeypatch.setattr(
            gateway_activities, "_is_job_cancel_requested", blocked_cancel_query
        )
        monkeypatch.setattr(gateway_activities, "_watch_launch_cancel", tracked_watcher)
        monkeypatch.setattr(gateway_activities.activity, "in_activity", lambda: True)
        monkeypatch.setattr(gateway_activities.activity, "heartbeat", record_heartbeat)
        monkeypatch.setattr(gateway_activities.asyncio, "sleep", virtual_sleep)
        monkeypatch.setattr(HostedHarnessGateway, "launch", fake_launch)

        async def _run():
            nonlocal active_loop, cancel_written_event
            active_loop = asyncio.get_running_loop()
            cancel_written_event = asyncio.Event()
            return await gateway_activities.launch_hosted_harness_job(
                _gateway_input(str(job.id))
            )

        output = asyncio.run(_run())

        assert heartbeats_while_poll_blocked >= 5
        assert observed_sleep_delays
        assert all(
            delay == gateway_activities._LAUNCH_HEARTBEAT_INTERVAL_SECONDS
            for delay in observed_sleep_delays
        )
        assert (
            (heartbeats_while_poll_blocked - 1)
            * gateway_activities._LAUNCH_HEARTBEAT_INTERVAL_SECONDS
            > HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS
        )
        assert total_poll_starts == 1
        assert max_concurrent_polls == 1
        assert launch_saw_cancel_error is True
        assert output.canceled is True
        job.refresh_from_db()
        assert job.cancel_requested_at is not None
        assert job.cancel_reason == "user_canceled"
        stops = stop_history(job)
        assert len(stops) == 1
        assert stops[0]["status"] == RunStopRecord.Status.REQUESTED


@pytest.mark.django_db(transaction=True)
def test_source_acquisition_db_cancel_handled_cleanly_by_launch_activity(
    organization, workspace, monkeypatch, caplog
):
    import logging

    from django.utils import timezone

    from simulate.services.hosted_harness import LaunchStopped
    from simulate.services.hosted_harness_gateway import HostedSourceAcquirer
    from simulate.temporal.activities import hosted_harness_gateway as gw_activities
    from simulate.temporal.workflows.hosted_harness_gateway_workflow import (
        HostedHarnessGatewayInput,
    )

    job, _ = create_hosted_job(
        organization,
        hosted_job_payload(),
        idempotency_key=f"r5-src-cancel-{uuid.uuid4().hex[:8]}",
        workspace=workspace,
    )
    # Seed a prior failed attempt to verify the activity returns attempt_id=""
    # instead of returning the stale attempt_id via the generic except handler.
    HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        state=HostedHarnessAttempt.State.FAILED,
        provider_ref="stale-sbx",
        expires_at=timezone.now() + timedelta(hours=1),
    )

    def _acquire_and_cancel(self, target_job):
        HostedHarnessJob.no_workspace_objects.filter(id=target_job.id).update(
            cancel_requested_at=timezone.now()
        )
        return (b"archive", "abc123")

    monkeypatch.setattr(HostedSourceAcquirer, "acquire", _acquire_and_cancel)
    gateway = HostedHarnessGateway(require_provider=False)
    with pytest.raises(LaunchStopped):
        gateway.launch(job, endpoint_base_url="https://example.test")

    # Reset and run through the Temporal activity; it must catch LaunchStopped cleanly
    # when cancel_requested_at is set, without logging a warning traceback or returning
    # the prior attempt_id.
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        cancel_requested_at=None
    )

    async def _noop_heartbeat(*args, **kwargs):
        return None

    async def _noop_watch(*args, **kwargs):
        return False

    monkeypatch.setattr(gw_activities, "_heartbeat_launch", _noop_heartbeat)
    monkeypatch.setattr(gw_activities, "_watch_launch_cancel", _noop_watch)
    gateway_cls = HostedHarnessGateway
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedHarnessGateway",
        lambda *args, **kwargs: gateway_cls(require_provider=False),
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(
            gw_activities.launch_hosted_harness_job(
                HostedHarnessGatewayInput(
                    job_id=str(job.id),
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                )
            )
        )
    assert result.canceled is True
    assert result.attempt_id == ""
    assert not any(
        "launch cancel cleanup pending" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.django_db(transaction=True)
def test_launch_activity_cancelled_error_only_sets_cancel_event_when_user_requested_stop(
    organization, workspace, monkeypatch
):
    """Temporal-initiated activity cancel (heartbeat/worker shutdown) must NOT mark job canceled."""
    from django.utils import timezone

    from simulate.temporal.activities import hosted_harness_gateway as gw_activities
    from simulate.temporal.workflows.hosted_harness_gateway_workflow import (
        HostedHarnessGatewayInput,
    )

    async def _noop_heartbeat(*args, **kwargs):
        await asyncio.sleep(60)

    async def _noop_watch(*args, **kwargs):
        await asyncio.sleep(60)
        return False

    monkeypatch.setattr(gw_activities, "_heartbeat_launch", _noop_heartbeat)
    monkeypatch.setattr(gw_activities, "_watch_launch_cancel", _noop_watch)

    # Case 1: worker shutdown / heartbeat timeout while cancel_requested_at is None
    job_shutdown, _ = create_hosted_job(
        organization,
        hosted_job_payload(),
        idempotency_key=f"p1-2-worker-shutdown-{uuid.uuid4().hex[:8]}",
        workspace=workspace,
    )
    entered_shutdown = threading.Event()
    release_shutdown = threading.Event()
    observed_shutdown_events: list[threading.Event] = []

    from simulate.services.hosted_harness_gateway import _LAUNCH_CANCEL_EVENT

    class _ShutdownGateway:
        def launch(self, _job, *, endpoint_base_url):
            cancel_event = _LAUNCH_CANCEL_EVENT.get()
            assert cancel_event is not None
            observed_shutdown_events.append(cancel_event)
            entered_shutdown.set()
            release_shutdown.wait(timeout=5)
            if cancel_event.is_set():
                raise LaunchCancelledError("unexpected cancel")
            return SimpleNamespace(
                id=uuid.uuid4(),
                state=HostedHarnessAttempt.State.RUNNING,
                job=_job,
            )

    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedHarnessGateway",
        lambda *args, **kwargs: _ShutdownGateway(),
    )

    async def _run_cancel(
        job_id: str,
        entered_evt: threading.Event,
        release_evt: threading.Event,
    ):
        task = asyncio.create_task(
            gw_activities.launch_hosted_harness_job(
                HostedHarnessGatewayInput(
                    job_id=job_id,
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                )
            )
        )
        try:
            while not entered_evt.is_set():
                if task.done():
                    task.result()
                await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release_evt.set()

    asyncio.run(_run_cancel(str(job_shutdown.id), entered_shutdown, release_shutdown))

    assert len(observed_shutdown_events) == 1
    assert observed_shutdown_events[0].is_set() is False
    job_shutdown.refresh_from_db()
    assert job_shutdown.cancel_requested_at is None
    assert job_shutdown.state != HostedHarnessJob.State.CANCELED

    # Case 2: user stop IS recorded in DB (cancel_requested_at set) -> cancel_event IS set
    job_user_stop, _ = create_hosted_job(
        organization,
        hosted_job_payload(),
        idempotency_key=f"p1-2-user-stop-{uuid.uuid4().hex[:8]}",
        workspace=workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job_user_stop.id).update(
        cancel_requested_at=timezone.now(),
        cancel_reason="user_canceled",
    )
    entered_user = threading.Event()
    release_user = threading.Event()
    observed_user_events: list[threading.Event] = []

    class _UserStopGateway:
        def launch(self, _job, *, endpoint_base_url):
            cancel_event = _LAUNCH_CANCEL_EVENT.get()
            assert cancel_event is not None
            observed_user_events.append(cancel_event)
            entered_user.set()
            release_user.wait(timeout=5)
            return SimpleNamespace(
                id=uuid.uuid4(),
                state=HostedHarnessAttempt.State.RUNNING,
                job=_job,
            )

    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedHarnessGateway",
        lambda *args, **kwargs: _UserStopGateway(),
    )

    asyncio.run(_run_cancel(str(job_user_stop.id), entered_user, release_user))

    assert len(observed_user_events) == 1
    assert observed_user_events[0].is_set() is True


@pytest.mark.django_db
def test_temporal_down_direct_cancel_fallback_in_run_test_and_delete_environment(
    organization, workspace, monkeypatch
):
    """When schedule_deferred_harness_cancel returns False, restore dev direct gateway fallback."""
    from simulate.views.run_test import TestExecutionCancelView

    # Call site 1: TestExecutionCancelView._cancel_hosted_harness_job
    run = RunTest.objects.create(
        name="Temporal down stop fallback",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run,
        status=TestExecution.ExecutionStatus.RUNNING,
    )
    job, _ = create_hosted_job(
        organization,
        hosted_job_payload(),
        idempotency_key=f"p1-3-stop-fallback-{uuid.uuid4().hex[:8]}",
        workspace=workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        test_execution=execution,
        state=HostedHarnessJob.State.RUNNING,
    )
    job.refresh_from_db()

    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda _job_id: (_ for _ in ()).throw(RuntimeError("temporal down")),
    )
    with (
        patch(
            "simulate.tasks.hosted_harness_cancel.schedule_deferred_harness_cancel",
            return_value=False,
        ) as defer_stop,
        patch.object(HostedHarnessGateway, "cancel") as direct_stop,
    ):
        result = TestExecutionCancelView()._cancel_hosted_harness_job(execution, job)

    assert result["success"] is True
    assert result["message"] == "Cancellation signal sent to hosted simulation"
    defer_stop.assert_called_once_with(str(job.id), reason="user_canceled")
    direct_stop.assert_called_once()
    assert direct_stop.call_args.kwargs == {"reason": "user_canceled"}

    # Call site 2: delete_environment
    env_job, _ = create_hosted_job(
        organization,
        hosted_job_payload(),
        idempotency_key=f"p1-3-delete-fallback-{uuid.uuid4().hex[:8]}",
        workspace=workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=env_job.id).update(
        state=HostedHarnessJob.State.RUNNING,
    )
    env_job.refresh_from_db()

    with (
        patch(
            "simulate.tasks.hosted_harness_cancel.schedule_deferred_harness_cancel",
            return_value=False,
        ) as defer_del,
        patch.object(HostedHarnessGateway, "cancel") as direct_del,
    ):
        delete_environment(env_job)

    defer_del.assert_called_once_with(str(env_job.id), reason="environment_deleted")
    direct_del.assert_called_once()
    assert direct_del.call_args.args[0].id == env_job.id
    assert direct_del.call_args.kwargs == {"reason": "environment_deleted"}

    # Call site 2b: if direct gateway cancel ALSO raises on delete, parent is still soft-deleted.
    env_job_err, _ = create_hosted_job(
        organization,
        hosted_job_payload(),
        idempotency_key=f"p1-3-delete-fallback-err-{uuid.uuid4().hex[:8]}",
        workspace=workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=env_job_err.id).update(
        state=HostedHarnessJob.State.RUNNING,
    )
    env_job_err.refresh_from_db()

    with (
        patch(
            "simulate.tasks.hosted_harness_cancel.schedule_deferred_harness_cancel",
            return_value=False,
        ),
        patch.object(
            HostedHarnessGateway,
            "cancel",
            side_effect=RuntimeError("sandbox provider unreachable"),
        ),
    ):
        delete_environment(env_job_err)

    env_job_err.refresh_from_db()
    assert env_job_err.deleted is True


@pytest.mark.django_db(transaction=True)
def test_cleanup_exhaustion_settles_job_and_test_execution_out_of_cancelling(
    organization, workspace
):
    """Exhausting cleanup retries settles job to CANCELED and TestExecution out of CANCELLING."""
    from simulate.constants.live_view import LiveRunStatus
    from simulate.selectors.live_run_status import derive_canceled_live_run_status
    from simulate.services.harness_cancel import cleanup_retry_exhausted_for_job

    run = RunTest.objects.create(
        name="Exhausted cleanup settle",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run,
        status=TestExecution.ExecutionStatus.CANCELLING,
    )
    job, _ = create_hosted_job(
        organization,
        hosted_job_payload(),
        idempotency_key=f"p2-7-settle-exhausted-{uuid.uuid4().hex[:8]}",
        workspace=workspace,
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://example.test",
        provider_ref="sbx-exhausted",
    ).attempt
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        test_execution=execution,
        state=HostedHarnessJob.State.CLEANING_UP,
        cancel_requested_at=_T0,
        cancel_reason="user_canceled",
    )

    with patch(
        "django.utils.timezone.now",
        return_value=_T0 + timedelta(minutes=30),
    ):
        assert cleanup_retry_exhausted_for_job(job.id) is True

    job.refresh_from_db()
    attempt.refresh_from_db()
    execution.refresh_from_db()

    assert job.state == HostedHarnessJob.State.CANCELED
    assert job.cancel_confirmed_by == Confirmation.CLEANUP_FAILED
    assert job.terminal_at is not None
    assert attempt.state == HostedHarnessAttempt.State.CANCELED
    assert execution.status == TestExecution.ExecutionStatus.CANCELLED
    assert derive_canceled_live_run_status(job) == LiveRunStatus.CLEANUP_FAILED


def test_deferred_cancel_task_queue_routes_to_default_in_standalone(monkeypatch):
    """Standalone embedded worker excludes simulation_runner, so deferred cancel uses default."""
    from simulate.temporal.client import _deferred_hosted_harness_cancel_task_queue
    from tfc.temporal import embedded

    monkeypatch.delenv("FI_EMBEDDED_TEMPORAL_WORKER", raising=False)
    monkeypatch.delenv("TEMPORAL_EXCLUDED_QUEUES", raising=False)
    assert _deferred_hosted_harness_cancel_task_queue() == QUEUE_RUNNER

    monkeypatch.setenv("FI_EMBEDDED_TEMPORAL_WORKER", "true")
    assert _deferred_hosted_harness_cancel_task_queue() == QUEUE_DEFAULT

    plans = embedded._worker_plans()
    default_plan = next(plan for plan in plans if plan.queue == QUEUE_DEFAULT)
    assert DeferredHostedHarnessCancelWorkflow in default_plan.workflows
    assert (
        gateway_activities.deferred_cancel_hosted_harness_attempt
        in default_plan.activities
    )

    monkeypatch.setenv("TEMPORAL_EXCLUDED_QUEUES", "")
    assert _deferred_hosted_harness_cancel_task_queue() == QUEUE_RUNNER

    monkeypatch.setenv("TEMPORAL_EXCLUDED_QUEUES", "simulation_runner,default")
    assert _deferred_hosted_harness_cancel_task_queue() == QUEUE_RUNNER


@pytest.mark.django_db(transaction=True)
def test_deferred_cancel_workflow_on_default_queue_settles_standalone_stops(
    organization, workspace, monkeypatch
):
    """DeferredHostedHarnessCancelWorkflow settles remote, sandboxed, and ongoing/skipped stops on default queue."""
    from simulate.models import (
        CallExecution,
        HostedHarnessReceipt,
        HostedHarnessScenario,
        Scenarios,
    )

    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda _job_id: (_ for _ in ()).throw(RuntimeError("workflow not found")),
    )

    run = RunTest.objects.create(
        name="Standalone deferred cancel run",
        organization=organization,
        workspace=workspace,
    )
    ongoing_scenario = Scenarios.objects.create(
        name="Standalone ongoing scenario",
        description="ongoing",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )
    skipped_scenario = Scenarios.objects.create(
        name="Standalone skipped scenario",
        description="skipped",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )

    def _seed_running_job(payload, *, with_skipped=False):
        execution = TestExecution.objects.create(
            run_test=run,
            status=TestExecution.ExecutionStatus.RUNNING,
            total_scenarios=2 if with_skipped else 1,
            total_calls=2 if with_skipped else 1,
        )
        job, _ = create_hosted_job(
            organization,
            payload,
            idempotency_key=f"standalone-cancel-{uuid.uuid4().hex[:10]}",
            workspace=workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            test_execution=execution,
            state=HostedHarnessJob.State.RUNNING,
            current_stage="running",
            current_attempt_number=1,
        )
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            token_hash=uuid.uuid4().hex,
            fence_hash=uuid.uuid4().hex,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            state=HostedHarnessAttempt.State.RUNNING,
        )
        ongoing_call = CallExecution.objects.create(
            test_execution=execution,
            scenario=ongoing_scenario,
            status=CallExecution.CallStatus.ONGOING,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            started_at=datetime.now(UTC),
        )
        skipped_call = None
        if with_skipped:
            skipped_call = CallExecution.objects.create(
                test_execution=execution,
                scenario=skipped_scenario,
                status=CallExecution.CallStatus.CANCELLED,
                simulation_call_type=CallExecution.SimulationCallType.TEXT,
                completed_at=datetime.now(UTC),
                call_metadata={"harness_outcome_status": "skipped"},
            )
            registration = HostedHarnessScenario.no_workspace_objects.create(
                job=job,
                scenario_key=f"skipped-{uuid.uuid4().hex[:8]}",
                scenario=skipped_scenario,
                call_execution=skipped_call,
            )
            HostedHarnessReceipt.no_workspace_objects.create(
                job=job,
                attempt=attempt,
                scenario=registration,
                attempt_number=1,
                digest="sha256:" + "0" * 64,
                status="skipped",
                body={"scenario_key": registration.scenario_key, "status": "skipped"},
            )
        job.refresh_from_db()
        request_cancellation(job, "user_canceled")
        return execution, job, ongoing_call, skipped_call

    remote_exec, remote_job, remote_call, _ = _seed_running_job(
        {
            **hosted_job_payload(),
            "source": {"kind": "remote"},
            "agent": {"connector": "http", "config": {}},
        }
    )
    sandboxed_payload = {
        **hosted_job_payload(),
        "source": {"kind": "archive"},
        "agent": {"connector": "http", "config": {}},
    }
    sandbox_exec, sandbox_job, sandbox_call, _ = _seed_running_job(sandboxed_payload)
    mixed_exec, mixed_job, mixed_ongoing, mixed_skipped = _seed_running_job(
        sandboxed_payload, with_skipped=True
    )

    async def _run_all_on_default_queue():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=QUEUE_DEFAULT,
                workflows=[DeferredHostedHarnessCancelWorkflow],
                activities=[gateway_activities.deferred_cancel_hosted_harness_attempt],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                results = []
                for job in (remote_job, sandbox_job, mixed_job):
                    res = await env.client.execute_workflow(
                        DeferredHostedHarnessCancelWorkflow.run,
                        DeferredHostedHarnessCancelInput(
                            job_id=str(job.id), reason="user_canceled"
                        ),
                        id=f"hosted-harness-cancel-deferred-{job.id}",
                        task_queue=QUEUE_DEFAULT,
                    )
                    results.append(res)
                return results

    outcomes = asyncio.run(_run_all_on_default_queue())
    assert [outcome.state for outcome in outcomes] == [
        HostedHarnessJob.State.CANCELED,
        HostedHarnessJob.State.CANCELED,
        HostedHarnessJob.State.CANCELED,
    ]

    remote_job.refresh_from_db()
    remote_exec.refresh_from_db()
    remote_call.refresh_from_db()
    remote_stop = stop_summary(remote_job)
    assert remote_job.state == HostedHarnessJob.State.CANCELED
    assert remote_exec.status == TestExecution.ExecutionStatus.CANCELLED
    assert remote_call.status == CallExecution.CallStatus.CANCELLED
    assert remote_stop is not None
    assert (
        remote_stop["status"],
        remote_stop["kind"],
        remote_stop["confirmed_by"],
    ) == (RunStopRecord.Status.REQUESTED, "endpoint", None)

    sandbox_job.refresh_from_db()
    sandbox_exec.refresh_from_db()
    sandbox_call.refresh_from_db()
    sandbox_stop = stop_summary(sandbox_job)
    assert sandbox_job.state == HostedHarnessJob.State.CANCELED
    assert sandbox_exec.status == TestExecution.ExecutionStatus.CANCELLED
    assert sandbox_call.status == CallExecution.CallStatus.CANCELLED
    assert sandbox_stop is not None
    assert (
        sandbox_stop["status"],
        sandbox_stop["kind"],
        sandbox_stop["confirmed_by"],
    ) == (RunStopRecord.Status.CONFIRMED, "sandbox", Confirmation.SANDBOX_ABSENT)

    mixed_job.refresh_from_db()
    mixed_exec.refresh_from_db()
    mixed_ongoing.refresh_from_db()
    assert mixed_skipped is not None
    mixed_skipped.refresh_from_db()
    assert mixed_job.state == HostedHarnessJob.State.CANCELED
    assert mixed_exec.status == TestExecution.ExecutionStatus.CANCELLED
    assert mixed_ongoing.status == CallExecution.CallStatus.CANCELLED
    assert mixed_skipped.call_metadata.get("harness_outcome_status") == "skipped"
