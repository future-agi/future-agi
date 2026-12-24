"""Tests for the bounded orphaned execution reservation sweeper."""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import Organization, User, Workspace
from simulate.models.hosted_harness import HostedHarnessJob
from simulate.models.run_test import RunTest
from simulate.models.test_execution import TestExecution
from simulate.services.call_rerun import (
    EVAL_ONLY_CLAIM_KEY,
    EVAL_ONLY_CLAIM_TTL_SECONDS,
)
from simulate.services.stranded_runs_sweep import (
    ORPHAN_RESERVATION_GRACE,
    REASON_ORPHANED_RESERVATION,
    sweep_orphaned_execution_reservations,
    sweep_stranded_test_executions,
)


def _make_execution(
    *,
    org: Organization,
    workspace: Workspace,
    user: User,
    status: str,
    execution_metadata: dict | None = None,
    updated_at=None,
    picked_up: bool = False,
) -> TestExecution:
    run_test = RunTest.objects.create(
        name="Orphan Sweep Test",
        organization=org,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=status,
        picked_up_by_executor=picked_up,
        execution_metadata=execution_metadata if execution_metadata is not None else {},
    )
    if updated_at is not None:
        TestExecution.no_workspace_objects.filter(id=execution.id).update(
            updated_at=updated_at
        )
        execution.refresh_from_db()
    return execution


@pytest.mark.django_db
class TestOrphanedExecutionReservationSweep:
    def test_process_death_in_commit_send_gap_terminalizes_without_starting_work(
        self, organization, workspace, user
    ):
        now = timezone.now()
        expired_at = now - timedelta(seconds=EVAL_ONLY_CLAIM_TTL_SECONDS + 30)
        execution = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={
                EVAL_ONLY_CLAIM_KEY: {
                    "token": "dead-server-claim-1",
                    "claimed_at": expired_at.isoformat(),
                }
            },
            updated_at=expired_at,
        )

        with (
            patch(
                "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.stranded_runs_sweep.workflow_running_by_id",
                return_value=False,
            ),
            patch(
                "simulate.temporal.client.rerun_call_executions",
                side_effect=AssertionError("Must not start paid work during sweep"),
            ),
        ):
            counts = sweep_orphaned_execution_reservations(
                now=now, organization_id=organization.id
            )

        assert counts["terminalized"] == 1
        assert counts["errors"] == 0
        execution.refresh_from_db()
        assert execution.status == TestExecution.ExecutionStatus.FAILED
        assert execution.picked_up_by_executor is False
        assert execution.completed_at == now
        assert execution.error_reason == REASON_ORPHANED_RESERVATION
        assert EVAL_ONLY_CLAIM_KEY not in execution.execution_metadata
        assert (
            execution.execution_metadata["rerun_dispatch_failed"]
            == REASON_ORPHANED_RESERVATION
        )

    def test_active_workflow_and_valid_lease_are_left_unchanged(
        self, organization, workspace, user
    ):
        now = timezone.now()
        expired_at = now - timedelta(seconds=EVAL_ONLY_CLAIM_TTL_SECONDS + 60)
        fresh_at = now - timedelta(seconds=30)

        active_wf_exec = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={"active_rerun_workflow_id": "wf-still-alive"},
            updated_at=expired_at,
            picked_up=True,
        )
        leased_exec = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={
                EVAL_ONLY_CLAIM_KEY: {
                    "token": "live-claim",
                    "claimed_at": fresh_at.isoformat(),
                }
            },
            updated_at=fresh_at,
        )

        with (
            patch(
                "simulate.services.stranded_runs_sweep.workflow_running_by_id",
                side_effect=lambda wf_id: wf_id == "wf-still-alive",
            ),
            patch(
                "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
                return_value=False,
            ),
        ):
            counts = sweep_orphaned_execution_reservations(
                now=now, organization_id=organization.id
            )

        assert counts["terminalized"] == 0
        assert counts["skipped_active"] == 1
        assert counts["skipped_leased"] == 1
        active_wf_exec.refresh_from_db()
        leased_exec.refresh_from_db()
        assert active_wf_exec.status == TestExecution.ExecutionStatus.EVALUATING
        assert active_wf_exec.execution_metadata["active_rerun_workflow_id"] == (
            "wf-still-alive"
        )
        assert leased_exec.status == TestExecution.ExecutionStatus.EVALUATING
        assert leased_exec.execution_metadata[EVAL_ONLY_CLAIM_KEY]["token"] == (
            "live-claim"
        )

    def test_unknown_scheduler_response_fails_safe(self, organization, workspace, user):
        now = timezone.now()
        expired_at = now - timedelta(seconds=EVAL_ONLY_CLAIM_TTL_SECONDS + 60)
        execution = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={
                EVAL_ONLY_CLAIM_KEY: {
                    "token": "ambiguous-claim",
                    "claimed_at": expired_at.isoformat(),
                }
            },
            updated_at=expired_at,
        )

        with patch(
            "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
            side_effect=RuntimeError("temporal unavailable"),
        ):
            counts = sweep_orphaned_execution_reservations(
                now=now, organization_id=organization.id
            )

        assert counts["terminalized"] == 0
        assert counts["errors"] == 1
        execution.refresh_from_db()
        assert execution.status == TestExecution.ExecutionStatus.EVALUATING
        assert execution.execution_metadata[EVAL_ONLY_CLAIM_KEY]["token"] == (
            "ambiguous-claim"
        )

    def test_concurrent_cancel_and_concurrent_retry_are_not_overwritten(
        self, organization, workspace, user
    ):
        now = timezone.now()
        expired_at = now - timedelta(seconds=EVAL_ONLY_CLAIM_TTL_SECONDS + 60)

        cancelled_exec = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={
                EVAL_ONLY_CLAIM_KEY: {
                    "token": "old-cancel-claim",
                    "claimed_at": expired_at.isoformat(),
                }
            },
            updated_at=expired_at,
        )
        retried_exec = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={
                EVAL_ONLY_CLAIM_KEY: {
                    "token": "old-retry-claim",
                    "claimed_at": expired_at.isoformat(),
                }
            },
            updated_at=expired_at,
        )

        def _simulate_concurrent_mutations(exec_id: str) -> bool:
            if exec_id == str(cancelled_exec.id):
                TestExecution.no_workspace_objects.filter(id=cancelled_exec.id).update(
                    status=TestExecution.ExecutionStatus.CANCELLED
                )
            elif exec_id == str(retried_exec.id):
                TestExecution.no_workspace_objects.filter(id=retried_exec.id).update(
                    execution_metadata={
                        EVAL_ONLY_CLAIM_KEY: {
                            "token": "new-retry-claim",
                            "claimed_at": now.isoformat(),
                        }
                    }
                )
            return False

        with patch(
            "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
            side_effect=_simulate_concurrent_mutations,
        ):
            counts = sweep_orphaned_execution_reservations(
                now=now, organization_id=organization.id
            )

        assert counts["terminalized"] == 0
        assert counts["skipped_changed"] == 1
        assert counts["skipped_leased"] == 1
        cancelled_exec.refresh_from_db()
        retried_exec.refresh_from_db()
        assert cancelled_exec.status == TestExecution.ExecutionStatus.CANCELLED
        assert retried_exec.status == TestExecution.ExecutionStatus.EVALUATING
        assert retried_exec.execution_metadata[EVAL_ONLY_CLAIM_KEY]["token"] == (
            "new-retry-claim"
        )

    def test_legacy_statuses_past_grace_terminalized_and_recent_skipped(
        self, organization, workspace, user
    ):
        now = timezone.now()
        old_ts = now - ORPHAN_RESERVATION_GRACE - timedelta(minutes=2)
        recent_ts = now - timedelta(seconds=30)

        legacy_running = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.RUNNING,
            execution_metadata={},
            updated_at=old_ts,
            picked_up=True,
        )
        recent_running = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.RUNNING,
            execution_metadata={},
            updated_at=recent_ts,
            picked_up=True,
        )
        completed_exec = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.COMPLETED,
            execution_metadata={},
            updated_at=old_ts,
        )

        with patch(
            "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
            return_value=False,
        ):
            counts = sweep_orphaned_execution_reservations(
                now=now, organization_id=organization.id
            )

        assert counts["terminalized"] == 1
        assert counts["skipped_recent"] == 1
        legacy_running.refresh_from_db()
        recent_running.refresh_from_db()
        completed_exec.refresh_from_db()
        assert legacy_running.status == TestExecution.ExecutionStatus.FAILED
        assert recent_running.status == TestExecution.ExecutionStatus.RUNNING
        assert completed_exec.status == TestExecution.ExecutionStatus.COMPLETED

    @pytest.mark.parametrize(
        ("run_status", "execution_metadata", "picked_up"),
        [
            # An SDK caller's chats, or prompt chats, still talking or graded.
            ("running", {"grading_snapshot": {"evals": []}}, False),
            ("evaluating", {"grading_snapshot": {"evals": []}}, False),
            # A finished platform run whose evaluations are run again: nothing
            # but its status says so.
            ("evaluating", {"result_sink": "native_temporal"}, False),
            ("evaluating", {"result_sink": "hosted_runner"}, False),
            # A hosted run being graded, for the first time or for an added
            # evaluator: it keeps the mark after its workflow has ended.
            ("evaluating", {"result_sink": "hosted_runner"}, True),
            ("evaluating", {"result_sink": "hosted_harness"}, True),
            # A server died while rerunning one finished chat's evaluations;
            # the run's other chats still go on.
            (
                "running",
                {
                    EVAL_ONLY_CLAIM_KEY: {
                        "token": "dead-claim-on-a-live-run",
                        "claimed_at": "2020-01-01T00:00:00+00:00",
                    }
                },
                False,
            ),
        ],
        ids=[
            "chats",
            "chat-scoring",
            "regrade",
            "hosted-regrade",
            "hosted-scoring",
            "environment-scoring",
            "live-chats",
        ],
    )
    def test_a_run_nothing_reserved_is_left_alone(
        self,
        organization,
        workspace,
        user,
        run_status,
        execution_metadata,
        picked_up,
    ):
        now = timezone.now()
        execution = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=run_status,
            execution_metadata=execution_metadata,
            updated_at=now - timedelta(hours=2),
            picked_up=picked_up,
        )

        with patch(
            "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
            return_value=False,
        ):
            counts = sweep_orphaned_execution_reservations(
                now=now, organization_id=organization.id
            )

        assert counts["terminalized"] == 0
        execution.refresh_from_db()
        assert execution.status == run_status
        assert execution.error_reason is None

    def test_an_environment_run_from_before_result_sinks_is_left_scoring(
        self, organization, workspace, user
    ):
        now = timezone.now()
        execution = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={},
            updated_at=now - timedelta(hours=2),
            picked_up=True,
        )
        HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_test=execution.run_test,
            test_execution=execution,
            run_id=uuid.uuid4(),
            idempotency_key=f"hh-{uuid.uuid4().hex}",
            request_digest=f"sha256:{'0' * 64}",
            schema_version="v1",
            seed=1,
            scenario_count=1,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=now - timedelta(hours=1),
            payload={},
        )

        with (
            patch(
                "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.stranded_runs_sweep.workflow_running_by_id",
                return_value=False,
            ),
        ):
            counts = sweep_orphaned_execution_reservations(
                now=now, organization_id=organization.id
            )

        assert counts["terminalized"] == 0
        execution.refresh_from_db()
        assert execution.status == TestExecution.ExecutionStatus.EVALUATING

    @pytest.mark.parametrize("sink", ["hosted_runner", "hosted_harness"])
    @pytest.mark.parametrize(
        "reservation",
        [
            {
                EVAL_ONLY_CLAIM_KEY: {
                    "token": "dead-claim",
                    "claimed_at": "2020-01-01T00:00:00+00:00",
                }
            },
            {"active_rerun_workflow_id": "wf-gone"},
        ],
        ids=["claim", "workflow"],
    )
    def test_a_lost_evaluation_rerun_of_a_hosted_run_is_still_closed(
        self, organization, workspace, user, sink, reservation
    ):
        now = timezone.now()
        execution = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={"result_sink": sink, **reservation},
            updated_at=now - timedelta(hours=2),
            picked_up=True,
        )

        with (
            patch(
                "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.stranded_runs_sweep.workflow_running_by_id",
                return_value=False,
            ),
        ):
            counts = sweep_orphaned_execution_reservations(
                now=now, organization_id=organization.id
            )

        assert counts["terminalized"] == 1
        execution.refresh_from_db()
        assert execution.status == TestExecution.ExecutionStatus.FAILED
        assert execution.error_reason == REASON_ORPHANED_RESERVATION

    def test_unreserved_runs_do_not_hide_a_lost_reservation(
        self, organization, workspace, user
    ):
        now = timezone.now()
        old_ts = now - timedelta(hours=2)
        for _ in range(3):
            _make_execution(
                org=organization,
                workspace=workspace,
                user=user,
                status=TestExecution.ExecutionStatus.RUNNING,
                execution_metadata={"grading_snapshot": {"evals": []}},
                updated_at=old_ts,
            )
        lost = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={"active_rerun_workflow_id": "wf-gone"},
            updated_at=now - timedelta(hours=1),
            picked_up=True,
        )

        with (
            patch(
                "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.stranded_runs_sweep.workflow_running_by_id",
                return_value=False,
            ),
        ):
            counts = sweep_orphaned_execution_reservations(
                now=now, organization_id=organization.id, batch_limit=2
            )

        assert counts["checked"] == 1
        assert counts["terminalized"] == 1
        lost.refresh_from_db()
        assert lost.status == TestExecution.ExecutionStatus.FAILED

    def test_abandoned_sdk_runs_do_not_hide_a_stranded_platform_run(
        self, organization, workspace, user
    ):
        now = timezone.now()
        ages = {"sdk": 5, "legacy_a": 4, "legacy_b": 3, "stranded": 1}
        runs = {
            name: _make_execution(
                org=organization,
                workspace=workspace,
                user=user,
                status=TestExecution.ExecutionStatus.PENDING,
                execution_metadata=(
                    {"result_sink": "sdk"}
                    if name == "sdk"
                    else {"result_sink": "native_temporal"}
                    if name == "stranded"
                    else {}
                ),
                picked_up=True,
            )
            for name in ages
        }
        for name, hours in ages.items():
            old = now - timedelta(hours=hours)
            TestExecution.no_workspace_objects.filter(id=runs[name].id).update(
                created_at=old, started_at=old, updated_at=old
            )

        with (
            patch(
                "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
                return_value=False,
            ),
            patch("simulate.services.stranded_runs_sweep._BATCH_LIMIT", 1),
        ):
            sweep_stranded_test_executions(now=now)

        for run in runs.values():
            run.refresh_from_db()
        assert runs["stranded"].status == TestExecution.ExecutionStatus.FAILED
        for name in ("sdk", "legacy_a", "legacy_b"):
            assert runs[name].status == TestExecution.ExecutionStatus.PENDING

    def test_scoped_sweep_does_not_mutate_other_organization(
        self, organization, workspace, user
    ):
        now = timezone.now()
        expired_at = now - timedelta(seconds=EVAL_ONLY_CLAIM_TTL_SECONDS + 60)

        other_org = Organization.objects.create(name="Other Sweep Org")
        other_user = User.objects.create_user(
            email="other-sweep-org@example.com",
            password="test-password-123!",
            organization=other_org,
        )
        other_ws = Workspace.objects.create(
            name="Other Sweep Workspace",
            organization=other_org,
            created_by=other_user,
        )

        org_a_exec = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={
                EVAL_ONLY_CLAIM_KEY: {
                    "token": "org-a-stale",
                    "claimed_at": expired_at.isoformat(),
                }
            },
            updated_at=expired_at,
        )
        org_b_exec = _make_execution(
            org=other_org,
            workspace=other_ws,
            user=other_user,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={
                EVAL_ONLY_CLAIM_KEY: {
                    "token": "org-b-stale",
                    "claimed_at": expired_at.isoformat(),
                }
            },
            updated_at=expired_at,
        )

        with patch(
            "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
            return_value=False,
        ):
            counts = sweep_orphaned_execution_reservations(
                now=now, organization_id=organization.id
            )

        assert counts["terminalized"] == 1
        org_a_exec.refresh_from_db()
        org_b_exec.refresh_from_db()
        assert org_a_exec.status == TestExecution.ExecutionStatus.FAILED
        assert org_b_exec.status == TestExecution.ExecutionStatus.EVALUATING

    def test_schedule_registered_in_simulate_schedules(self):
        from tfc.temporal.schedules.simulate import SIMULATE_SCHEDULES

        matches = [
            s
            for s in SIMULATE_SCHEDULES
            if s.schedule_id == "sweep-orphaned-execution-reservations"
        ]
        assert len(matches) == 1
        assert matches[0].activity_name == "sweep_orphaned_execution_reservations"
        assert matches[0].interval_seconds == 300
