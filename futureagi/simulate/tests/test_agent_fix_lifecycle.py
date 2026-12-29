"""Lifecycle, completion notifications, out-of-budget continue, stale re-check,
and disposition menu for Epochs."""

from __future__ import annotations

import asyncio
import io
import tarfile
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.ai_model import AIModel
from simulate.models import (
    AgentFixCandidate,
    AgentFixIssueJob,
    AgentFixRun,
    EvidenceImport,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import (
    BUDGET_CREDITS_MAX,
    CandidateOutcome,
    CheckRunRequest,
    Ending,
    EngineReport,
    FixStep,
    StoppedAtBudget,
)
from simulate.pydantic_schemas.agent_fix_issue import IssueJobEnding, IssueLaunch
from simulate.selectors.agent_fix import (
    agent_moved_on,
    committed_usd,
    engine_brief,
    estimated_seconds_remaining,
    fix_deadline,
    fix_runs_for_read,
    is_continuable,
    queue_deadline,
    recheck_preview,
)
from simulate.selectors.agent_fix_verify import preload_epoch_context
from simulate.services.agent_fix_engine import (
    apply_report,
    candidate_patch,
    start_check_run,
    store_candidate_patch,
)
from simulate.services.agent_fix_github import open_pull_request
from simulate.services.agent_fix_issue import _set_ending
from simulate.services.agent_fix_notify import (
    notify_fix_run_completed,
    notify_issue_job_ended,
)
from simulate.services.agent_fix_runs import (
    close_fix_run,
    continue_fix_run,
    request_stop,
    require_shippable,
    set_fix_run_disposition,
)
from simulate.services.agent_fix_verify import (
    RECHECK_BASELINE_LABEL,
    RECHECK_CANDIDATE_LABEL,
    advance_verify_change,
    prepare_recheck_candidate,
    start_recheck_fix_run,
)
from simulate.services.hosted_harness import HostedHarnessError, run_idempotency_key
from simulate.services.hosted_harness_gateway import load_source_archive
from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.agent_fix import (
    AgentFixCloseInput,
    AgentFixVerifyInput,
    AgentFixVerifyLook,
)
from simulate.temporal.workflows.agent_fix_verify_workflow import AgentFixVerifyWorkflow
from simulate.tests.test_agent_fix_api import BASE, _connect_github
from simulate.tests.test_agent_fix_api import browser_client as browser_client
from simulate.tests.test_agent_fix_api import entitled as entitled
from simulate.tests.test_agent_fix_services import (
    KEYS,
    _check,
    _fix_run,
    _receipts,
    _run,
    _runtime,
    _tree,
)
from simulate.tests.test_agent_fix_services import (
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_agent_fix_verify import _add_candidate_version
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.email_unsubscribe import CATEGORY_LABELS, EPOCH_COMPLETION
from tracer.models.project import Project
from tracer.models.trace_error_analysis import TraceErrorGroup

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("dollar_credit_client")]


def _tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name=f"source/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _attach_winner(
    fix_run: AgentFixRun,
    environment: HostedHarnessJob,
    *,
    outcome: str = CandidateOutcome.WINNER.value,
    attempt: int = 1,
    base_files: dict[str, bytes] | None = None,
    cand_files: dict[str, bytes] | None = None,
    pull_request_url: str = "",
) -> AgentFixCandidate:
    cand_ver = _add_candidate_version(environment, description="candidate v")
    base = base_files or {"agent.py": b"line1\nline2\nline3\n"}
    changed = cand_files or {"agent.py": b"line1\nline2_fixed\nline3\n"}
    patch_bytes = candidate_patch(base, changed, [])
    patch_key = store_candidate_patch(fix_run, 1, patch_bytes)
    return AgentFixCandidate.no_workspace_objects.create(
        fix_run=fix_run,
        attempt=attempt,
        agent_version=cand_ver,
        patch_object_key=patch_key,
        summary="Fix greeting handling",
        outcome=outcome,
        pull_request_url=pull_request_url,
        verdict={
            "accepted": outcome == CandidateOutcome.WINNER.value,
            "reason": "passed every tier"
            if outcome == CandidateOutcome.WINNER.value
            else "screen only",
            "must_pass_regressions": [],
            "tiers": [
                {"name": "target", "status": "passed", "detail": "2/2"},
                {"name": "held-back", "status": "passed", "detail": "1/1"},
                {"name": "must-pass", "status": "passed", "detail": "1/1"},
            ],
        },
    )


class TestTimeEstimateAndNotifications:
    def test_estimated_seconds_remaining_is_honest_before_and_after_first_check(
        self, source_run, user
    ):
        fix = _fix_run(source_run, state=AgentFixRun.State.RUNNING, created_by=user)
        fix.step = FixStep.SEARCH.value
        fix.plan = {
            "target": 2,
            "held_back": 1,
            "must_pass": 1,
            "protected": 1,
            "max_candidates": 4,
            "repeats": 2,
            "baseline_spread_pts": 0,
        }
        fix.started_at = timezone.now() - timedelta(minutes=2)
        fix.save(update_fields=["step", "plan", "started_at"])

        loaded = fix_runs_for_read(
            AgentFixRun.no_workspace_objects.filter(id=fix.id)
        ).first()
        assert loaded is not None
        assert estimated_seconds_remaining(loaded) is None

        # Complete one check run taking 90 seconds -> median 90s * remaining steps, clamped to deadline.
        now = timezone.now()
        check = _check(fix, label="c1-screen")
        HostedHarnessJob.no_workspace_objects.filter(id=check.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            created_at=now - timedelta(seconds=90),
            terminal_at=now,
        )
        loaded = fix_runs_for_read(
            AgentFixRun.no_workspace_objects.filter(id=fix.id)
        ).first()
        assert loaded is not None
        est = estimated_seconds_remaining(loaded)
        assert est is not None
        assert 0 < est <= int(fix.request["max_minutes"] * 60)

        # Once terminal, estimate returns None.
        AgentFixRun.no_workspace_objects.filter(id=fix.id).update(
            state=AgentFixRun.State.READY, finished_at=now
        )
        loaded = fix_runs_for_read(
            AgentFixRun.no_workspace_objects.filter(id=fix.id)
        ).first()
        assert loaded is not None
        assert estimated_seconds_remaining(loaded) is None

    def test_notify_toggle_endpoint_and_409_on_finished(
        self, browser_client, entitled, source_run, user
    ):
        fix = _fix_run(source_run, state=AgentFixRun.State.RUNNING, created_by=user)

        # Toggle ON
        resp = browser_client.post(f"{BASE}/{fix.id}/notify/", {}, format="json")
        assert resp.status_code == 200, resp.data
        assert resp.data == {"notify_me": True}
        fix.refresh_from_db()
        assert str(user.id) in fix.notify_user_ids

        # Detail reflects notify_me=True
        detail = browser_client.get(f"{BASE}/{fix.id}/")
        assert detail.status_code == 200
        assert detail.data["notify_me"] is True

        # Toggle OFF
        resp2 = browser_client.post(f"{BASE}/{fix.id}/notify/", {}, format="json")
        assert resp2.status_code == 200
        assert resp2.data == {"notify_me": False}

        # Finished epoch refuses subscribing with 409
        AgentFixRun.no_workspace_objects.filter(id=fix.id).update(
            state=AgentFixRun.State.READY, finished_at=timezone.now()
        )
        refused = browser_client.post(
            f"{BASE}/{fix.id}/notify/", {"enabled": True}, format="json"
        )
        assert refused.status_code == 409
        assert refused.data["error"] == "fix_run_finished"

    def test_atomic_single_send_active_membership_check_and_fail_open(
        self, source_run, user, organization
    ):
        assert EPOCH_COMPLETION in CATEGORY_LABELS
        user_model = get_user_model()
        removed_user = user_model.objects.create_user(
            email=f"removed-{uuid.uuid4().hex[:8]}@example.com",
            password="pw",
            organization=organization,
        )
        # Deactivated org membership must be excluded at send time (even if legacy user.organization matches).
        OrganizationMembership.no_workspace_objects.create(
            organization=organization,
            user=removed_user,
            is_active=False,
            deleted=False,
        )
        OrganizationMembership.no_workspace_objects.get_or_create(
            organization=organization,
            user=user,
            defaults={"is_active": True, "deleted": False},
        )

        fix = _fix_run(source_run, state=AgentFixRun.State.RUNNING, created_by=user)
        fix.notify_user_ids = [str(user.id), str(removed_user.id)]
        fix.save(update_fields=["notify_user_ids"])

        with patch(
            "simulate.services.agent_fix_notify.email_helper", return_value=1
        ) as send_mail:
            close_fix_run(fix.id, AgentFixRun.State.READY)
            # Second close / retry MUST NOT send again because notified_at was claimed atomically.
            close_fix_run(fix.id, AgentFixRun.State.READY)
            assert notify_fix_run_completed(fix.id) == 0

        assert send_mail.call_count == 1
        kwargs = send_mail.call_args.kwargs
        assert kwargs["to_email_list"] == [user.email]
        assert kwargs["notification_category"] == EPOCH_COMPLETION
        fix.refresh_from_db()
        assert fix.notified_at is not None

        # Fail-open when email_helper raises
        fix2 = _fix_run(source_run, state=AgentFixRun.State.RUNNING, created_by=user)
        fix2.notify_user_ids = [str(user.id)]
        fix2.save(update_fields=["notify_user_ids"])
        with patch(
            "simulate.services.agent_fix_notify.email_helper",
            side_effect=RuntimeError("smtp down"),
        ):
            closed = close_fix_run(fix2.id, AgentFixRun.State.NO_IMPROVEMENT)
        assert closed.state == AgentFixRun.State.NO_IMPROVEMENT

    def _notified(self, source_run, creator, *subscribers):
        fix = _fix_run(source_run, state=AgentFixRun.State.RUNNING, created_by=creator)
        fix.notify_user_ids = [str(one.id) for one in subscribers]
        fix.save(update_fields=["notify_user_ids"])
        with patch(
            "simulate.services.agent_fix_notify.email_helper", return_value=1
        ) as send_mail:
            close_fix_run(fix.id, AgentFixRun.State.READY)
        if not send_mail.called:
            return []
        return sorted(send_mail.call_args.kwargs["to_email_list"])

    def _account(self, organization, role, level):
        account = get_user_model().objects.create_user(
            email=f"epoch-{uuid.uuid4().hex[:8]}@example.com",
            password="pw",
            organization=organization,
            organization_role=role,
        )
        membership = OrganizationMembership.no_workspace_objects.create(
            organization=organization,
            user=account,
            role=role,
            level=level,
            is_active=True,
        )
        return account, membership

    @pytest.mark.parametrize("change", ["removed", "deactivated"])
    def test_a_member_is_notified_while_they_hold_a_workspace_seat(
        self, change, source_run, user, organization
    ):
        workspace = source_run.workspace
        member, membership = self._account(
            organization, OrganizationRoles.MEMBER, Level.MEMBER
        )
        WorkspaceMembership.no_workspace_objects.filter(workspace=workspace).delete()
        seat = WorkspaceMembership.no_workspace_objects.create(
            user=member,
            workspace=workspace,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=membership,
            is_active=True,
        )
        assert self._notified(source_run, user, member) == [member.email]

        if change == "removed":
            seat.delete()
        else:
            seat.is_active = False
            seat.save(update_fields=["is_active"])

        # An owner opens every workspace, so needs no seat in this one.
        assert self._notified(source_run, user, member, user) == [user.email]

    def test_an_admin_is_notified_without_a_workspace_seat(
        self, source_run, user, organization
    ):
        admin, membership = self._account(
            organization, OrganizationRoles.ADMIN, Level.ADMIN
        )
        # An owner whose account predates membership rows keeps their role's access.
        early_owner = get_user_model().objects.create_user(
            email=f"early-{uuid.uuid4().hex[:8]}@example.com",
            password="pw",
            organization=organization,
            organization_role=OrganizationRoles.OWNER,
        )
        OrganizationMembership.all_objects.filter(user=early_owner).delete()
        assert self._notified(source_run, user, admin, early_owner) == sorted(
            [admin.email, early_owner.email]
        )

        membership.is_active = False
        membership.save(update_fields=["is_active"])
        assert self._notified(source_run, user, admin) == []

    def test_issue_job_pre_epoch_ending_notifies_once(
        self, environment, user, organization
    ):
        project = Project.objects.create(
            name="notify-proj",
            organization=organization,
            workspace=environment.workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        issue = TraceErrorGroup.objects.create(
            cluster_id=f"c-{uuid.uuid4().hex[:8]}",
            project=project,
            error_type="investigation_finding",
            title="Greeting breaks",
        )
        imp = EvidenceImport.no_workspace_objects.create(
            organization=organization,
            workspace=environment.workspace,
            environment=environment,
            source_kind=EvidenceImport.SourceKind.SESSION,
            project=project,
            source_issue=issue,
            created_by=user,
        )
        job = AgentFixIssueJob.no_workspace_objects.create(
            organization=organization,
            workspace=environment.workspace,
            environment=environment,
            evidence_import=imp,
            created_by=user,
            launch=IssueLaunch(
                surfaces=["prompt"],
                budget_credits=500,
                notify_user_ids=[str(user.id)],
            ).model_dump(mode="json"),
        )
        OrganizationMembership.no_workspace_objects.get_or_create(
            organization=organization,
            user=user,
            defaults={"is_active": True, "deleted": False},
        )
        with (
            patch(
                "simulate.services.agent_fix_notify.email_helper", return_value=1
            ) as send_mail,
        ):
            with TestCase.captureOnCommitCallbacks(execute=True):
                _set_ending(
                    job,
                    IssueJobEnding(
                        code="issue_epoch_not_reproduced",
                        message="Did not reproduce.",
                    ),
                )
            # Call directly again -> already claimed via ending["notified_at"]
            assert notify_issue_job_ended(job.id) == 0

        assert send_mail.call_count == 1
        assert send_mail.call_args.kwargs["notification_category"] == EPOCH_COMPLETION


class TestBudgetPreservationAndContinue:
    def test_out_of_budget_allows_verified_winner_and_refuses_screen_only_finalist(
        self, environment, source_run, user, storage
    ):
        fix = _fix_run(
            source_run, state=AgentFixRun.State.OUT_OF_BUDGET, created_by=user
        )
        winner = _attach_winner(fix, environment, outcome=CandidateOutcome.WINNER.value)
        # Verified winner on OUT_OF_BUDGET is shippable!
        require_shippable(winner, override_reason="")

        fix_finalist = _fix_run(
            source_run, state=AgentFixRun.State.OUT_OF_BUDGET, created_by=user
        )
        finalist = _attach_winner(
            fix_finalist, environment, outcome=CandidateOutcome.FINALIST.value
        )
        # Screen-only finalist is preserved (not discarded) on close, but NEVER shippable.
        close_fix_run(fix_finalist.id, AgentFixRun.State.OUT_OF_BUDGET)
        finalist.agent_version.refresh_from_db()
        assert finalist.agent_version.deleted is False
        with pytest.raises(HostedHarnessError) as exc_info:
            require_shippable(finalist, override_reason="")
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "fix_candidate_not_proven"

        # Closed (dismissed/superseded) verified winner cannot ship until reopened.
        set_fix_run_disposition(fix, closed_as="dismissed", user=user)
        winner.refresh_from_db()
        with pytest.raises(HostedHarnessError) as closed_exc:
            require_shippable(winner, override_reason="")
        assert closed_exc.value.status_code == 409
        assert closed_exc.value.code == "fix_run_closed"
        set_fix_run_disposition(fix, closed_as=None, user=user)
        winner.refresh_from_db()
        require_shippable(winner, override_reason="")

    def test_engine_report_persists_stopped_at_budget(self, source_run, user):
        fix = _fix_run(source_run, state=AgentFixRun.State.RUNNING, created_by=user)
        apply_report(
            fix,
            EngineReport(
                stage="done",
                ending=Ending.OUT_OF_BUDGET,
                summary="Stopped at budget after trying 2 of 4 candidates.",
                stopped_at_budget=StoppedAtBudget(tried=2, of=4),
            ),
        )
        fix.refresh_from_db()
        assert fix.state == AgentFixRun.State.OUT_OF_BUDGET
        assert fix.report["stopped_at_budget"] == {"tried": 2, "of": 4}

    def test_out_of_time_allows_verified_winner_refuses_finalist_and_notifies(
        self, environment, source_run, user, organization, storage
    ):
        fix = _fix_run(
            source_run,
            state=AgentFixRun.State.OUT_OF_TIME,
            budget_usd=BUDGET_CREDITS_MAX / 100,
            created_by=user,
        )
        winner = _attach_winner(fix, environment, outcome=CandidateOutcome.WINNER.value)
        require_shippable(winner, override_reason="")
        # Still continuable on OUT_OF_TIME even when credits are already at max 50,000!
        assert is_continuable(fix) is True

        fix_finalist = _fix_run(
            source_run, state=AgentFixRun.State.OUT_OF_TIME, created_by=user
        )
        finalist = _attach_winner(
            fix_finalist, environment, outcome=CandidateOutcome.FINALIST.value
        )
        close_fix_run(fix_finalist.id, AgentFixRun.State.OUT_OF_TIME)
        finalist.agent_version.refresh_from_db()
        assert finalist.agent_version.deleted is False
        with pytest.raises(HostedHarnessError) as exc_info:
            require_shippable(finalist, override_reason="")
        assert exc_info.value.status_code == 422
        assert "time limit" in exc_info.value.message

        OrganizationMembership.no_workspace_objects.get_or_create(
            organization=organization,
            user=user,
            defaults={"is_active": True, "deleted": False},
        )
        AgentFixRun.no_workspace_objects.filter(id=fix.id).update(
            notify_user_ids=[str(user.id)], notified_at=None
        )
        with patch(
            "simulate.services.agent_fix_notify.email_helper", return_value=1
        ) as send_mail:
            assert notify_fix_run_completed(fix.id) == 1
        assert "Stopped at time limit" in send_mail.call_args.kwargs["mail_subject"]

    def test_continue_resumes_same_row_in_place_with_budget_or_time_or_both(
        self,
        browser_client,
        entitled,
        source_run,
        user,
        temporal,
        any_suite_may_launch,
    ):
        fix = _fix_run(
            source_run,
            state=AgentFixRun.State.OUT_OF_BUDGET,
            budget_usd=10.0,
            created_by=user,
        )
        AgentFixRun.no_workspace_objects.filter(id=fix.id).update(
            spent_usd=Decimal("8.50"),
            finished_at=timezone.now(),
            failure={"code": "x", "message": "m"},
            report={"ending": "out_of_budget", "summary": "s"},
            sandbox_ref="sbx-1",
            notified_at=timezone.now(),
        )

        # Empty body or cap over BUDGET_CREDITS_MAX refused with 400.
        assert (
            browser_client.post(
                f"{BASE}/{fix.id}/continue/", {}, format="json"
            ).status_code
            == 400
        )
        too_high = browser_client.post(
            f"{BASE}/{fix.id}/continue/",
            {"budget_credits": BUDGET_CREDITS_MAX + 1},
            format="json",
        )
        assert too_high.status_code == 400

        # A caller that names no unit counts in $0.01 credits: 1000 is $10, not above
        # the lineage's $10, and the answer says so in its credits.
        with patch("simulate.services.agent_fix_runs.require_agent_fix_usage"):
            cents_too_low = browser_client.post(
                f"{BASE}/{fix.id}/continue/",
                {"budget_credits": 1000},
                format="json",
                HTTP_X_FI_CREDIT_UNIT="",
            )
            assert cents_too_low.status_code == 400
            assert cents_too_low.data["error"] == "fix_budget_too_low"
            assert "higher than 1,000 credits" in cents_too_low.data["message"]

        # Budget <= current lineage budget refused with 400
        with patch(
            "simulate.services.agent_fix_runs.require_agent_fix_usage"
        ) as credit_check:
            too_low = browser_client.post(
                f"{BASE}/{fix.id}/continue/",
                {"budget_credits": 10},
                format="json",
            )
            assert too_low.status_code == 400
            assert too_low.data["error"] == "fix_budget_too_low"
            credit_check.assert_called_once()

        # Valid continuation raises budget + optional extra time IN PLACE (same fix.id!)
        with (
            patch(
                "simulate.services.agent_fix_runs.require_agent_fix_usage"
            ) as credit_check,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            ok = browser_client.post(
                f"{BASE}/{fix.id}/continue/",
                {"budget_credits": 25, "extra_minutes": 45, "notify_me": True},
                format="json",
            )
        assert ok.status_code == 201, ok.data
        credit_check.assert_called_once()
        temporal.start.assert_called_once_with(str(fix.id), segment=1)
        assert AgentFixRun.no_workspace_objects.count() == 1
        assert ok.data["id"] == str(fix.id)
        assert ok.data["state"] == AgentFixRun.State.QUEUED
        assert ok.data["retried_from_id"] is None
        assert ok.data["finished_at"] is None
        assert ok.data["failure"] is None
        assert ok.data["report"] is None
        assert ok.data["request"]["budget_credits"] == 25.0
        assert ok.data["request"]["continued_from_budget_credits"] == 10.0
        assert ok.data["request"]["lineage_budget_credits"] == 25.0
        assert ok.data["request"]["max_minutes"] == 75
        assert ok.data["lineage_budget_credits"] == 25.0
        assert ok.data["notify_me"] is True

        # Reopened active row refuses concurrent duplicate continue with 409
        with patch("simulate.services.agent_fix_runs.require_agent_fix_usage"):
            dup = browser_client.post(
                f"{BASE}/{fix.id}/continue/",
                {"budget_credits": 30},
                format="json",
            )
        assert dup.status_code == 409
        assert dup.data["error"] == "fix_not_continuable"

        # Now pause same row in OUT_OF_TIME even at MAX credits (50,000): time-only continue works!
        AgentFixRun.no_workspace_objects.filter(id=fix.id).update(
            state=AgentFixRun.State.OUT_OF_TIME,
            finished_at=timezone.now(),
            sandbox_ref="sbx-2",
            notified_at=timezone.now(),
            request={
                **ok.data["request"],
                "budget_usd": float(BUDGET_CREDITS_MAX),
                "lineage_budget_usd": float(BUDGET_CREDITS_MAX),
            },
        )
        fix.refresh_from_db()
        assert is_continuable(fix) is True
        temporal.start.reset_mock()
        with (
            patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            ok_time = browser_client.post(
                f"{BASE}/{fix.id}/continue/",
                {"extra_minutes": 60},
                format="json",
            )
        assert ok_time.status_code == 201, ok_time.data
        assert ok_time.data["id"] == str(fix.id)
        assert ok_time.data["state"] == AgentFixRun.State.QUEUED
        assert ok_time.data["request"]["budget_credits"] == float(BUDGET_CREDITS_MAX)
        assert ok_time.data["request"]["max_minutes"] == 135
        temporal.start.assert_called_once_with(str(fix.id), segment=2)
        fix.refresh_from_db()
        assert fix.engine_notes["segment_max_minutes"] == 60
        assert fix.engine_notes["resume_segment"] == 2
        # Prior sandbox_ref stays recorded so segment 2's launch()/release() deletes it cleanly.
        assert fix.sandbox_ref == "sbx-2"
        assert fix.notified_at is None

        # On OUT_OF_BUDGET, cap at BUDGET_CREDITS_MAX makes is_continuable False
        AgentFixRun.no_workspace_objects.filter(id=fix.id).update(
            state=AgentFixRun.State.OUT_OF_BUDGET,
        )
        fix.refresh_from_db()
        assert is_continuable(fix) is False
        with pytest.raises(HostedHarnessError):
            continue_fix_run(fix, budget_credits=BUDGET_CREDITS_MAX + 100, user=user)

    @pytest.mark.parametrize(
        ("state", "taken", "unit", "expected_usd", "expected_credits"),
        [
            (
                AgentFixRun.State.OUT_OF_BUDGET,
                {"budget_credits": 25},
                {"HTTP_X_FI_CREDIT_UNIT": "usd_1"},
                25.0,
                25,
            ),
            (
                AgentFixRun.State.OUT_OF_BUDGET,
                {"budget_credits": 2500},
                {"HTTP_X_FI_CREDIT_UNIT": ""},
                25.0,
                2500,
            ),
            (
                AgentFixRun.State.OUT_OF_TIME,
                {"extra_minutes": 60},
                {"HTTP_X_FI_CREDIT_UNIT": ""},
                10.0,
                1000,
            ),
        ],
        ids=["current-page", "cent-credits-page", "time-only-from-old-page"],
    )
    def test_continue_converts_a_budget_from_a_page_that_counts_old_credits(
        self,
        browser_client,
        entitled,
        source_run,
        user,
        temporal,
        any_suite_may_launch,
        state,
        taken,
        unit,
        expected_usd,
        expected_credits,
    ):
        """A caller that omits X-FI-Credit-Unit (even with Origin) counts in $0.01 credits."""
        fix = _fix_run(source_run, state=state, budget_usd=10.0, created_by=user)
        AgentFixRun.no_workspace_objects.filter(id=fix.id).update(
            spent_usd=Decimal("8.50"), finished_at=timezone.now()
        )

        def extend(body, **headers):
            with (
                patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                return browser_client.post(
                    f"{BASE}/{fix.id}/continue/",
                    body,
                    format="json",
                    HTTP_ORIGIN="https://app.example.com",
                    **headers,
                )

        extended = extend(taken, **unit)
        assert extended.status_code == 201, extended.data
        assert extended.data["state"] == AgentFixRun.State.QUEUED
        assert extended.data["lineage_budget_credits"] == expected_credits
        fix.refresh_from_db()
        assert fix.request["budget_usd"] == expected_usd

    def test_continue_counts_check_run_spend_and_sets_cumulative_budget(
        self,
        source_run,
        user,
        temporal,
        any_suite_may_launch,
    ):
        fix = _fix_run(
            source_run,
            state=AgentFixRun.State.RUNNING,
            budget_usd=10.0,
            created_by=user,
        )
        check_run = _check(fix, label="c1-screen")
        HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            fix_cost_usd=Decimal("9.50"),
        )
        AgentFixRun.no_workspace_objects.filter(id=fix.id).update(
            state=AgentFixRun.State.OUT_OF_BUDGET,
            spent_usd=Decimal("0.50"),
            finished_at=timezone.now(),
        )
        fix.refresh_from_db()

        # In-place cumulative budget = $15.00; committed remains $10.00 ($5.00 headroom for worker).
        with patch("simulate.services.agent_fix_runs.require_agent_fix_usage"):
            resumed = continue_fix_run(fix, budget_credits=15, user=user)
        assert resumed.id == fix.id
        assert Decimal(str(resumed.request["budget_usd"])) == Decimal("15.0")
        assert Decimal(str(resumed.request["lineage_budget_usd"])) == Decimal("15.0")
        assert committed_usd(resumed) == Decimal("10.0000")
        brief = engine_brief(resumed)
        assert brief.request.budget_usd == 15.0
        assert brief.committed_usd == 10.0

    def test_inplace_checkpoint_hidden_from_user_and_preserves_pending_candidates_variations_and_winner(
        self,
        browser_client,
        entitled,
        environment,
        source_run,
        user,
        storage,
        temporal,
        any_suite_may_launch,
    ):
        from simulate.models import HarnessSuiteVersion
        from simulate.models.harness_versioning import (
            HashKind,
            VersionOrigin,
            VersionStatus,
        )
        from simulate.services.agent_fix_runs import drop_variation_rows
        from simulate.services.agent_fix_sweep import sweep_variation_rows

        fix = _fix_run(source_run, state=AgentFixRun.State.RUNNING, created_by=user)
        winner = _attach_winner(fix, environment, outcome=CandidateOutcome.WINNER.value)
        pending_ver = _add_candidate_version(environment, description="pending attempt")
        pending = AgentFixCandidate.objects.create(
            fix_run=fix,
            attempt=2,
            agent_version=pending_ver,
            patch_object_key="k2",
            summary="in-progress attempt",
            outcome=CandidateOutcome.PENDING,
        )

        # Intermediate heartbeat persists checkpoint inside engine_notes["_checkpoint"] only
        ckpt_1 = {
            "v": 1,
            "candidates": [{"attempt": 2, "stage": "verify"}],
            "secret_marker": "internal",
        }
        apply_report(
            fix, EngineReport(stage="Search", step=FixStep.SEARCH, checkpoint=ckpt_1)
        )
        fix.refresh_from_db()
        assert fix.engine_notes["_checkpoint"] == ckpt_1

        # Later pause report (OUT_OF_TIME) preserves existing WINNER and PENDING candidates
        ckpt_2 = {
            "v": 1,
            "candidates": [{"attempt": 2, "stage": "verify"}],
            "paused": True,
        }
        apply_report(
            fix,
            EngineReport(
                stage="Verify",
                step=FixStep.VERIFY,
                ending=Ending.OUT_OF_TIME,
                summary="Stopped at time limit.",
                candidates=[
                    {
                        "candidate_id": str(winner.id),
                        "outcome": CandidateOutcome.FINALIST,
                    }
                ],
                checkpoint=ckpt_2,
            ),
        )
        winner.refresh_from_db()
        pending.refresh_from_db()
        pending_ver.refresh_from_db()
        fix.refresh_from_db()
        assert fix.state == AgentFixRun.State.OUT_OF_TIME
        assert winner.outcome == CandidateOutcome.WINNER
        assert pending.outcome == CandidateOutcome.PENDING
        assert pending_ver.deleted is False
        assert fix.engine_notes["_checkpoint"] == ckpt_2
        assert "checkpoint" not in (fix.report or {})

        # User detail read never leaks internal checkpoint
        detail = browser_client.get(f"{BASE}/{fix.id}/")
        assert detail.status_code == 200
        assert "checkpoint" not in (detail.data.get("report") or {})
        assert "_checkpoint" not in str(detail.data)
        assert detail.data["state"] == AgentFixRun.State.OUT_OF_TIME

        # Private variation rows stay protected while paused with closed_as=""
        suite = HarnessSuiteVersion.no_workspace_objects.create(
            job=environment,
            organization=fix.organization,
            workspace=fix.workspace,
            status=VersionStatus.ACTIVE,
            origin=VersionOrigin.FIX,
            hash=f"fix-suite-{fix.id.hex}",
            hash_kind=HashKind.TREE_V1,
            archive_object_key="",
            archive_sha256="",
            archive_size=0,
            fix_run=fix,
            documents={"variations": {"var-1": "s1"}},
        )
        AgentFixRun.no_workspace_objects.filter(id=fix.id).update(suite_version=suite)
        with patch(
            "simulate.services.agent_fix_sweep.drop_variation_rows"
        ) as drop_mock:
            sweep_variation_rows(timezone.now())
        drop_mock.assert_not_called()

        # Continue in place -> engine_brief receives checkpoint & launch >= 1
        with patch("simulate.services.agent_fix_runs.require_agent_fix_usage"):
            resumed = continue_fix_run(fix, extra_minutes=30, user=user)
        brief = engine_brief(resumed)
        assert brief.checkpoint == ckpt_2
        assert brief.launch is not None and brief.launch >= 1
        assert callable(drop_variation_rows)

    def test_inplace_resume_anchors_deadlines_attempts_check_runs_and_workflow_segments(
        self,
        source_run,
        user,
        temporal,
        settings,
        any_suite_may_launch,
    ):
        from simulate.services.agent_fix_sandbox import claim

        settings.AGENT_FIX_MAX_SANDBOX_ATTEMPTS = 2
        now = timezone.now()
        fix = _fix_run(
            source_run,
            state=AgentFixRun.State.RUNNING,
            budget_usd=15.0,
            created_by=user,
        )
        completed_base = _check(fix, label="baseline-r1")
        HostedHarnessJob.no_workspace_objects.filter(id=completed_base.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            agent_version_id=fix.base_agent_version_id,
            environment_version_id=fix.environment.environment_version_id,
            suite_version_id=fix.source_run.suite_version_id,
        )
        paused_check = _check(fix, label="c1-held")
        AgentFixRun.no_workspace_objects.filter(id=fix.id).update(
            created_at=now - timedelta(hours=10),
            started_at=now - timedelta(hours=5),
            sandbox_attempt=2,
        )
        # Close into OUT_OF_TIME -> cancels open c1-held check run (CLEANING_UP)
        close_fix_run(fix.id, AgentFixRun.State.OUT_OF_TIME)
        paused_check.refresh_from_db()
        assert paused_check.state == HostedHarnessJob.State.CLEANING_UP
        assert paused_check.cancel_requested_at is not None

        fix.refresh_from_db()
        with (
            patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            resumed = continue_fix_run(fix, extra_minutes=30, user=user)

        # Queued deadline is uncapped by default and anchored at queued_at when capped
        assert queue_deadline(resumed) is None
        settings.AGENT_FIX_MAX_QUEUED_SECONDS = 3600
        q_deadline = queue_deadline(resumed)
        assert q_deadline is not None
        assert q_deadline > now + timedelta(minutes=25)
        assert resumed.engine_notes["sandbox_attempt_base"] == 2
        assert resumed.engine_notes["resume_segment"] == 1

        # claim() keeps original started_at (5h ago) while anchoring segment_started_at = now
        assert claim(str(resumed.id)) is None
        resumed.refresh_from_db()
        assert resumed.state == AgentFixRun.State.RUNNING
        assert resumed.started_at < now - timedelta(hours=4)
        assert "segment_started_at" in resumed.engine_notes
        assert (
            now + timedelta(minutes=28)
            <= fix_deadline(resumed)
            <= now + timedelta(minutes=32)
        )

        # Sandbox attempt budget resets relative to sandbox_attempt_base (attempt 3 OK, 4 ends)
        AgentFixRun.no_workspace_objects.filter(id=resumed.id).update(sandbox_attempt=3)
        assert claim(str(resumed.id)) is None
        AgentFixRun.no_workspace_objects.filter(id=resumed.id).update(sandbox_attempt=4)
        assert claim(str(resumed.id)) is not None
        resumed.refresh_from_db()
        assert resumed.state == AgentFixRun.State.FAILED
        assert resumed.failure["code"] == "fix_engine_died"

        # Bring back to RUNNING in segment 1 to test check_runs and stop signal
        AgentFixRun.no_workspace_objects.filter(id=resumed.id).update(
            state=AgentFixRun.State.RUNNING, sandbox_attempt=3
        )
        resumed.refresh_from_db()
        reused_base = start_check_run(
            resumed,
            CheckRunRequest(
                label="baseline-r1",
                agent_version_id=resumed.base_agent_version_id,
                scenario_keys=[KEYS[0]],
                trials=1,
                repeat=1,
            ),
        )
        assert reused_base.id == completed_base.id

        fresh_held = start_check_run(
            resumed,
            CheckRunRequest(
                label="c1-held",
                agent_version_id=resumed.base_agent_version_id,
                scenario_keys=[KEYS[0]],
                trials=1,
                repeat=1,
            ),
        )
        assert fresh_held.id != paused_check.id
        assert fresh_held.fix_label == "c1-held"
        assert fresh_held.idempotency_key == run_idempotency_key(
            resumed.environment, f"fix:{resumed.id}:c1-held:r1"
        )

        # Also prove a settled CANCELED check run is skipped (never replayed) on resume.
        HostedHarnessJob.no_workspace_objects.filter(id=fresh_held.id).update(
            state=HostedHarnessJob.State.CANCELED
        )
        third_held = start_check_run(
            resumed,
            CheckRunRequest(
                label="c1-held",
                agent_version_id=resumed.base_agent_version_id,
                scenario_keys=[KEYS[0]],
                trials=1,
                repeat=1,
            ),
        )
        assert third_held.id not in (paused_check.id, fresh_held.id)
        assert third_held.fix_label == "c1-held"
        assert third_held.idempotency_key == run_idempotency_key(
            resumed.environment, f"fix:{resumed.id}:c1-held:r2"
        )

        with TestCase.captureOnCommitCallbacks(execute=True):
            request_stop(resumed)
        temporal.cancel.assert_called_once_with(str(resumed.id), segment=1)

    @pytest.mark.parametrize(
        "ending_state",
        [
            AgentFixRun.State.STOPPED,
            AgentFixRun.State.FAILED,
            AgentFixRun.State.NO_IMPROVEMENT,
        ],
    )
    def test_already_proven_winner_remains_shippable_when_resumed_segment_ends_without_ready(
        self, environment, source_run, user, storage, ending_state
    ):
        fix = _fix_run(source_run, state=ending_state, created_by=user)
        winner = _attach_winner(fix, environment, outcome=CandidateOutcome.WINNER.value)
        require_shippable(winner, override_reason="")

        # Outside attempts still ship only when READY.
        outside_fix = _fix_run(
            source_run,
            state=ending_state,
            created_by=user,
        )
        AgentFixRun.no_workspace_objects.filter(id=outside_fix.id).update(
            request={
                **outside_fix.request,
                "outside_candidate": {"number": 1, "limit": 3, "summary": "ext-1"},
            }
        )
        outside_fix.refresh_from_db()
        outside_winner = _attach_winner(
            outside_fix, environment, outcome=CandidateOutcome.WINNER.value
        )
        with pytest.raises(HostedHarnessError) as exc_info:
            require_shippable(outside_winner, override_reason="")
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "fix_candidate_not_proven"

    def test_legacy_continuation_child_deducts_ancestor_spend_from_row_budget(
        self, environment, source_run, user, temporal
    ):
        parent = _fix_run(
            source_run,
            state=AgentFixRun.State.OUT_OF_BUDGET,
            budget_usd=10.0,
            created_by=user,
        )
        AgentFixRun.no_workspace_objects.filter(id=parent.id).update(
            spent_usd=Decimal("8.50")
        )
        child = _fix_run(
            source_run,
            state=AgentFixRun.State.OUT_OF_BUDGET,
            budget_usd=6.5,
            created_by=user,
            retried_from=parent,
        )
        AgentFixRun.no_workspace_objects.filter(id=child.id).update(
            spent_usd=Decimal("6.50"),
            request={
                **child.request,
                "budget_usd": 6.5,
                "lineage_budget_usd": 15.0,
                "continued_from_budget_usd": 10.0,
                "max_minutes": 30,
            },
        )
        child.refresh_from_db()

        with (
            patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            resumed = continue_fix_run(child, budget_credits=25, user=user)

        assert resumed.id == child.id
        # Ancestor spent $8.50 -> row budget must be $25.00 - $8.50 = $16.50,
        # leaving exact headroom $16.50 - $6.50 = $10.00 (no ancestor overspend).
        assert resumed.request["lineage_budget_usd"] == pytest.approx(25.0)
        assert resumed.request["budget_usd"] == pytest.approx(16.5)
        assert resumed.request["budget_usd"] - float(
            committed_usd(resumed)
        ) == pytest.approx(10.0)

        # Pause child out of active states before testing a second run in this environment.
        AgentFixRun.no_workspace_objects.filter(id=child.id).update(
            state=AgentFixRun.State.OUT_OF_TIME,
            spent_usd=Decimal("17.00"),
        )
        child.refresh_from_db()
        with patch("simulate.services.agent_fix_runs.require_agent_fix_usage"):
            with pytest.raises(HostedHarnessError) as exc_info:
                continue_fix_run(child, budget_credits=25, extra_minutes=30, user=user)
        assert exc_info.value.status_code == 400
        assert exc_info.value.code == "fix_budget_too_low"

        # Time-only continue on a plain retry keeps its own budget_usd untouched
        # (never shrinks it by the failed parent's spend).
        failed_parent = _fix_run(
            source_run,
            state=AgentFixRun.State.FAILED,
            budget_usd=10.0,
            created_by=user,
        )
        AgentFixRun.no_workspace_objects.filter(id=failed_parent.id).update(
            spent_usd=Decimal("6.00")
        )
        retry_run = _fix_run(
            source_run,
            state=AgentFixRun.State.OUT_OF_TIME,
            budget_usd=10.0,
            created_by=user,
            retried_from=failed_parent,
        )
        AgentFixRun.no_workspace_objects.filter(id=retry_run.id).update(
            spent_usd=Decimal("5.00")
        )
        retry_run.refresh_from_db()
        with (
            patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            resumed_retry = continue_fix_run(retry_run, extra_minutes=30, user=user)
        assert resumed_retry.request["budget_usd"] == pytest.approx(10.0)

    def test_new_winner_in_resumed_segment_demotes_prior_winner_to_finalist(
        self, environment, source_run, user, storage
    ):
        fix = _fix_run(source_run, state=AgentFixRun.State.RUNNING, created_by=user)
        first_winner = _attach_winner(
            fix, environment, outcome=CandidateOutcome.WINNER.value
        )
        second_cand = _attach_winner(
            fix, environment, outcome=CandidateOutcome.FINALIST.value, attempt=2
        )

        apply_report(
            fix,
            EngineReport(
                stage="done",
                step=FixStep.DONE,
                ending=Ending.READY,
                winner_candidate_id=second_cand.id,
                summary="Found stronger candidate on resumed segment.",
            ),
        )

        first_winner.refresh_from_db()
        second_cand.refresh_from_db()
        assert second_cand.outcome == CandidateOutcome.WINNER.value
        assert first_winner.outcome == CandidateOutcome.FINALIST.value
        assert (
            AgentFixCandidate.no_workspace_objects.filter(
                fix_run=fix, outcome=CandidateOutcome.WINNER.value
            ).count()
            == 1
        )

    def test_budget_only_continue_enforces_minimum_remaining_time_floor(
        self, source_run, user, temporal
    ):
        now = timezone.now()
        fix = _fix_run(
            source_run,
            state=AgentFixRun.State.OUT_OF_BUDGET,
            budget_usd=10.0,
            created_by=user,
        )
        # Started 29.5 minutes ago on a 30-minute limit -> only 30s remained at pause.
        AgentFixRun.no_workspace_objects.filter(id=fix.id).update(
            started_at=now - timedelta(minutes=29, seconds=30),
            finished_at=now,
        )
        fix.refresh_from_db()

        with (
            patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            resumed = continue_fix_run(fix, budget_credits=25, user=user)

        assert resumed.engine_notes["segment_max_minutes"] == 15

    def test_issue_epoch_continuable_and_state_filter_out_of_time(
        self,
        browser_client,
        entitled,
        environment,
        source_run,
        user,
        organization,
    ):
        from simulate.selectors.agent_fix_issue import _epoch_view
        from simulate.serializers.agent_fix_issue import AgentFixIssueEpochSerializer

        fix = _fix_run(source_run, state=AgentFixRun.State.OUT_OF_TIME, created_by=user)
        serialized = AgentFixIssueEpochSerializer(_epoch_view(fix)).data
        assert serialized["continuable"] is True
        assert serialized["state"] == "out_of_time"

        listed = browser_client.get(
            f"{BASE}/?environment_id={environment.id}&state=out_of_time"
        )
        assert listed.status_code == 200
        assert [row["id"] for row in listed.data["results"]] == [str(fix.id)]

        # Filter out_of_time also integrates with recheck_preview cleanly when winner exists
        _attach_winner(fix, environment)
        v2 = _add_candidate_version(environment, description="v2 moved")
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            agent_version=v2
        )
        fix.refresh_from_db()
        assert recheck_preview(fix) is not None


class TestStaleRecheckAndDisposition:
    def test_disposition_supersede_dismiss_reopen_and_refusals(
        self, browser_client, entitled, environment, source_run, user, storage
    ):
        fix = _fix_run(source_run, state=AgentFixRun.State.READY, created_by=user)
        _attach_winner(fix, environment)

        # Mark superseded keeps state=READY intact
        sup = browser_client.post(
            f"{BASE}/{fix.id}/disposition/",
            {"closed_as": "superseded"},
            format="json",
        )
        assert sup.status_code == 200, sup.data
        assert sup.data["state"] == AgentFixRun.State.READY
        assert sup.data["closed_as"] == "superseded"
        assert sup.data["closed_at"] is not None

        # Mark dismissed
        dis = browser_client.post(
            f"{BASE}/{fix.id}/disposition/",
            {"closed_as": "dismissed"},
            format="json",
        )
        assert dis.status_code == 200
        assert dis.data["closed_as"] == "dismissed"

        # Reopen restores original ending cleanly
        reopen = browser_client.post(
            f"{BASE}/{fix.id}/disposition/",
            {"closed_as": None},
            format="json",
        )
        assert reopen.status_code == 200
        assert reopen.data["state"] == AgentFixRun.State.READY
        assert reopen.data["closed_as"] is None
        assert reopen.data["closed_at"] is None
        assert reopen.data["closed_by"] is None

        # Active epoch refuses disposition with 409
        running = _fix_run(source_run, state=AgentFixRun.State.RUNNING, created_by=user)
        with pytest.raises(HostedHarnessError) as active_exc:
            set_fix_run_disposition(running, closed_as="dismissed", user=user)
        assert active_exc.value.status_code == 409
        assert active_exc.value.code == "fix_run_active"

        # Already shipped (PR opened) refuses disposition with 409
        shipped = _fix_run(source_run, state=AgentFixRun.State.READY, created_by=user)
        _attach_winner(
            shipped,
            environment,
            pull_request_url="https://github.com/acme/bot/pull/42",
        )
        with pytest.raises(HostedHarnessError) as shipped_exc:
            set_fix_run_disposition(shipped, closed_as="dismissed", user=user)
        assert shipped_exc.value.status_code == 409
        assert shipped_exc.value.code == "fix_already_shipped"

    def test_list_has_zero_n_plus_1_for_agent_moved_on_and_lineage(
        self, browser_client, entitled, environment, source_run, user, storage
    ):
        # Move environment default to a newer version so agent_moved_on=True.
        v2 = _add_candidate_version(environment, description="newer v2")
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            agent_version=v2
        )

        # Seed 1 epoch and measure query count
        first = _fix_run(source_run, state=AgentFixRun.State.READY, created_by=user)
        _attach_winner(first, environment)
        with CaptureQueriesContext(connection) as q_one:
            r1 = browser_client.get(f"{BASE}/?environment_id={environment.id}")
        assert r1.status_code == 200
        assert r1.data["results"][0]["agent_moved_on"] is True
        assert r1.data["results"][0]["current_agent_version"]["id"] == str(v2.id)

        # Seed 4 more epochs (all stale, closed_by/continuable/current_agent_version exercised)
        # -> query count stays identical (0 N+1 introduced on list reads).
        for idx in range(4):
            nxt = _fix_run(
                source_run,
                state=AgentFixRun.State.OUT_OF_BUDGET
                if idx % 2 == 0
                else AgentFixRun.State.READY,
                created_by=user,
                closed_as="dismissed" if idx == 1 else "",
                closed_by=user if idx == 1 else None,
            )
            _attach_winner(nxt, environment)
        with CaptureQueriesContext(connection) as q_five:
            r5 = browser_client.get(f"{BASE}/?environment_id={environment.id}")
        assert r5.status_code == 200
        assert len(r5.data["results"]) == 5
        assert len(q_five) <= len(q_one), (
            f"1-row={len(q_one)} 5-row={len(q_five)}\n"
            + "\n".join(
                f"[{i}] {q['sql'][:180]}" for i, q in enumerate(q_five.captured_queries)
            )
        )

        # Also verify preload_epoch_context batches lineage_spent_by_run in bounded queries
        # across a 4-deep continuation chain regardless of chain depth.
        chain: list[AgentFixRun] = []
        parent = first
        AgentFixRun.no_workspace_objects.filter(id=first.id).update(
            spent_usd=Decimal("1.00")
        )
        for _ in range(3):
            step = _fix_run(
                source_run,
                state=AgentFixRun.State.OUT_OF_BUDGET,
                retried_from=parent,
                created_by=user,
            )
            AgentFixRun.no_workspace_objects.filter(id=step.id).update(
                spent_usd=Decimal("2.00")
            )
            chain.append(step)
            parent = step
        loaded_chain = list(
            fix_runs_for_read(
                AgentFixRun.no_workspace_objects.filter(
                    id__in=[row.id for row in chain]
                )
            )
        )
        with CaptureQueriesContext(connection) as q_lineage:
            ctx = preload_epoch_context(loaded_chain)
        assert ctx["lineage_spent_by_run"][chain[-1].id] == Decimal("7.00")
        assert len(q_lineage) <= 6

    def test_recheck_never_runs_git_in_http_thread_and_handles_clean_apply_and_conflict(
        self, browser_client, entitled, environment, source_run, user, storage
    ):
        base_files = {"agent.py": b"line1\nline2\nline3\n"}
        cand_files = {"agent.py": b"line1\nline2_fixed\nline3\n"}
        orig = _fix_run(source_run, state=AgentFixRun.State.READY, created_by=user)
        _attach_winner(orig, environment, base_files=base_files, cand_files=cand_files)

        # Move environment default to v2 with a non-conflicting change on line 4
        v2 = _add_candidate_version(
            environment,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={
                "repository": "acme/bot",
                "ref": "refs/heads/main",
                "commit_sha": "b" * 40,
            },
            description="moved on v2",
        )
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            agent_version=v2
        )
        orig.refresh_from_db()
        assert agent_moved_on(orig) is True

        # Detail read includes recheck_preview (2 steps since no baseline run exists on v2 yet)
        detail = browser_client.get(f"{BASE}/{orig.id}/")
        assert detail.status_code == 200
        assert detail.data["recheck_preview"]["reuses_baseline"] is False
        assert detail.data["recheck_preview"]["steps"] == 2

        # POST /recheck/ MUST NOT call subprocess.run in HTTP thread
        with (
            patch(
                "simulate.services.agent_fix_verify.start_agent_fix_verify_workflow"
            ) as start_wf,
            patch("simulate.services.agent_fix_verify.require_harness_call_usage"),
            patch(
                "simulate.services.agent_fix_verify.subprocess.run",
                side_effect=AssertionError("git must NEVER run in HTTP request thread"),
            ),
        ):
            with TestCase.captureOnCommitCallbacks(execute=True):
                resp = browser_client.post(
                    f"{BASE}/{orig.id}/recheck/", {}, format="json"
                )

        assert resp.status_code == 201, resp.data
        start_wf.assert_called_once()
        assert start_wf.call_args.kwargs.get("needs_recheck_prepare") is True
        recheck_id = resp.data["id"]

        # Now run Temporal activity prepare_recheck_candidate on a NON-conflicting v2 tree
        v2_clean_archive = _tar_gz({"agent.py": b"line1\nline2\nline3\nline4_new\n"})
        with (
            patch(
                "simulate.services.agent_fix_verify.acquire_source_archive",
                return_value=(v2_clean_archive, "b" * 40),
            ),
            patch(
                "simulate.services.agent_fix_agents.VersionedSourceAgent.check",
                return_value="passed",
            ),
        ):
            terminal = prepare_recheck_candidate(recheck_id)
        assert terminal is False

        recheck = AgentFixRun.no_workspace_objects.prefetch_related(
            "candidates__agent_version"
        ).get(id=recheck_id)
        assert recheck.stage == "recheck_verify"
        assert recheck.request["recheck"]["rebased_base_commit"] == "b" * 40
        cand = recheck.candidates.get(attempt=1)
        assert cand.patch_object_key

        # Temporal retry safety: if an earlier attempt saved the candidate but raised
        # before stage became "recheck_verify", the retry re-runs kind.check before advancing.
        AgentFixRun.no_workspace_objects.filter(id=recheck_id).update(
            stage="recheck_prepare"
        )
        with patch(
            "simulate.services.agent_fix_agents.VersionedSourceAgent.check",
            return_value="passed",
        ) as retry_check:
            assert prepare_recheck_candidate(recheck_id) is False
        retry_check.assert_called_once()
        recheck.refresh_from_db()
        assert recheck.stage == "recheck_verify"

        # Now test CONFLICT path on a second re-check where v2 modified the exact same line
        close_fix_run(recheck.id, AgentFixRun.State.STOPPED)
        with (
            patch("simulate.services.agent_fix_verify.start_agent_fix_verify_workflow"),
            patch("simulate.services.agent_fix_verify.require_harness_call_usage"),
        ):
            recheck_conflict = start_recheck_fix_run(orig, user=user)

        v2_conflict_archive = _tar_gz(
            {"agent.py": b"completely\ndifferent_conflict\ncontent\n"}
        )
        with patch(
            "simulate.services.agent_fix_verify.acquire_source_archive",
            return_value=(v2_conflict_archive, "c" * 40),
        ):
            terminal_conflict = prepare_recheck_candidate(str(recheck_conflict.id))
        assert terminal_conflict is True
        recheck_conflict.refresh_from_db()
        assert recheck_conflict.state == AgentFixRun.State.FAILED
        assert recheck_conflict.failure["code"] == "fix_patch_conflict"
        assert "agent.py" in recheck_conflict.failure["conflicting_files"]

    def test_recheck_keeps_links_from_the_current_version(
        self, environment, source_run, user, storage
    ):
        orig = _fix_run(source_run, state=AgentFixRun.State.READY, created_by=user)
        _attach_winner(orig, environment)
        current = _add_candidate_version(
            environment,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={"repository": "acme/bot", "ref": "main", "commit_sha": "b" * 40},
        )
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            agent_version=current
        )
        orig.refresh_from_db()
        with (
            patch("simulate.services.agent_fix_verify.start_agent_fix_verify_workflow"),
            patch("simulate.services.agent_fix_verify.require_harness_call_usage"),
        ):
            recheck = start_recheck_fix_run(orig, user=user)

        tree = _tree(
            {"agent.py": b"line1\nline2\nline3\n"}, links={"alias.py": "agent.py"}
        )
        with (
            patch(
                "simulate.services.hosted_harness_gateway.stored_commit_archive",
                return_value=tree,
            ) as stored,
            patch(
                "simulate.services.agent_fix_agents.VersionedSourceAgent.check",
                return_value="passed",
            ),
        ):
            assert prepare_recheck_candidate(str(recheck.id)) is False

        stored.assert_called_once_with(
            organization_id=recheck.organization_id,
            workspace_id=recheck.workspace_id,
            repository="acme/bot",
            commit_sha="b" * 40,
        )
        runtime = _runtime(recheck.candidates.get(attempt=1).agent_version_id)
        body = load_source_archive(
            recheck.organization_id, runtime.source["archive_artifact_id"]
        )
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
            alias = archive.getmember("source/alias.py")
            assert alias.issym()
            assert alias.linkname == "agent.py"

    def test_recheck_baseline_reuse_two_step_and_github_pr(
        self, environment, source_run, user, storage
    ):
        orig = _fix_run(source_run, state=AgentFixRun.State.READY, created_by=user)
        _attach_winner(orig, environment)

        v2 = _add_candidate_version(
            environment,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={
                "repository": "acme/bot",
                "ref": "refs/heads/main",
                "commit_sha": "d" * 40,
            },
            description="v2 github",
        )
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=v2.id
        ).update(agent_payload={"source_access": {"installation_id": "123"}})
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            agent_version=v2
        )
        environment.refresh_from_db()

        # Create a matching user run on v2 with the same suite/env version and judged scenarios -> reused!
        matching_run = _run(environment, key="v2-baseline")
        HostedHarnessJob.no_workspace_objects.filter(id=matching_run.id).update(
            agent_version=v2,
            suite_version=orig.suite_version or source_run.suite_version,
            environment_version=environment.environment_version,
        )
        _receipts(
            matching_run,
            {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": True}},
        )
        orig.refresh_from_db()
        preview = recheck_preview(orig)
        assert preview is not None
        assert preview["reuses_baseline"] is True
        assert preview["steps"] == 1

        # Start re-check -> reuses matching_run
        with (
            patch("simulate.services.agent_fix_verify.start_agent_fix_verify_workflow"),
            patch("simulate.services.agent_fix_verify.require_harness_call_usage"),
        ):
            recheck = start_recheck_fix_run(orig, user=user)
        assert recheck.source_run_id == matching_run.id
        assert recheck.request["recheck"]["reused_baseline_run_id"] == str(
            matching_run.id
        )

        # Prepare candidate, advance 1 step, finish as WINNER, then open_pull_request succeeds!
        def _pass_preflight(_self, version):
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=version.id
            ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
            return "passed"

        v2_clean = _tar_gz({"agent.py": b"line1\nline2\nline3\n"})
        with (
            patch(
                "simulate.services.agent_fix_verify.acquire_source_archive",
                return_value=(v2_clean, "d" * 40),
            ),
            patch(
                "simulate.services.agent_fix_agents.VersionedSourceAgent.check",
                new=_pass_preflight,
            ),
        ):
            assert prepare_recheck_candidate(str(recheck.id)) is False

        with patch(
            "simulate.services.agent_fix_verify.start_hosted_harness_gateway_workflow"
        ):
            done = advance_verify_change(str(recheck.id))
        recheck.refresh_from_db()
        assert done is False, (
            f"unexpectedly closed: state={recheck.state} failure={recheck.failure}"
        )

        cand_run = HostedHarnessJob.no_workspace_objects.get(
            fix_run=recheck, fix_label=RECHECK_CANDIDATE_LABEL
        )
        # A re-check still runs each scenario once: verify-change's repeated trials stop there.
        # The original fix targeted one scenario, so one trial is one execution.
        assert orig.request["target_scenario_keys"] == [KEYS[0]]
        assert cand_run.scenario_executions.count() == 1
        assert recheck.plan["repeats"] == 1
        assert not HostedHarnessJob.no_workspace_objects.filter(
            fix_run=recheck, fix_label=RECHECK_BASELINE_LABEL
        ).exists()
        HostedHarnessJob.no_workspace_objects.filter(id=cand_run.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            terminal_at=timezone.now(),
        )
        _receipts(
            cand_run,
            {KEYS[0]: {"refunded": True}, KEYS[1]: {"refunded": True}},
        )

        with patch("simulate.services.agent_fix_notify.email_helper", return_value=1):
            assert advance_verify_change(str(recheck.id)) is True

        recheck.refresh_from_db()
        assert recheck.state == AgentFixRun.State.READY
        winner = recheck.candidates.get(attempt=1)
        assert winner.outcome == CandidateOutcome.WINNER.value

        # GitHub PR opening uses rebased_base_commit even when source_run carries a stale commit.
        stale_payload = dict(matching_run.payload or {})
        stale_payload["source"] = {
            **dict(stale_payload.get("source") or {}),
            "commit_sha": "a" * 40,
        }
        HostedHarnessJob.no_workspace_objects.filter(id=matching_run.id).update(
            payload=stale_payload
        )
        token_ctx = MagicMock()
        token_ctx.__enter__.return_value = "ghs_test_token"
        token_ctx.__exit__.return_value = False
        provider = MagicMock()
        provider.credential.return_value = token_ctx
        with (
            patch(
                "simulate.services.agent_fix_github.GitHubAppTokenProvider.from_settings",
                return_value=provider,
            ),
            patch(
                "simulate.services.agent_fix_github._base_branch",
                return_value="main",
            ),
            patch(
                "simulate.services.agent_fix_github._ref_head",
                return_value="d" * 40,
            ),
            patch("simulate.services.agent_fix_github._push") as push_mock,
            patch(
                "simulate.services.agent_fix_github._pull_request",
                return_value="https://github.com/acme/bot/pull/99",
            ) as open_pr,
        ):
            with pytest.raises(HostedHarnessError) as disconnected:
                open_pull_request(winner, user=user)
            assert disconnected.value.code == "github_installation_not_connected"
            assert disconnected.value.status_code == 422
            provider.credential.assert_not_called()
            push_mock.assert_not_called()
            open_pr.assert_not_called()

            _connect_github(
                environment.organization_id, environment.workspace_id, "123"
            )
            url = open_pull_request(winner, user=user)
        assert url == "https://github.com/acme/bot/pull/99"
        push_mock.assert_called_once()
        assert push_mock.call_args.args[1] == "d" * 40
        open_pr.assert_called_once()

    def test_verify_workflow_runs_prepare_activity_when_needs_recheck_prepare(self):
        calls: list[str] = []

        @activity.defn(name="prepare_agent_fix_recheck")
        async def fake_prepare(inp: AgentFixVerifyInput) -> AgentFixVerifyLook:
            calls.append(f"prepare:{inp.fix_run_id}")
            return AgentFixVerifyLook(done=False)

        @activity.defn(name="advance_agent_fix_verify")
        async def fake_advance(inp: AgentFixVerifyInput) -> AgentFixVerifyLook:
            calls.append(f"advance:{inp.fix_run_id}")
            return AgentFixVerifyLook(done=True)

        @activity.defn(name="close_agent_fix_run")
        async def fake_close(inp: AgentFixCloseInput) -> None:
            calls.append(f"close:{inp.fix_run_id}:{inp.state}")

        async def _run_wf():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                async with Worker(
                    env.client,
                    task_queue=QUEUE_RUNNER,
                    workflows=[AgentFixVerifyWorkflow],
                    activities=[fake_prepare, fake_advance, fake_close],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ):
                    await env.client.execute_workflow(
                        AgentFixVerifyWorkflow.run,
                        AgentFixVerifyInput(
                            fix_run_id="run-123",
                            needs_recheck_prepare=True,
                        ),
                        id=f"test-recheck-wf-{uuid.uuid4()}",
                        task_queue=QUEUE_RUNNER,
                    )

        asyncio.run(_run_wf())
        assert calls == ["prepare:run-123", "advance:run-123"]


def test_drop_variation_rows_locks_suite_version_and_rechecks_newer_epoch():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch
    from uuid import uuid4

    from simulate.services import agent_fix_runs

    events = []
    fix_run = SimpleNamespace(
        id=uuid4(),
        suite_version=SimpleNamespace(id=uuid4()),
        suite_version_id=uuid4(),
        environment_id=uuid4(),
        created_at="2026-12-20T00:00:00Z",
    )

    mock_sv_qs = MagicMock()
    mock_sv_qs.filter.return_value.first.side_effect = lambda: events.append("lock_sv")

    mock_run_qs = MagicMock()

    def check_newer(**kwargs):
        events.append("check_newer")
        res = MagicMock()
        res.exists.return_value = True
        return res

    mock_run_qs.filter.side_effect = check_newer

    with (
        patch.object(agent_fix_runs, "written_variations", return_value=["var-1"]),
        patch.object(
            agent_fix_runs.HarnessSuiteVersion.no_workspace_objects,
            "select_for_update",
            return_value=mock_sv_qs,
        ),
        patch.object(agent_fix_runs.AgentFixRun, "no_workspace_objects", mock_run_qs),
        patch.object(agent_fix_runs.transaction, "atomic") as mock_atomic,
    ):
        mock_atomic.return_value.__enter__.return_value = None
        mock_atomic.return_value.__exit__.return_value = False
        assert agent_fix_runs.drop_variation_rows(fix_run) is True

    assert events == ["lock_sv", "check_newer"]
