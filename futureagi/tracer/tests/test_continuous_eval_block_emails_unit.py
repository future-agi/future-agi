"""Database-free unit tests for continuous-eval plan-block emails.

Exercises classification, composite all-children-refused handling, limit-line
formatting, exclusions, recipient rules, durable dedupe/cooldown/cutoff logic,
failure retry & workspace isolation, template rendering, and migration graph
consistency without requiring a live Postgres server.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.state import ProjectState
from django.template.loader import render_to_string

from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.email_unsubscribe import CATEGORY_LABELS, EVAL_BLOCKED_BY_PLAN
from tfc.utils.evaluation_denials import EvaluationDenied, EvaluationRateLimited
from tracer.models.eval_block_notification import EvalBlockCause
from tracer.models.observation_span import EvalEntryStatus
from tracer.services.eval_tasks import block_notifications as bn
from tracer.services.eval_tasks.block_notifications import (
    TaskBlockSummary,
    check_and_notify_blocked_continuous_evals,
    classify_eval_logger_block,
    resolve_workspace_recipients,
)
from tracer.utils.eval import _run_failure_text

RATE_LIMIT_MESSAGE = "Rate limit reached. Please try again later or upgrade your plan."
CREDITS_MESSAGE = "Insufficient credits. Please recharge your account."
EVAL_ERROR_PREFIX = "Error during evaluation: "
NON_PLAN_LIMIT_TEXTS = (
    "TypeSafe's rate limit was reached. Try again shortly.",
    "OpenAI's rate limit was reached. Try again shortly.",
    "Required attribute 'input' for key 'question' not found on trace "
    "4290a1b2-0000-4000-8000-000000000429",
    "Too many requests from the provider.",
)


def _entry(
    *,
    eval_task_id: str | None = None,
    status: str = EvalEntryStatus.ERRORED,
    error: bool = True,
    error_message: str | None = RATE_LIMIT_MESSAGE,
    skipped_reason: str | None = None,
    output_metadata: dict | None = None,
    updated_at: datetime | None = None,
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        eval_task_id=eval_task_id or str(uuid.uuid4()),
        status=status,
        error=error,
        error_message=error_message,
        skipped_reason=skipped_reason,
        output_metadata=output_metadata,
        updated_at=updated_at or datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
    )


def _qs(items):
    """Minimal queryset stub supporting chainable filter/exclude/select_related/only/order_by."""
    q = MagicMock()
    q.__iter__.side_effect = lambda: iter(items)
    q.filter.return_value = q
    q.exclude.return_value = q
    q.select_related.return_value = q
    q.only.return_value = q
    q.order_by.return_value = q
    q.first.return_value = items[0] if items else None
    return q


class TestClassificationUnit:
    def test_errored_rate_limit_credits_and_non_plan(self):
        assert (
            classify_eval_logger_block(_entry(error_message=RATE_LIMIT_MESSAGE))
            == EvalBlockCause.RATE_LIMIT
        )
        assert (
            classify_eval_logger_block(
                _entry(
                    error_message="Insufficient credits. Please recharge your account."
                )
            )
            == EvalBlockCause.INSUFFICIENT_CREDITS
        )
        assert (
            classify_eval_logger_block(
                _entry(error_message="Evaluation could not be completed. Please retry.")
            )
            is None
        )

    def test_skipped_precheck_usage_limit_and_missing_attr(self):
        assert (
            classify_eval_logger_block(
                _entry(
                    status=EvalEntryStatus.SKIPPED,
                    error=False,
                    error_message=None,
                    skipped_reason="usage_limit: RATE_LIMITED: Too many requests",
                )
            )
            == EvalBlockCause.RATE_LIMIT
        )
        assert (
            classify_eval_logger_block(
                _entry(
                    status=EvalEntryStatus.SKIPPED,
                    error=False,
                    error_message=None,
                    skipped_reason="usage_limit: FREE_TIER_LIMIT: Free tier exhausted",
                )
            )
            == EvalBlockCause.INSUFFICIENT_CREDITS
        )
        assert (
            classify_eval_logger_block(
                _entry(
                    status=EvalEntryStatus.SKIPPED,
                    error=False,
                    error_message=None,
                    skipped_reason="usage_limit: INSUFFICIENT_CREDITS: Out of credits",
                )
            )
            == EvalBlockCause.INSUFFICIENT_CREDITS
        )
        assert (
            classify_eval_logger_block(
                _entry(
                    status=EvalEntryStatus.SKIPPED,
                    error=False,
                    error_message=None,
                    skipped_reason="Missing required input(s) for eval: context",
                )
            )
            is None
        )

    def test_composite_all_children_refused(self):
        all_rl = _entry(
            status=EvalEntryStatus.COMPLETED,
            error=False,
            error_message=None,
            output_metadata={
                "children": [
                    {"child_id": "1", "status": "failed", "error": "RATE_LIMITED"},
                    {"child_id": "2", "status": "failed", "error": "RATE_LIMITED"},
                ]
            },
        )
        all_credits = _entry(
            status=EvalEntryStatus.COMPLETED,
            error=False,
            error_message=None,
            output_metadata={
                "children": [
                    {"child_id": "1", "status": "failed", "error": "FREE_TIER_LIMIT"},
                    {
                        "child_id": "2",
                        "status": "failed",
                        "reason": "Insufficient credits. Please recharge your account.",
                    },
                ]
            },
        )
        partial = _entry(
            status=EvalEntryStatus.COMPLETED,
            error=False,
            error_message=None,
            output_metadata={
                "children": [
                    {"child_id": "1", "status": "completed", "score": 1.0},
                    {"child_id": "2", "status": "failed", "error": "RATE_LIMITED"},
                ]
            },
        )
        non_plan = _entry(
            status=EvalEntryStatus.COMPLETED,
            error=False,
            error_message=None,
            output_metadata={
                "children": [
                    {"child_id": "1", "status": "failed", "error": "RATE_LIMITED"},
                    {"child_id": "2", "status": "failed", "error": "Timeout"},
                ]
            },
        )
        assert classify_eval_logger_block(all_rl) == EvalBlockCause.RATE_LIMIT
        assert (
            classify_eval_logger_block(all_credits)
            == EvalBlockCause.INSUFFICIENT_CREDITS
        )
        assert classify_eval_logger_block(partial) is None
        assert classify_eval_logger_block(non_plan) is None

    def test_plan_refusal_texts_classify_bare_and_prefixed(self):
        cases = (
            (RATE_LIMIT_MESSAGE, EvalBlockCause.RATE_LIMIT),
            (str(EvaluationRateLimited()), EvalBlockCause.RATE_LIMIT),
            (CREDITS_MESSAGE, EvalBlockCause.INSUFFICIENT_CREDITS),
            ("rate_limited: Evaluation rate limit reached.", EvalBlockCause.RATE_LIMIT),
        )
        for text, cause in cases:
            assert classify_eval_logger_block(_entry(error_message=text)) == cause
            assert (
                classify_eval_logger_block(
                    _entry(error_message=f"{EVAL_ERROR_PREFIX}{text}")
                )
                == cause
            )

    def test_non_plan_limit_errors_are_not_classified(self):
        for text in NON_PLAN_LIMIT_TEXTS:
            assert classify_eval_logger_block(_entry(error_message=text)) is None
            assert (
                classify_eval_logger_block(
                    _entry(error_message=f"{EVAL_ERROR_PREFIX}{text}")
                )
                is None
            )

    def test_composite_children_with_non_plan_limit_errors_are_not_classified(self):
        for text in NON_PLAN_LIMIT_TEXTS:
            entry = _entry(
                status=EvalEntryStatus.COMPLETED,
                error=False,
                error_message=None,
                output_metadata={
                    "children": [
                        {"child_id": "1", "status": "failed", "error": text},
                        {"child_id": "2", "status": "failed", "reason": text},
                    ]
                },
            )
            assert classify_eval_logger_block(entry) is None

    def test_usage_limit_skip_keeps_billing_reason_fallback(self):
        assert (
            classify_eval_logger_block(
                _entry(
                    status=EvalEntryStatus.SKIPPED,
                    error=False,
                    error_message=None,
                    skipped_reason="usage_limit: USAGE_LIMIT: Too many requests",
                )
            )
            == EvalBlockCause.RATE_LIMIT
        )

    def test_run_failure_text_preserves_api_call_limit_status(self):
        assert (
            "rate limit"
            in _run_failure_text(
                ValueError("API call not allowed : ", "rate_limited")
            ).lower()
        )
        assert (
            "insufficient credits"
            in _run_failure_text(
                ValueError("API call not allowed : ", "insufficient_credits")
            ).lower()
        )

        denied_text = _run_failure_text(
            EvaluationDenied("Free tier allowance exhausted.", code="FREE_TIER_LIMIT")
        )
        assert denied_text.startswith("FREE_TIER_LIMIT:")
        assert (
            classify_eval_logger_block(_entry(error_message=denied_text))
            == EvalBlockCause.INSUFFICIENT_CREDITS
        )


class TestTemplateAndUnsubscribeUnit:
    def test_unsubscribe_category_registered(self):
        assert EVAL_BLOCKED_BY_PLAN in CATEGORY_LABELS
        assert "Eval task blocked by plan" in CATEGORY_LABELS[EVAL_BLOCKED_BY_PLAN]

    def test_rate_limit_template_rendering_with_and_without_limit(self):
        t1_id = str(uuid.uuid4())
        t2_id = str(uuid.uuid4())
        now = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
        tasks = [
            TaskBlockSummary(
                task_id=t1_id,
                task_name="Toxicity Check",
                project_id=uuid.uuid4(),
                project_name="Checkout Bot",
                blocked_count=12,
                first_blocked_at=now - timedelta(minutes=10),
                latest_blocked_at=now - timedelta(minutes=1),
                task_url=f"https://app.futureagi.com/dashboard/tasks/{t1_id}",
            ),
            TaskBlockSummary(
                task_id=t2_id,
                task_name="Groundedness Check",
                project_id=uuid.uuid4(),
                project_name="Support Bot",
                blocked_count=4,
                first_blocked_at=now - timedelta(minutes=8),
                latest_blocked_at=now - timedelta(minutes=2),
                task_url=f"https://app.futureagi.com/dashboard/tasks/{t2_id}",
            ),
        ]
        html_with_limit = render_to_string(
            bn.EMAIL_TEMPLATE,
            {
                "subject": "Evals in Prod are paused by your plan's rate limit",
                "preheader": "16 continuous eval(s) in Prod were blocked.",
                "cause": EvalBlockCause.RATE_LIMIT,
                "workspace_name": "Prod",
                "total_blocked": 16,
                "limit_summary": "50 evals per minute on the Free plan",
                "tasks": tasks,
                "pricing_url": "https://app.futureagi.com/dashboard/settings/pricing",
                "unsubscribe_url": "https://api.futureagi.com/accounts/notifications/email/unsubscribe/?token=abc",
            },
        )
        assert "50 evals per minute on the Free plan" in html_with_limit
        assert "Toxicity Check" in html_with_limit
        assert "Checkout Bot" in html_with_limit
        assert "12 blocked" in html_with_limit
        assert "Groundedness Check" in html_with_limit
        assert "Support Bot" in html_with_limit
        assert "4 blocked" in html_with_limit
        assert "will not be retried automatically" in html_with_limit
        assert "Upgrade plan" in html_with_limit
        assert "https://app.futureagi.com/dashboard/settings/pricing" in html_with_limit
        assert "Need higher limits? Talk to sales at" in html_with_limit
        assert "mailto:sales@futureagi.com" in html_with_limit
        assert f"https://app.futureagi.com/dashboard/tasks/{t1_id}" in html_with_limit
        assert f"https://app.futureagi.com/dashboard/tasks/{t2_id}" in html_with_limit
        assert "Unsubscribe" in html_with_limit

        html_without_limit = render_to_string(
            bn.EMAIL_TEMPLATE,
            {
                "subject": "Evals in Prod stopped: out of credits",
                "preheader": "4 continuous eval(s) in Prod were blocked.",
                "cause": EvalBlockCause.INSUFFICIENT_CREDITS,
                "workspace_name": "Prod",
                "total_blocked": 4,
                "limit_summary": None,
                "tasks": tasks[:1],
                "pricing_url": "https://app.futureagi.com/dashboard/settings/pricing",
                "unsubscribe_url": "https://api.futureagi.com/accounts/notifications/email/unsubscribe/?token=abc",
            },
        )
        assert "Current limit:" not in html_without_limit
        assert "Add credits or upgrade" in html_without_limit


class TestRecipientsAndLimitExtractionUnit:
    def test_resolve_workspace_recipients_rules_and_dedupe(self):
        ws = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4())
        owner_id = uuid.uuid4()
        ws_admin_id = uuid.uuid4()
        creator_id = uuid.uuid4()
        former_creator_id = uuid.uuid4()
        plain_member_id = uuid.uuid4()

        org_members = [
            SimpleNamespace(
                user_id=owner_id,
                level_or_legacy=Level.OWNER,
                user=SimpleNamespace(email="Owner@Acme.test"),
            ),
            SimpleNamespace(
                user_id=uuid.uuid4(),
                level_or_legacy=Level.ADMIN,
                user=SimpleNamespace(email="orgadmin@acme.test"),
            ),
        ]
        ws_members = [
            SimpleNamespace(
                user_id=owner_id,
                role=OrganizationRoles.WORKSPACE_ADMIN.value,
                level_or_legacy=Level.WORKSPACE_ADMIN,
                user=SimpleNamespace(email="owner@acme.test"),
            ),
            SimpleNamespace(
                user_id=ws_admin_id,
                role=OrganizationRoles.WORKSPACE_ADMIN.value,
                level_or_legacy=Level.WORKSPACE_ADMIN,
                user=SimpleNamespace(email="wsadmin@acme.test"),
            ),
            SimpleNamespace(
                user_id=creator_id,
                role=OrganizationRoles.WORKSPACE_MEMBER.value,
                level_or_legacy=Level.WORKSPACE_MEMBER,
                user=SimpleNamespace(email="creator@acme.test"),
            ),
            SimpleNamespace(
                user_id=plain_member_id,
                role=OrganizationRoles.WORKSPACE_MEMBER.value,
                level_or_legacy=Level.WORKSPACE_MEMBER,
                user=SimpleNamespace(email="member@acme.test"),
            ),
        ]

        with (
            patch.object(
                bn.OrganizationMembership.no_workspace_objects,
                "select_related",
                return_value=_qs(org_members),
            ),
            patch.object(
                bn.WorkspaceMembership.no_workspace_objects,
                "select_related",
                return_value=_qs(ws_members),
            ),
        ):
            recipients = resolve_workspace_recipients(
                ws, {creator_id, former_creator_id}
            )

        assert [r.lower() for r in recipients] == [
            "creator@acme.test",
            "owner@acme.test",
            "wsadmin@acme.test",
        ]

    def test_format_rate_limit_summary_parses_json_and_omits_when_missing(self):
        now = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
        log = SimpleNamespace(config=json.dumps({"window": "minute", "limit": 50}))
        with patch("ee.usage.models.usage.APICallLog.all_objects") as mock_mgr:
            mock_mgr.filter.return_value = _qs([log])
            assert (
                bn._format_rate_limit_summary(uuid.uuid4(), uuid.uuid4(), now, "Free")
                == "50 evals per minute on the Free plan"
            )

        missing_log = SimpleNamespace(config=json.dumps({"window": "unknown"}))
        with patch("ee.usage.models.usage.APICallLog.all_objects") as mock_mgr:
            mock_mgr.filter.return_value = _qs([missing_log])
            assert (
                bn._format_rate_limit_summary(uuid.uuid4(), uuid.uuid4(), now, "Free")
                is None
            )


class TestSweepOrchestrationUnit:
    def _make_task_obj(self, org_name="Acme", ws_name="Prod", task_name="T1"):
        org = SimpleNamespace(id=uuid.uuid4(), name=org_name, display_name=org_name)
        ws = SimpleNamespace(
            id=uuid.uuid4(),
            name=ws_name,
            display_name=ws_name,
            organization=org,
            organization_id=org.id,
        )
        project = SimpleNamespace(
            id=uuid.uuid4(),
            name="Proj 1",
            workspace=ws,
            organization=org,
            user_id=uuid.uuid4(),
        )
        return (
            SimpleNamespace(id=uuid.uuid4(), name=task_name, project=project),
            ws,
            org,
        )

    def test_recipient_lookup_failure_and_send_failure_retry_after_15m_window(
        self, settings
    ):
        settings.FRONTEND_BASE_URL = "https://ui.example.test"
        settings.APP_BASE_URL = "https://fallback.example.test"
        settings.EVAL_BLOCK_EMAIL_CUTOFF = None
        t0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
        blocked_at = t0 - timedelta(minutes=10)

        t_fail_lookup, ws_fail_lookup, _ = self._make_task_obj("OrgA", "FailLookup")
        t_fail_send, ws_fail_send, _ = self._make_task_obj("OrgB", "FailSend")
        t_ok, ws_ok, _ = self._make_task_obj("OrgC", "HealthyWS")

        entries_by_ws = {
            str(t_fail_lookup.id): [
                _entry(eval_task_id=str(t_fail_lookup.id), updated_at=blocked_at)
            ],
            str(t_fail_send.id): [
                _entry(eval_task_id=str(t_fail_send.id), updated_at=blocked_at)
            ],
            str(t_ok.id): [_entry(eval_task_id=str(t_ok.id), updated_at=blocked_at)],
        }

        state_store: dict[tuple[uuid.UUID, str], SimpleNamespace] = {}

        def fake_state_filter(**_kwargs):
            return _qs(list(state_store.values()))

        def fake_update_or_create(workspace_id, cause, defaults):
            prev = state_store.get((workspace_id, cause))
            row = SimpleNamespace(
                workspace_id=workspace_id,
                cause=cause,
                last_notified_at=defaults.get(
                    "last_notified_at",
                    prev.last_notified_at if prev else None,
                ),
                pending_since=defaults.get(
                    "pending_since",
                    prev.pending_since if prev else None,
                ),
            )
            state_store[(workspace_id, cause)] = row
            return row, prev is None

        def fake_logger_filter(**kwargs):
            task_ids = kwargs.get("eval_task_id__in") or []
            rows = []
            for tid in task_ids:
                rows.extend(entries_by_ws.get(tid, []))
            return _qs(rows)

        fail_first_tick = True

        def fake_resolve(ws, _creators):
            if fail_first_tick and ws.id == ws_fail_lookup.id:
                raise RuntimeError("DB blip during recipient lookup")
            return [f"admin@{ws.name.lower()}.test"]

        delivered_contexts: list[tuple[str, dict]] = []

        def fake_send(subject, _tpl, ctx, *_args, **_kwargs):
            if fail_first_tick and "FailSend" in subject:
                raise ConnectionError("SMTP down")
            delivered_contexts.append((subject, ctx))
            return 1

        with (
            patch.object(bn, "email_delivery_configured", return_value=True),
            patch.object(bn, "_is_internal_org", return_value=False),
            patch.object(bn, "_org_plan_info", return_value=("free", "Free")),
            patch.object(bn, "_format_rate_limit_summary", return_value=None),
            patch.object(
                bn.EvalTask.no_workspace_objects,
                "select_related",
                return_value=_qs([t_fail_lookup, t_fail_send, t_ok]),
            ),
            patch.object(
                bn.WorkspaceEvalBlockNotification.objects,
                "filter",
                side_effect=fake_state_filter,
            ),
            patch.object(
                bn.WorkspaceEvalBlockNotification.objects,
                "update_or_create",
                side_effect=fake_update_or_create,
            ),
            patch.object(
                bn.EvalLogger.no_workspace_objects,
                "filter",
                side_effect=fake_logger_filter,
            ),
            patch.object(bn, "resolve_workspace_recipients", side_effect=fake_resolve),
            patch.object(bn, "email_helper", side_effect=fake_send),
        ):
            r1 = check_and_notify_blocked_continuous_evals(now=t0)
            assert r1 == {"emails_sent": 1, "workspaces_skipped": 0, "errors": 2}
            assert (
                delivered_contexts[0][1]["pricing_url"]
                == "https://ui.example.test/dashboard/settings/pricing"
            )
            assert (
                state_store[(ws_ok.id, EvalBlockCause.RATE_LIMIT)].last_notified_at
                == t0
            )
            assert (
                state_store[(ws_ok.id, EvalBlockCause.RATE_LIMIT)].pending_since is None
            )
            for failed_ws in (ws_fail_lookup, ws_fail_send):
                st = state_store[(failed_ws.id, EvalBlockCause.RATE_LIMIT)]
                assert st.last_notified_at is None
                assert st.pending_since == blocked_at

            fail_first_tick = False
            t1 = t0 + timedelta(minutes=15)
            r2 = check_and_notify_blocked_continuous_evals(now=t1)
            assert r2 == {"emails_sent": 2, "workspaces_skipped": 0, "errors": 0}
            for retried_ws in (ws_fail_lookup, ws_fail_send):
                st = state_store[(retried_ws.id, EvalBlockCause.RATE_LIMIT)]
                assert st.last_notified_at == t1
                assert st.pending_since is None

    def test_dedupe_7day_renotify_separate_causes_and_cutoff(self, settings):
        settings.APP_BASE_URL = "https://app.futureagi.com"
        t0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
        settings.EVAL_BLOCK_EMAIL_CUTOFF = (t0 - timedelta(minutes=5)).isoformat()
        task, ws, _ = self._make_task_obj("Acme", "Prod", "Guard")

        state_store: dict[tuple[uuid.UUID, str], SimpleNamespace] = {}

        def fake_state_filter(**_kwargs):
            return _qs(list(state_store.values()))

        def fake_update_or_create(workspace_id, cause, defaults):
            prev = state_store.get((workspace_id, cause))
            row = SimpleNamespace(
                workspace_id=workspace_id,
                cause=cause,
                last_notified_at=defaults.get(
                    "last_notified_at",
                    prev.last_notified_at if prev else None,
                ),
                pending_since=defaults.get(
                    "pending_since",
                    prev.pending_since if prev else None,
                ),
            )
            state_store[(workspace_id, cause)] = row
            return row, prev is None

        entries = [
            _entry(eval_task_id=str(task.id), updated_at=t0 - timedelta(minutes=10)),
            _entry(eval_task_id=str(task.id), updated_at=t0 - timedelta(minutes=2)),
        ]
        sent_calls: list[tuple[str, dict]] = []

        def fake_send(subject, _tpl, ctx, _recipients, **_kwargs):
            sent_calls.append((subject, ctx))
            return 1

        with (
            patch.object(bn, "email_delivery_configured", return_value=True),
            patch.object(bn, "_is_internal_org", return_value=False),
            patch.object(bn, "_org_plan_info", return_value=("free", "Free")),
            patch.object(bn, "_format_rate_limit_summary", return_value=None),
            patch.object(
                bn.EvalTask.no_workspace_objects,
                "select_related",
                return_value=_qs([task]),
            ),
            patch.object(
                bn.WorkspaceEvalBlockNotification.objects,
                "filter",
                side_effect=fake_state_filter,
            ),
            patch.object(
                bn.WorkspaceEvalBlockNotification.objects,
                "update_or_create",
                side_effect=fake_update_or_create,
            ),
            patch.object(
                bn.EvalLogger.no_workspace_objects,
                "filter",
                side_effect=lambda **_kw: _qs(entries),
            ),
            patch.object(
                bn, "resolve_workspace_recipients", return_value=["owner@acme.test"]
            ),
            patch.object(bn, "email_helper", side_effect=fake_send),
        ):
            r1 = check_and_notify_blocked_continuous_evals(now=t0)
            assert r1["emails_sent"] == 1
            assert sent_calls[-1][1]["total_blocked"] == 1

            t1 = t0 + timedelta(minutes=10)
            entries.append(
                _entry(eval_task_id=str(task.id), updated_at=t1 - timedelta(minutes=1))
            )
            entries.append(
                _entry(
                    eval_task_id=str(task.id),
                    error_message="Insufficient credits. Please recharge your account.",
                    updated_at=t1 - timedelta(seconds=30),
                )
            )
            r2 = check_and_notify_blocked_continuous_evals(now=t1)
            assert r2["emails_sent"] == 1
            assert "out of credits" in sent_calls[-1][0]

            t2 = t1 + timedelta(days=8)
            r3 = check_and_notify_blocked_continuous_evals(now=t2)
            assert r3["emails_sent"] == 1
            assert "rate limit" in sent_calls[-1][0]
            assert sent_calls[-1][1]["total_blocked"] == 1

    def test_internal_org_and_enterprise_custom_exclusions(self, settings):
        settings.APP_BASE_URL = "https://app.futureagi.com"
        settings.EVAL_BLOCK_EMAIL_CUTOFF = None
        now = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)

        assert bn._is_internal_org(
            SimpleNamespace(
                id=uuid.uuid4(), name="Future AGI", display_name="Future AGI"
            )
        )

        with patch.object(
            bn.OrganizationMembership.no_workspace_objects,
            "select_related",
            return_value=_qs(
                [
                    SimpleNamespace(
                        level_or_legacy=Level.OWNER,
                        user=SimpleNamespace(email="dev@futureagi.com"),
                    )
                ]
            ),
        ):
            assert bn._is_internal_org(
                SimpleNamespace(
                    id=uuid.uuid4(), name="Internal QA", display_name="Internal QA"
                )
            )

        task, _, _ = self._make_task_obj("EntOrg", "EntWS", "T1")
        entries = [
            _entry(eval_task_id=str(task.id), updated_at=now - timedelta(minutes=2)),
            _entry(
                eval_task_id=str(task.id),
                error_message="Insufficient credits. Please recharge your account.",
                updated_at=now - timedelta(minutes=1),
            ),
        ]
        sent_subjects: list[str] = []

        with (
            patch.object(bn, "email_delivery_configured", return_value=True),
            patch.object(bn, "_is_internal_org", return_value=False),
            patch.object(
                bn, "_org_plan_info", return_value=("enterprise", "Enterprise")
            ),
            patch.object(
                bn.EvalTask.no_workspace_objects,
                "select_related",
                return_value=_qs([task]),
            ),
            patch.object(
                bn.WorkspaceEvalBlockNotification.objects,
                "filter",
                return_value=_qs([]),
            ),
            patch.object(
                bn.WorkspaceEvalBlockNotification.objects,
                "update_or_create",
                return_value=(MagicMock(), True),
            ),
            patch.object(
                bn.EvalLogger.no_workspace_objects,
                "filter",
                return_value=_qs(entries),
            ),
            patch.object(
                bn, "resolve_workspace_recipients", return_value=["owner@ent.test"]
            ),
            patch.object(
                bn,
                "email_helper",
                side_effect=lambda subj, *_a, **_kw: sent_subjects.append(subj) or 1,
            ),
        ):
            res = check_and_notify_blocked_continuous_evals(now=now)
        assert res["emails_sent"] == 1
        assert sent_subjects == ["Evals in EntWS stopped: out of credits"]

    def test_skips_when_email_not_configured(self):
        with (
            patch.object(bn, "email_delivery_configured", return_value=False),
            patch.object(bn, "email_helper") as mock_send,
        ):
            result = check_and_notify_blocked_continuous_evals()
        assert result == {"emails_sent": 0, "workspaces_skipped": 0, "errors": 0}
        mock_send.assert_not_called()

    def test_migration_has_no_unmigrated_changes_for_tracer(self):
        loader = MigrationLoader(connection=None, load=True)
        autodetector = MigrationAutodetector(
            loader.project_state(),
            ProjectState.from_apps(apps),
        )
        changes = autodetector.changes(graph=loader.graph)
        assert "tracer" not in changes, (
            f"Unmigrated tracer changes: {changes.get('tracer')}"
        )
