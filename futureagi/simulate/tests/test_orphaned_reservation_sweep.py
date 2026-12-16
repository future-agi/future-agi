"""Tests for the bounded orphaned execution reservation sweeper."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import Organization, User, Workspace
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
        )
        recent_running = _make_execution(
            org=organization,
            workspace=workspace,
            user=user,
            status=TestExecution.ExecutionStatus.RUNNING,
            execution_metadata={},
            updated_at=recent_ts,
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
