"""Tests for workspace emails when continuous evals are blocked by plan limits or credits."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.usage.models.usage import (
    APICallLog,
    APICallType,
    OrganizationSubscription,
    PlanChoices,
    SubscriptionTier,
    SubscriptionTierChoices,
)
from ee.usage.services.balance_cache import ERROR_CODE as BALANCE_EXHAUSTED
from ee.usage.services.balance_cache import EXHAUSTED_REASON, FROZEN_REASONS
from model_hub.models.ai_model import AIModel
from tfc.constants.api_calls import APICallStatusChoices
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.email_unsubscribe import (
    CATEGORY_LABELS,
    EVAL_BLOCKED_BY_PLAN,
    USER_CONFIG_KEY,
)
from tracer.models.eval_block_notification import (
    EvalBlockCause,
    WorkspaceEvalBlockNotification,
)
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, EvalTargetType
from tracer.models.project import Project
from tracer.services.eval_tasks import block_notifications as bn
from tracer.services.eval_tasks.block_notifications import (
    check_and_notify_blocked_continuous_evals,
    classify_eval_logger_block,
)
from tracer.utils.eval import _run_failure_text

pytestmark = pytest.mark.django_db

RATE_LIMIT_MESSAGE = "Rate limit reached. Please try again later or upgrade your plan."
CREDITS_MESSAGE = "Insufficient credits. Please recharge your account."


def _make_user(
    email: str, *, is_active: bool = True, optouts: list[str] | None = None
) -> User:
    user = User.objects.create(
        email=email,
        name="Test User",
        is_active=is_active,
        config={USER_CONFIG_KEY: optouts} if optouts else {},
    )
    return user


def _make_org_and_workspace(
    name: str = "Acme Corp",
    ws_name: str = "Production",
    *,
    owner_email: str = "owner@acme.test",
    plan: str = PlanChoices.FREE.value,
) -> tuple[Organization, Workspace, User]:
    org = Organization.objects.create(name=name, display_name=name)
    ws = Workspace.objects.create(
        name=ws_name,
        display_name=ws_name,
        organization=org,
        is_default=True,
    )
    owner = _make_user(owner_email)
    org_mem = OrganizationMembership.objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        workspace=ws,
        user=owner,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=org_mem,
        is_active=True,
    )
    tier, _ = SubscriptionTier.objects.get_or_create(
        name=SubscriptionTierChoices.FREE.value,
        defaults={"wallet_refill_amount": 0},
    )
    OrganizationSubscription.objects.update_or_create(
        organization=org,
        defaults={"plan": plan, "subscription_tier": tier},
    )
    return org, ws, owner


def _make_project(
    org: Organization,
    ws: Workspace,
    name: str = "Support Bot",
    *,
    creator: User | None = None,
) -> Project:
    return Project.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        name=name,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        user=creator,
    )


def _make_task(
    project: Project,
    name: str = "Hallucination Guard",
    *,
    run_type: str = RunType.CONTINUOUS,
    status: str = EvalTaskStatus.RUNNING,
) -> EvalTask:
    return EvalTask.no_workspace_objects.create(
        project=project,
        name=name,
        run_type=run_type,
        status=status,
    )


def _make_eval_log(
    task: EvalTask,
    *,
    status: str = EvalEntryStatus.ERRORED,
    error: bool = True,
    error_message: str | None = RATE_LIMIT_MESSAGE,
    skipped_reason: str | None = None,
    output_metadata: dict | None = None,
    denial_code: str | None = "rate_limited",
    updated_at=None,
) -> EvalLogger:
    if error and denial_code:
        output_metadata = {**(output_metadata or {}), "denial_code": denial_code}
    entry = EvalLogger.no_workspace_objects.create(
        trace_id=uuid.uuid4(),
        observation_span_id=uuid.uuid4(),
        target_type=EvalTargetType.SPAN,
        eval_task_id=str(task.id),
        status=status,
        error=error,
        error_message=error_message,
        skipped_reason=skipped_reason,
        output_metadata=output_metadata,
    )
    if updated_at is not None:
        EvalLogger.no_workspace_objects.filter(pk=entry.pk).update(
            created_at=updated_at, updated_at=updated_at
        )
        entry.refresh_from_db()
    return entry


@pytest.fixture
def configured_email(settings):
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.APP_BASE_URL = "https://app.futureagi.com"
    settings.EVAL_BLOCK_EMAILS_ENABLED = True
    settings.EVAL_BLOCK_EMAIL_CUTOFF = None
    mail.outbox.clear()
    return mail.outbox


class TestClassification:
    def test_errored_rate_limit_and_credits(self):
        org, ws, _ = _make_org_and_workspace()
        project = _make_project(org, ws)
        task = _make_task(project)

        rl = _make_eval_log(task, error_message=RATE_LIMIT_MESSAGE)
        cr = _make_eval_log(
            task, error_message=CREDITS_MESSAGE, denial_code="insufficient_credits"
        )
        balance = _make_eval_log(
            task,
            error_message=f"Error during evaluation: {EXHAUSTED_REASON}",
            output_metadata={"error": EXHAUSTED_REASON},
            denial_code=BALANCE_EXHAUSTED,
        )
        text_only = _make_eval_log(
            task, error_message=RATE_LIMIT_MESSAGE, denial_code=None
        )
        other = _make_eval_log(
            task,
            error_message="Evaluation could not be completed. Please retry.",
            denial_code=None,
        )
        assert classify_eval_logger_block(rl) == EvalBlockCause.RATE_LIMIT
        assert classify_eval_logger_block(cr) == EvalBlockCause.INSUFFICIENT_CREDITS
        assert (
            classify_eval_logger_block(balance) == EvalBlockCause.INSUFFICIENT_CREDITS
        )
        assert classify_eval_logger_block(text_only) is None
        assert classify_eval_logger_block(other) is None

    def test_skipped_precheck_usage_limit(self):
        org, ws, _ = _make_org_and_workspace()
        project = _make_project(org, ws)
        task = _make_task(project)

        def skipped(reason: str) -> EvalLogger:
            return _make_eval_log(
                task,
                status=EvalEntryStatus.SKIPPED,
                error=False,
                error_message=None,
                skipped_reason=reason,
            )

        rl = skipped("usage_limit: RATE_LIMITED: Too many requests")
        ft = skipped("usage_limit: FREE_TIER_LIMIT: Free tier allowance exhausted")
        ic = skipped("usage_limit: INSUFFICIENT_CREDITS: Out of credits")
        balance = skipped(f"usage_limit: {BALANCE_EXHAUSTED}: {EXHAUSTED_REASON}")
        frozen = skipped(
            f"usage_limit: {BALANCE_EXHAUSTED}: {FROZEN_REASONS['receivable_open']}"
        )
        missing_attr = skipped("Missing required input(s) for eval: context")
        assert classify_eval_logger_block(rl) == EvalBlockCause.RATE_LIMIT
        assert classify_eval_logger_block(ft) == EvalBlockCause.INSUFFICIENT_CREDITS
        assert classify_eval_logger_block(ic) == EvalBlockCause.INSUFFICIENT_CREDITS
        assert (
            classify_eval_logger_block(balance) == EvalBlockCause.INSUFFICIENT_CREDITS
        )
        assert classify_eval_logger_block(frozen) == EvalBlockCause.INSUFFICIENT_CREDITS
        assert classify_eval_logger_block(missing_attr) is None

    def test_composite_all_children_refused(self):
        org, ws, _ = _make_org_and_workspace()
        project = _make_project(org, ws)
        task = _make_task(project)

        all_rate_limited = _make_eval_log(
            task,
            status=EvalEntryStatus.COMPLETED,
            error=False,
            error_message=None,
            output_metadata={
                "composite_id": str(uuid.uuid4()),
                "children": [
                    {"child_id": "1", "status": "failed", "error": "RATE_LIMITED"},
                    {"child_id": "2", "status": "failed", "error": "RATE_LIMITED"},
                ],
            },
        )
        all_credits = _make_eval_log(
            task,
            status=EvalEntryStatus.COMPLETED,
            error=False,
            error_message=None,
            output_metadata={
                "composite_id": str(uuid.uuid4()),
                "children": [
                    {"child_id": "1", "status": "failed", "error": "FREE_TIER_LIMIT"},
                    {
                        "child_id": "2",
                        "status": "failed",
                        "error": BALANCE_EXHAUSTED,
                        "reason": EXHAUSTED_REASON,
                    },
                ],
            },
        )
        partial_success = _make_eval_log(
            task,
            status=EvalEntryStatus.COMPLETED,
            error=False,
            error_message=None,
            output_metadata={
                "composite_id": str(uuid.uuid4()),
                "children": [
                    {"child_id": "1", "status": "completed", "score": 1.0},
                    {"child_id": "2", "status": "failed", "error": "RATE_LIMITED"},
                ],
            },
        )
        non_plan_child = _make_eval_log(
            task,
            status=EvalEntryStatus.COMPLETED,
            error=False,
            error_message=None,
            output_metadata={
                "composite_id": str(uuid.uuid4()),
                "children": [
                    {"child_id": "1", "status": "failed", "error": "RATE_LIMITED"},
                    {"child_id": "2", "status": "failed", "error": "Timeout"},
                ],
            },
        )
        assert classify_eval_logger_block(all_rate_limited) == EvalBlockCause.RATE_LIMIT
        assert (
            classify_eval_logger_block(all_credits)
            == EvalBlockCause.INSUFFICIENT_CREDITS
        )
        assert classify_eval_logger_block(partial_success) is None
        assert classify_eval_logger_block(non_plan_child) is None

    def test_run_failure_text_preserves_api_call_limit_status(self):
        rl_text = _run_failure_text(
            ValueError("API call not allowed : ", "rate_limited")
        )
        cr_text = _run_failure_text(
            ValueError("API call not allowed : ", "insufficient_credits")
        )
        assert "rate limit" in rl_text.lower()
        assert "insufficient credits" in cr_text.lower()


class TestDeliveryAndDigest:
    def test_multi_project_digest_limit_formatting_and_copy(self, configured_email):
        now = timezone.now()
        org, ws, _ = _make_org_and_workspace(
            name="Acme Corp", ws_name="Prod WS", plan=PlanChoices.FREE.value
        )
        p1 = _make_project(org, ws, name="Checkout Bot")
        p2 = _make_project(org, ws, name="Support Bot")
        t1 = _make_task(p1, name="Toxicity Check")
        t2 = _make_task(p2, name="Groundedness Check")
        historical = _make_task(
            p1, name="One-off Backfill", run_type=RunType.HISTORICAL
        )

        _make_eval_log(t1, updated_at=now - timedelta(minutes=10))
        _make_eval_log(t1, updated_at=now - timedelta(minutes=5))
        _make_eval_log(
            t2,
            status=EvalEntryStatus.COMPLETED,
            error=False,
            error_message=None,
            output_metadata={
                "children": [
                    {"child_id": "c1", "status": "failed", "error": "RATE_LIMITED"}
                ]
            },
            updated_at=now - timedelta(minutes=3),
        )
        _make_eval_log(historical, updated_at=now - timedelta(minutes=2))

        api_type, _ = APICallType.objects.get_or_create(name="dataset_evaluation")
        APICallLog.all_objects.create(
            organization=org,
            workspace=ws,
            api_call_type=api_type,
            cost=0,
            deducted_cost=0,
            status=APICallStatusChoices.RATE_LIMITED.value,
            config=json.dumps({"window": "minute", "limit": 50}),
        )

        result = check_and_notify_blocked_continuous_evals(now=now)
        assert result["emails_sent"] == 1
        assert len(configured_email) == 1

        msg = configured_email[0]
        assert msg.subject == "Evals in Prod WS are paused by your plan's rate limit"
        assert msg.to == ["owner@acme.test"]
        html = msg.alternatives[0][0]
        assert "50 evals per minute on the Free plan" in html
        assert "Toxicity Check" in html
        assert "Checkout Bot" in html
        assert "2 blocked" in html
        assert "Groundedness Check" in html
        assert "Support Bot" in html
        assert "1 blocked" in html
        assert "One-off Backfill" not in html
        assert "will not be retried automatically" in html
        assert "Upgrade plan" in html
        assert "https://app.futureagi.com/dashboard/settings/pricing" in html
        assert "sales@futureagi.com" in html
        assert "mailto:sales@futureagi.com" in html
        assert f"https://app.futureagi.com/dashboard/tasks/{t1.id}" in html
        assert f"https://app.futureagi.com/dashboard/tasks/{t2.id}" in html
        assert "Unsubscribe" in html
        assert "List-Unsubscribe" in msg.extra_headers

    def test_omits_limit_line_when_api_call_log_missing(self, configured_email):
        now = timezone.now()
        org, ws, _ = _make_org_and_workspace(name="Acme NoLog", ws_name="Main")
        p = _make_project(org, ws)
        t = _make_task(p)
        _make_eval_log(t, updated_at=now - timedelta(minutes=2))

        result = check_and_notify_blocked_continuous_evals(now=now)
        assert result["emails_sent"] == 1
        html = configured_email[0].alternatives[0][0]
        assert "Current limit:" not in html

    def test_credits_email_subject_and_cta(self, configured_email):
        now = timezone.now()
        org, ws, _ = _make_org_and_workspace(name="Acme Credits", ws_name="Staging")
        p = _make_project(org, ws)
        t = _make_task(p)
        _make_eval_log(
            t,
            status=EvalEntryStatus.SKIPPED,
            error=False,
            error_message=None,
            skipped_reason="usage_limit: FREE_TIER_LIMIT: Free tier exhausted",
            updated_at=now - timedelta(minutes=1),
        )

        result = check_and_notify_blocked_continuous_evals(now=now)
        assert result["emails_sent"] == 1
        msg = configured_email[0]
        assert msg.subject == "Evals in Staging stopped: out of credits"
        html = msg.alternatives[0][0]
        assert "Add credits or upgrade" in html
        assert "https://app.futureagi.com/dashboard/settings/pricing" in html
        assert "sales@futureagi.com" in html

    @pytest.mark.parametrize(
        "error_message",
        [
            "Error during evaluation: TypeSafe's rate limit was reached. "
            "Try again shortly.",
            "Error during evaluation: OpenAI's rate limit was reached. "
            "Try again shortly.",
            "Error during evaluation: Required attribute 'input' for key "
            "'question' not found on trace 4290a1b2-0000-4000-8000-000000000429",
        ],
    )
    def test_non_plan_limit_errors_send_no_email(self, configured_email, error_message):
        now = timezone.now()
        org, ws, _ = _make_org_and_workspace(name="Acme Own Key", ws_name="Prod")
        p = _make_project(org, ws)
        t = _make_task(p)
        _make_eval_log(
            t,
            error_message=error_message,
            denial_code=None,
            updated_at=now - timedelta(minutes=2),
        )

        result = check_and_notify_blocked_continuous_evals(now=now)
        assert result["emails_sent"] == 0
        assert configured_email == []

    def test_consolidated_digest_includes_total_count_and_first_latest_timestamps(
        self, configured_email
    ):
        now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
        org, ws, _ = _make_org_and_workspace(
            name="Acme Digest", ws_name="Prod WS", plan=PlanChoices.FREE.value
        )
        p1 = _make_project(org, ws, name="Checkout Bot")
        p2 = _make_project(org, ws, name="Support Bot")
        t1 = _make_task(p1, name="Toxicity Check")
        t2 = _make_task(p2, name="Groundedness Check")

        t1_first = now - timedelta(minutes=15)
        t1_latest = now - timedelta(minutes=5)
        t2_only = now - timedelta(minutes=10)
        _make_eval_log(t1, updated_at=t1_first)
        _make_eval_log(t1, updated_at=t1_latest)
        _make_eval_log(t2, updated_at=t2_only)

        result = check_and_notify_blocked_continuous_evals(now=now)
        assert result["emails_sent"] == 1
        assert len(configured_email) == 1

        html = configured_email[0].alternatives[0][0]
        assert "(3 blocked evals)" in html
        assert "Toxicity Check" in html
        assert "2 blocked" in html
        assert "Groundedness Check" in html
        assert "1 blocked" in html
        assert f"First blocked: {t1_first.strftime('%Y-%m-%d %H:%M UTC')}" in html
        assert f"Latest: {t1_latest.strftime('%Y-%m-%d %H:%M UTC')}" in html
        assert f"First blocked: {t2_only.strftime('%Y-%m-%d %H:%M UTC')}" in html
        assert f"Latest: {t2_only.strftime('%Y-%m-%d %H:%M UTC')}" in html


class TestRecipientsAndUnsubscribe:
    def test_recipient_rules_dedupe_inactive_and_unsubscribed(self, configured_email):
        assert EVAL_BLOCKED_BY_PLAN in CATEGORY_LABELS
        now = timezone.now()
        org, ws, owner = _make_org_and_workspace(
            name="Acme Team", ws_name="Core", owner_email="owner@acme.test"
        )

        ws_admin = _make_user("wsadmin@acme.test")
        ws_admin_org_mem = OrganizationMembership.objects.create(
            user=ws_admin,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.objects.create(
            workspace=ws,
            user=ws_admin,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=ws_admin_org_mem,
            is_active=True,
        )

        creator = _make_user("creator@acme.test")
        creator_org_mem = OrganizationMembership.objects.create(
            user=creator,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.objects.create(
            workspace=ws,
            user=creator,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=creator_org_mem,
            is_active=True,
        )

        former_creator = _make_user("former@acme.test")
        former_org_mem = OrganizationMembership.objects.create(
            user=former_creator,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.objects.create(
            workspace=ws,
            user=former_creator,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=former_org_mem,
            is_active=False,
        )

        inactive_owner = _make_user("inactive@acme.test", is_active=False)
        OrganizationMembership.objects.create(
            user=inactive_owner,
            organization=org,
            role=OrganizationRoles.OWNER,
            level=Level.OWNER,
            is_active=True,
        )

        unsub_admin = _make_user("unsub@acme.test", optouts=[EVAL_BLOCKED_BY_PLAN])
        unsub_org_mem = OrganizationMembership.objects.create(
            user=unsub_admin,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.objects.create(
            workspace=ws,
            user=unsub_admin,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=unsub_org_mem,
            is_active=True,
        )

        member = _make_user("member@acme.test")
        member_org_mem = OrganizationMembership.objects.create(
            user=member,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.objects.create(
            workspace=ws,
            user=member,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=member_org_mem,
            is_active=True,
        )

        p1 = _make_project(org, ws, name="P1", creator=creator)
        p2 = _make_project(org, ws, name="P2", creator=former_creator)
        t1 = _make_task(p1, name="T1")
        t2 = _make_task(p2, name="T2")
        _make_eval_log(t1, updated_at=now - timedelta(minutes=2))
        _make_eval_log(t2, updated_at=now - timedelta(minutes=1))

        result = check_and_notify_blocked_continuous_evals(now=now)
        assert result["emails_sent"] == 1
        sent_to = sorted(m.to[0] for m in configured_email)
        assert sent_to == ["creator@acme.test", "owner@acme.test", "wsadmin@acme.test"]

    def test_multiple_active_project_creators_receive_same_consolidated_notice(
        self, configured_email
    ):
        now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
        org, ws, _ = _make_org_and_workspace(
            name="Acme MultiCreator", ws_name="Shared WS", owner_email="owner@acme.test"
        )

        creators = []
        for email in ("creator_a@acme.test", "creator_b@acme.test"):
            user = _make_user(email)
            org_mem = OrganizationMembership.objects.create(
                user=user,
                organization=org,
                role=OrganizationRoles.MEMBER,
                level=Level.MEMBER,
                is_active=True,
            )
            WorkspaceMembership.objects.create(
                workspace=ws,
                user=user,
                role=OrganizationRoles.WORKSPACE_MEMBER,
                level=Level.WORKSPACE_MEMBER,
                organization_membership=org_mem,
                is_active=True,
            )
            creators.append(user)

        p1 = _make_project(org, ws, name="Project Alpha", creator=creators[0])
        p2 = _make_project(org, ws, name="Project Beta", creator=creators[1])
        t1 = _make_task(p1, name="Alpha Task")
        t2 = _make_task(p2, name="Beta Task")

        t1_first = now - timedelta(minutes=12)
        t1_latest = now - timedelta(minutes=4)
        t2_only = now - timedelta(minutes=8)
        _make_eval_log(t1, updated_at=t1_first)
        _make_eval_log(t1, updated_at=t1_latest)
        _make_eval_log(t2, updated_at=t2_only)

        result = check_and_notify_blocked_continuous_evals(now=now)
        assert result["emails_sent"] == 1
        sent_to = sorted(m.to[0] for m in configured_email)
        assert sent_to == [
            "creator_a@acme.test",
            "creator_b@acme.test",
            "owner@acme.test",
        ]
        for msg in configured_email:
            html = msg.alternatives[0][0]
            assert "(3 blocked evals)" in html
            assert "Alpha Task" in html
            assert "Project Alpha" in html
            assert "2 blocked" in html
            assert "Beta Task" in html
            assert "Project Beta" in html
            assert "1 blocked" in html
            assert f"First blocked: {t1_first.strftime('%Y-%m-%d %H:%M UTC')}" in html
            assert f"Latest: {t1_latest.strftime('%Y-%m-%d %H:%M UTC')}" in html


class TestDedupeCooldownAndCutoff:
    def test_dedupe_separate_causes_and_7_day_reminder(self, configured_email):
        t0 = timezone.now()
        org, ws, _ = _make_org_and_workspace(name="Acme Dedupe", ws_name="Main")
        p = _make_project(org, ws)
        t = _make_task(p)

        _make_eval_log(t, updated_at=t0 - timedelta(minutes=3))
        r1 = check_and_notify_blocked_continuous_evals(now=t0)
        assert r1["emails_sent"] == 1
        assert len(configured_email) == 1

        t1 = t0 + timedelta(minutes=10)
        _make_eval_log(t, updated_at=t1 - timedelta(minutes=1))
        r2 = check_and_notify_blocked_continuous_evals(now=t1)
        assert r2["emails_sent"] == 0

        _make_eval_log(
            t,
            error_message=CREDITS_MESSAGE,
            denial_code="insufficient_credits",
            updated_at=t1 - timedelta(seconds=30),
        )
        r3 = check_and_notify_blocked_continuous_evals(now=t1)
        assert r3["emails_sent"] == 1
        assert "out of credits" in configured_email[-1].subject

        t_plus_8d = t1 + timedelta(days=8)
        configured_email.clear()
        r4 = check_and_notify_blocked_continuous_evals(now=t_plus_8d)
        assert r4["emails_sent"] == 0
        assert configured_email == []

        _make_eval_log(t, updated_at=t_plus_8d - timedelta(minutes=1))
        r5 = check_and_notify_blocked_continuous_evals(now=t_plus_8d)
        assert r5["emails_sent"] == 1
        assert len(configured_email) == 1
        assert "rate limit" in configured_email[0].subject
        html = configured_email[0].alternatives[0][0]
        assert "2 blocked" in html
        assert (
            WorkspaceEvalBlockNotification.objects.get(
                workspace=ws, cause=EvalBlockCause.RATE_LIMIT
            ).last_notified_at
            == t_plus_8d
        )

    def test_scan_pages_by_updated_at_and_counts_requeued_entries(
        self, configured_email
    ):
        now = timezone.now()
        org, ws, _ = _make_org_and_workspace(name="Acme Paging", ws_name="Main")
        t = _make_task(_make_project(org, ws))
        for minutes in (4, 3, 3):
            _make_eval_log(t, updated_at=now - timedelta(minutes=minutes))
        requeued = _make_eval_log(t, updated_at=now - timedelta(minutes=1))
        EvalLogger.no_workspace_objects.filter(pk=requeued.pk).update(
            created_at=now - timedelta(days=3)
        )
        _make_eval_log(t, updated_at=now - bn.FIRST_RUN_LOOKBACK - timedelta(minutes=1))

        with patch.object(bn, "SCAN_PAGE_SIZE", 2):
            result = check_and_notify_blocked_continuous_evals(now=now)

        assert result["emails_sent"] == 1
        assert "4 blocked" in configured_email[0].alternatives[0][0]

    def test_first_run_ignores_old_backlog_and_respects_cutoff(
        self, configured_email, settings
    ):
        now = timezone.now()
        org, ws, _ = _make_org_and_workspace(name="Acme Cutoff", ws_name="Main")
        p = _make_project(org, ws)
        t = _make_task(p)

        _make_eval_log(t, updated_at=now - timedelta(minutes=30))
        r1 = check_and_notify_blocked_continuous_evals(now=now)
        assert r1["emails_sent"] == 0

        settings.EVAL_BLOCK_EMAIL_CUTOFF = (now - timedelta(minutes=2)).isoformat()
        _make_eval_log(t, updated_at=now - timedelta(minutes=5))
        r2 = check_and_notify_blocked_continuous_evals(now=now)
        assert r2["emails_sent"] == 0

        _make_eval_log(t, updated_at=now - timedelta(minutes=1))
        r3 = check_and_notify_blocked_continuous_evals(now=now)
        assert r3["emails_sent"] == 1
        assert "1 blocked" in configured_email[0].alternatives[0][0]


class TestExclusions:
    def test_off_sends_nothing_and_turning_it_on_ignores_older_blocks(
        self, configured_email, settings
    ):
        settings.EVAL_BLOCK_EMAILS_ENABLED = False
        now = timezone.now()
        org, ws, _ = _make_org_and_workspace(name="Acme Off", ws_name="Main")
        t = _make_task(_make_project(org, ws))
        _make_eval_log(t, updated_at=now - timedelta(minutes=1))

        off = check_and_notify_blocked_continuous_evals(now=now)
        assert off == {"emails_sent": 0, "workspaces_skipped": 0, "errors": 0}
        assert configured_email == []
        assert not WorkspaceEvalBlockNotification.objects.filter(workspace=ws).exists()

        settings.EVAL_BLOCK_EMAILS_ENABLED = True
        later = now + timedelta(hours=1)
        first_on = check_and_notify_blocked_continuous_evals(now=later)
        assert first_on["emails_sent"] == 0
        assert configured_email == []

        _make_eval_log(t, updated_at=later - timedelta(minutes=1))
        fresh = check_and_notify_blocked_continuous_evals(now=later)
        assert fresh["emails_sent"] == 1
        assert "1 blocked" in configured_email[0].alternatives[0][0]

    def test_skips_when_email_not_configured(self, settings):
        settings.EVAL_BLOCK_EMAILS_ENABLED = True
        settings.EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
        now = timezone.now()
        org, ws, _ = _make_org_and_workspace(name="Acme OSS", ws_name="Main")
        p = _make_project(org, ws)
        t = _make_task(p)
        _make_eval_log(t, updated_at=now - timedelta(minutes=1))

        with patch(
            "tracer.services.eval_tasks.block_notifications.email_helper"
        ) as mock_send:
            result = check_and_notify_blocked_continuous_evals(now=now)
        assert result["emails_sent"] == 0
        mock_send.assert_not_called()

    def test_skips_internal_future_agi_orgs(self, configured_email):
        now = timezone.now()
        org1, ws1, _ = _make_org_and_workspace(
            name="Future AGI", ws_name="Internal", owner_email="alice@customer.test"
        )
        org2, ws2, _ = _make_org_and_workspace(
            name="Dogfood Org", ws_name="QA", owner_email="bob@futureagi.com"
        )
        _make_eval_log(
            _make_task(_make_project(org1, ws1)), updated_at=now - timedelta(minutes=1)
        )
        _make_eval_log(
            _make_task(_make_project(org2, ws2)), updated_at=now - timedelta(minutes=1)
        )

        result = check_and_notify_blocked_continuous_evals(now=now)
        assert result["emails_sent"] == 0
        assert result["workspaces_skipped"] == 2
        assert len(configured_email) == 0

    @pytest.mark.parametrize(
        "plan", [PlanChoices.ENTERPRISE.value, PlanChoices.CUSTOM.value]
    )
    def test_skips_enterprise_and_custom_for_rate_limit_but_not_credits(
        self, configured_email, plan
    ):
        now = timezone.now()
        org, ws, _ = _make_org_and_workspace(
            name=f"Acme {plan}", ws_name="Ent WS", plan=plan
        )
        p = _make_project(org, ws)
        t = _make_task(p)
        _make_eval_log(t, updated_at=now - timedelta(minutes=2))
        _make_eval_log(
            t,
            error_message=CREDITS_MESSAGE,
            denial_code="insufficient_credits",
            updated_at=now - timedelta(minutes=1),
        )

        result = check_and_notify_blocked_continuous_evals(now=now)
        assert result["emails_sent"] == 1
        assert len(configured_email) == 1
        assert "out of credits" in configured_email[0].subject


class TestFailureHandlingAndIsolation:
    def test_recipient_lookup_failure_leaves_state_unset_and_retries(
        self, configured_email
    ):
        now = timezone.now()
        org, ws, _ = _make_org_and_workspace(name="Acme RetryLookup", ws_name="Main")
        p = _make_project(org, ws)
        t = _make_task(p)
        _make_eval_log(t, updated_at=now - timedelta(minutes=10))

        with patch(
            "tracer.services.eval_tasks.block_notifications.resolve_workspace_recipients",
            side_effect=RuntimeError("transient DB error"),
        ):
            r1 = check_and_notify_blocked_continuous_evals(now=now)

        assert r1["emails_sent"] == 0
        assert r1["errors"] == 1
        row = WorkspaceEvalBlockNotification.objects.get(
            workspace=ws, cause=EvalBlockCause.RATE_LIMIT
        )
        assert row.last_notified_at is None
        assert row.pending_since is not None

        r2 = check_and_notify_blocked_continuous_evals(now=now + timedelta(minutes=15))
        assert r2["emails_sent"] == 1
        row.refresh_from_db()
        assert row.last_notified_at is not None
        assert row.pending_since is None

    def test_send_failure_retries_and_isolates_other_workspaces(self, configured_email):
        now = timezone.now()
        org1, ws1, _ = _make_org_and_workspace(
            name="Acme Fail", ws_name="Fail WS", owner_email="fail@acme.test"
        )
        org2, ws2, _ = _make_org_and_workspace(
            name="Acme OK", ws_name="OK WS", owner_email="ok@acme.test"
        )
        _make_eval_log(
            _make_task(_make_project(org1, ws1)), updated_at=now - timedelta(minutes=2)
        )
        _make_eval_log(
            _make_task(_make_project(org2, ws2)), updated_at=now - timedelta(minutes=2)
        )

        from tfc.utils.email import email_helper as real_email_helper

        def flaky_send(subject, *args, **kwargs):
            if "Fail WS" in subject:
                raise ConnectionError("SMTP down")
            return real_email_helper(subject, *args, **kwargs)

        with patch(
            "tracer.services.eval_tasks.block_notifications.email_helper",
            side_effect=flaky_send,
        ):
            r1 = check_and_notify_blocked_continuous_evals(now=now)

        assert r1["emails_sent"] == 1
        assert r1["errors"] == 1
        assert not WorkspaceEvalBlockNotification.objects.filter(
            workspace=ws1, last_notified_at__isnull=False
        ).exists()
        assert WorkspaceEvalBlockNotification.objects.filter(
            workspace=ws2, last_notified_at__isnull=False
        ).exists()

        r2 = check_and_notify_blocked_continuous_evals(now=now + timedelta(minutes=2))
        assert r2["emails_sent"] == 1
        assert WorkspaceEvalBlockNotification.objects.filter(
            workspace=ws1, last_notified_at__isnull=False
        ).exists()
