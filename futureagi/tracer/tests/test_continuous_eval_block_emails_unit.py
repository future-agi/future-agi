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

from ee.usage.exceptions import UsageLimitExceeded
from ee.usage.schemas.events import CheckResult
from ee.usage.services.balance_cache import ERROR_CODE as BALANCE_EXHAUSTED
from ee.usage.services.balance_cache import EXHAUSTED_REASON, FROZEN_REASONS
from model_hub.utils import composite_execution
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.email_unsubscribe import CATEGORY_LABELS, EVAL_BLOCKED_BY_PLAN
from tfc.utils.evaluation_denials import EvaluationDenied, EvaluationRateLimited
from tracer.models.eval_block_notification import EvalBlockCause
from tracer.models.observation_span import EvalEntryStatus
from tracer.services.eval_tasks import block_notifications as bn
from tracer.services.eval_tasks import run_entry as run_entry_module
from tracer.services.eval_tasks.block_notifications import (
    TaskBlockSummary,
    check_and_notify_blocked_continuous_evals,
    classify_eval_logger_block,
    resolve_workspace_recipients,
)
from tracer.utils import eval as eval_module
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
    denial_code: str | None = "rate_limited",
    updated_at: datetime | None = None,
):
    if error and denial_code:
        output_metadata = {**(output_metadata or {}), "denial_code": denial_code}
    updated_at = updated_at or datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
    return SimpleNamespace(
        id=uuid.uuid4(),
        eval_task_id=eval_task_id or str(uuid.uuid4()),
        status=status,
        error=error,
        error_message=error_message,
        skipped_reason=skipped_reason,
        output_metadata=output_metadata,
        updated_at=updated_at,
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
    q.__getitem__.side_effect = lambda key: items[key]
    q.first.return_value = items[0] if items else None
    return q


class TestClassificationUnit:
    def test_errored_rows_classify_on_denial_code(self):
        cases = (
            ("rate_limited", EvalBlockCause.RATE_LIMIT),
            ("RATE_LIMITED", EvalBlockCause.RATE_LIMIT),
            ("insufficient_credits", EvalBlockCause.INSUFFICIENT_CREDITS),
            ("FREE_TIER_LIMIT", EvalBlockCause.INSUFFICIENT_CREDITS),
            ("DEVELOPER_CREDITS_EXHAUSTED", EvalBlockCause.INSUFFICIENT_CREDITS),
            (BALANCE_EXHAUSTED, EvalBlockCause.INSUFFICIENT_CREDITS),
            ("BUDGET_PAUSED", None),
        )
        for code, cause in cases:
            assert classify_eval_logger_block(_entry(denial_code=code)) == cause

    def test_errored_refusal_text_without_code_is_not_classified(self):
        for text in (
            RATE_LIMIT_MESSAGE,
            CREDITS_MESSAGE,
            EXHAUSTED_REASON,
            f"{EVAL_ERROR_PREFIX}rate_limited: {EvaluationRateLimited()}",
            "Evaluation could not be completed. Please retry.",
        ):
            assert (
                classify_eval_logger_block(_entry(error_message=text, denial_code=None))
                is None
            )

    def test_skipped_precheck_usage_limit_and_missing_attr(self):
        cases = (
            ("usage_limit: RATE_LIMITED: Too many requests", EvalBlockCause.RATE_LIMIT),
            (
                "usage_limit: FREE_TIER_LIMIT: Free tier exhausted",
                EvalBlockCause.INSUFFICIENT_CREDITS,
            ),
            (
                "usage_limit: DEVELOPER_CREDITS_EXHAUSTED: Developer plan allowance "
                "(0) and onboarding/wallet credits ($0.00 available) are exhausted "
                "for ai_credits.",
                EvalBlockCause.INSUFFICIENT_CREDITS,
            ),
            (
                "usage_limit: INSUFFICIENT_CREDITS: Out of credits",
                EvalBlockCause.INSUFFICIENT_CREDITS,
            ),
            (
                f"usage_limit: {BALANCE_EXHAUSTED}: {EXHAUSTED_REASON}",
                EvalBlockCause.INSUFFICIENT_CREDITS,
            ),
            *(
                (
                    f"usage_limit: {BALANCE_EXHAUSTED}: {reason}",
                    EvalBlockCause.INSUFFICIENT_CREDITS,
                )
                for reason in FROZEN_REASONS.values()
            ),
            ("Missing required input(s) for eval: context", None),
        )
        for skipped_reason, cause in cases:
            entry = _entry(
                status=EvalEntryStatus.SKIPPED,
                error=False,
                error_message=None,
                skipped_reason=skipped_reason,
            )
            assert classify_eval_logger_block(entry) == cause

    def test_balance_exhausted_precheck_skip_reason_classifies_as_credits(self):
        config = SimpleNamespace(
            eval_template=SimpleNamespace(template_type="llm"),
            model="",
            config={},
        )
        refused = CheckResult(
            allowed=False, error_code=BALANCE_EXHAUSTED, reason=EXHAUSTED_REASON
        )
        with (
            patch(
                "ee.usage.services.metering.check_usage", return_value=refused
            ) as check,
            patch.object(eval_module, "_get_api_call_type", return_value="eval"),
        ):
            skipped_reason = run_entry_module._usage_refusal(
                config, SimpleNamespace(organization_id=uuid.uuid4())
            )
        check.assert_called_once()
        assert skipped_reason == f"usage_limit: {BALANCE_EXHAUSTED}: {EXHAUSTED_REASON}"
        entry = _entry(
            status=EvalEntryStatus.SKIPPED,
            error=False,
            error_message=None,
            skipped_reason=skipped_reason,
        )
        assert classify_eval_logger_block(entry) == EvalBlockCause.INSUFFICIENT_CREDITS

    def test_composite_all_children_refused(self):
        def composite(children):
            return _entry(
                status=EvalEntryStatus.COMPLETED,
                error=False,
                error_message=None,
                output_metadata={"children": children},
            )

        all_rl = composite(
            [
                {"child_id": "1", "status": "failed", "error": "rate_limited"},
                {"child_id": "2", "status": "failed", "error": "RATE_LIMITED"},
            ]
        )
        all_credits = composite(
            [
                {"child_id": "1", "status": "failed", "error": "FREE_TIER_LIMIT"},
                {
                    "child_id": "2",
                    "status": "failed",
                    "error": BALANCE_EXHAUSTED,
                    "reason": EXHAUSTED_REASON,
                },
            ]
        )
        reason_only = composite(
            [{"child_id": "1", "status": "failed", "reason": CREDITS_MESSAGE}]
        )
        partial = composite(
            [
                {"child_id": "1", "status": "completed", "score": 1.0},
                {"child_id": "2", "status": "failed", "error": "RATE_LIMITED"},
            ]
        )
        non_plan = composite(
            [
                {"child_id": "1", "status": "failed", "error": "RATE_LIMITED"},
                {"child_id": "2", "status": "failed", "error": "Timeout"},
            ]
        )
        assert classify_eval_logger_block(all_rl) == EvalBlockCause.RATE_LIMIT
        assert (
            classify_eval_logger_block(all_credits)
            == EvalBlockCause.INSUFFICIENT_CREDITS
        )
        assert classify_eval_logger_block(reason_only) is None
        assert classify_eval_logger_block(partial) is None
        assert classify_eval_logger_block(non_plan) is None

    def test_composite_child_refused_by_api_call_log_records_status_code(self):
        child = SimpleNamespace(id=uuid.uuid4(), name="Toxicity")
        link = SimpleNamespace(order=0)
        children = {}
        with (
            patch.object(
                composite_execution, "resolve_child_binding", return_value=({}, None)
            ),
            patch("model_hub.views.utils.evals.run_eval_func") as run_eval,
        ):
            for status in ("rate_limited", "insufficient_credits"):
                run_eval.side_effect = ValueError("API call not allowed : ", status)
                children[status] = composite_execution._execute_child(
                    child_template=child,
                    link=link,
                    weight=1.0,
                    mapping={},
                    config={},
                    model=None,
                    org=None,
                    workspace=None,
                    input_data_types={},
                    row_context=None,
                    span_context=None,
                    trace_context=None,
                    session_context=None,
                    call_context=None,
                    error_localizer=False,
                    source="eval_task",
                    resolved_version=None,
                )

        rate_limited = children["rate_limited"]
        credits = children["insufficient_credits"]
        assert (rate_limited.status, rate_limited.error, rate_limited.reason) == (
            "failed",
            "rate_limited",
            RATE_LIMIT_MESSAGE,
        )
        assert (credits.status, credits.error, credits.reason) == (
            "failed",
            "insufficient_credits",
            CREDITS_MESSAGE,
        )

        def composite(*results):
            return _entry(
                status=EvalEntryStatus.COMPLETED,
                error=False,
                error_message=None,
                output_metadata={"children": [r.model_dump() for r in results]},
            )

        assert (
            classify_eval_logger_block(composite(rate_limited, rate_limited))
            == EvalBlockCause.RATE_LIMIT
        )
        assert (
            classify_eval_logger_block(composite(credits))
            == EvalBlockCause.INSUFFICIENT_CREDITS
        )

    def test_non_plan_limit_errors_are_not_classified(self):
        for text in NON_PLAN_LIMIT_TEXTS:
            for message in (text, f"{EVAL_ERROR_PREFIX}{text}"):
                entry = _entry(error_message=message, denial_code=None)
                assert classify_eval_logger_block(entry) is None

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

    def test_run_failure_text_keeps_refusal_message_and_code_goes_to_metadata(self):
        balance = UsageLimitExceeded(
            CheckResult(
                allowed=False, error_code=BALANCE_EXHAUSTED, reason=EXHAUSTED_REASON
            )
        )
        cases = (
            (balance, EXHAUSTED_REASON, BALANCE_EXHAUSTED),
            (
                EvaluationDenied(
                    "Free tier allowance exhausted.", code="FREE_TIER_LIMIT"
                ),
                "Free tier allowance exhausted.",
                "FREE_TIER_LIMIT",
            ),
            (EvaluationRateLimited(), str(EvaluationRateLimited()), "rate_limited"),
            (
                ValueError("API call not allowed : ", "rate_limited"),
                RATE_LIMIT_MESSAGE,
                "rate_limited",
            ),
            (
                ValueError("API call not allowed : ", "insufficient_credits"),
                CREDITS_MESSAGE,
                "insufficient_credits",
            ),
        )
        for error, text, code in cases:
            assert _run_failure_text(error) == text
            assert eval_module._denial_metadata(error) == {"denial_code": code}
        assert eval_module._denial_metadata(ValueError("boom")) == {}
        assert eval_module._denial_metadata("Mapping is missing 'input'") == {}

    def test_observe_error_rows_store_plain_message_and_denial_code(self):
        balance = UsageLimitExceeded(
            CheckResult(
                allowed=False, error_code=BALANCE_EXHAUSTED, reason=EXHAUSTED_REASON
            )
        )
        persisted: list[dict] = []
        span = SimpleNamespace(trace=SimpleNamespace(id=uuid.uuid4()))
        config = SimpleNamespace(id=uuid.uuid4())
        with (
            patch.object(
                eval_module, "_span_trace_belongs_to_span_org", return_value=True
            ),
            patch.object(
                eval_module, "_persist_eval_logger", side_effect=persisted.append
            ),
        ):
            eval_module._create_error_eval_logger(span, config, "task-1", balance)
            eval_module._create_error_eval_logger_for_trace(
                span.trace,
                span,
                config,
                "task-1",
                RATE_LIMIT_MESSAGE,
                error=ValueError("API call not allowed : ", "rate_limited"),
            )

        span_row, trace_row = persisted
        assert span_row["error_message"] == f"{EVAL_ERROR_PREFIX}{EXHAUSTED_REASON}"
        assert span_row["output_metadata"] == {
            "error": EXHAUSTED_REASON,
            "denial_code": BALANCE_EXHAUSTED,
        }
        assert trace_row["error_message"] == f"{EVAL_ERROR_PREFIX}{RATE_LIMIT_MESSAGE}"
        assert trace_row["output_metadata"] == {
            "error": RATE_LIMIT_MESSAGE,
            "denial_code": "rate_limited",
        }
        for row, cause in (
            (span_row, EvalBlockCause.INSUFFICIENT_CREDITS),
            (trace_row, EvalBlockCause.RATE_LIMIT),
        ):
            entry = _entry(
                error_message=row["error_message"],
                output_metadata=row["output_metadata"],
                denial_code=None,
            )
            assert classify_eval_logger_block(entry) == cause

    def test_run_entry_errored_refusal_records_denial_code(self, monkeypatch):
        fresh = SimpleNamespace(
            id="entry-1",
            custom_eval_config_id="config-1",
            eval_task_id="task-1",
            status=EvalEntryStatus.RUNNING,
            updated_at=datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
            output_metadata={"_task_selection": {"sampled": True}},
        )
        claimed = SimpleNamespace(first=lambda: fresh, update=lambda **_kwargs: 1)
        entries = SimpleNamespace(filter=lambda **_kwargs: claimed)
        entries.using = lambda _alias: entries
        config = SimpleNamespace(
            id="config-1", eval_template=SimpleNamespace(template_type="composite")
        )
        configs = SimpleNamespace(
            select_related=lambda *_args: SimpleNamespace(get=lambda **_kw: config)
        )
        configs.using = lambda _alias: configs
        tasks = SimpleNamespace(
            select_related=lambda *_args: SimpleNamespace(
                get=lambda **_kw: SimpleNamespace(project=SimpleNamespace(id="p-1"))
            )
        )
        terminal_writes: list[dict] = []

        def fake_mark_terminal(_entry, status, **kwargs):
            terminal_writes.append({"status": status, **kwargs})
            return True

        def refused(*_args, **_kwargs):
            raise ValueError("API call not allowed : ", "insufficient_credits")

        monkeypatch.setattr(
            run_entry_module, "EvalLogger", SimpleNamespace(objects=entries)
        )
        monkeypatch.setattr(
            run_entry_module, "CustomEvalConfig", SimpleNamespace(objects=configs)
        )
        monkeypatch.setattr(
            run_entry_module, "EvalTask", SimpleNamespace(objects=tasks)
        )
        monkeypatch.setattr(run_entry_module, "resolved_config_hash", lambda _c: "hash")
        monkeypatch.setattr(run_entry_module, "_run_for_target", refused)
        monkeypatch.setattr(run_entry_module, "mark_terminal", fake_mark_terminal)

        status = run_entry_module.run_entry(SimpleNamespace(id="entry-1"))

        assert status == EvalEntryStatus.ERRORED
        (write,) = terminal_writes
        assert write["error_message"] == CREDITS_MESSAGE
        assert write["output_metadata"] == {
            "_task_selection": {"sampled": True},
            "denial_code": "insufficient_credits",
        }
        entry = _entry(
            error_message=write["error_message"],
            output_metadata=write["output_metadata"],
            denial_code=None,
        )
        assert classify_eval_logger_block(entry) == EvalBlockCause.INSUFFICIENT_CREDITS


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
        settings.EVAL_BLOCK_EMAILS_ENABLED = True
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
            return _qs(entries_by_ws.get(kwargs["eval_task_id"], []))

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
        settings.EVAL_BLOCK_EMAILS_ENABLED = True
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
                    error_message=CREDITS_MESSAGE,
                    denial_code="insufficient_credits",
                    updated_at=t1 - timedelta(seconds=30),
                )
            )
            r2 = check_and_notify_blocked_continuous_evals(now=t1)
            assert r2["emails_sent"] == 1
            assert "out of credits" in sent_calls[-1][0]

            t2 = t1 + timedelta(days=8)
            r3 = check_and_notify_blocked_continuous_evals(now=t2)
            assert r3["emails_sent"] == 0

            entries.append(
                _entry(eval_task_id=str(task.id), updated_at=t2 - timedelta(minutes=1))
            )
            r4 = check_and_notify_blocked_continuous_evals(now=t2)
            assert r4["emails_sent"] == 1
            assert "rate limit" in sent_calls[-1][0]
            assert sent_calls[-1][1]["total_blocked"] == 2
            (reminded,) = sent_calls[-1][1]["tasks"]
            assert reminded.first_blocked_at == t1 - timedelta(minutes=1)
            assert reminded.latest_blocked_at == t2 - timedelta(minutes=1)

    def test_internal_org_and_enterprise_custom_exclusions(self, settings):
        settings.APP_BASE_URL = "https://app.futureagi.com"
        settings.EVAL_BLOCK_EMAILS_ENABLED = True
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
                error_message=CREDITS_MESSAGE,
                denial_code="insufficient_credits",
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

    def test_skips_when_email_not_configured(self, settings):
        settings.EVAL_BLOCK_EMAILS_ENABLED = True
        with (
            patch.object(bn, "email_delivery_configured", return_value=False),
            patch.object(bn, "email_helper") as mock_send,
        ):
            result = check_and_notify_blocked_continuous_evals()
        assert result == {"emails_sent": 0, "workspaces_skipped": 0, "errors": 0}
        mock_send.assert_not_called()

    def test_reads_nothing_when_turned_off(self, settings):
        settings.EVAL_BLOCK_EMAILS_ENABLED = False
        with (
            patch.object(bn, "email_delivery_configured", return_value=True),
            patch.object(
                bn.EvalTask.no_workspace_objects,
                "select_related",
                return_value=_qs([]),
            ) as read_tasks,
        ):
            result = check_and_notify_blocked_continuous_evals()
        assert result == {"emails_sent": 0, "workspaces_skipped": 0, "errors": 0}
        read_tasks.assert_not_called()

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
