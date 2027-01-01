"""run_entry asks billing before an eval task's evaluator call is billed.

An unpaid subscription, the free tier's hard cap and a paused budget each
refuse the call: the entry is recorded skipped with the refusal as its reason,
and neither the cost log nor the engine is reached. Billing's check is
replaced here; its own rules are tested with the billing module.
"""

import uuid
from types import SimpleNamespace

import pytest
from redis.exceptions import RedisError

from model_hub.models.evals_metric import EvalTemplate
from tfc.tests import usage_refusal_fixtures
from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
)
from tracer.models.trace_session import TraceSession
from tracer.services.eval_tasks.run_entry import run_entry
from tracer.tests._ch_seed import seed_ch_span, seed_ch_trace_sessions

usage_refusals = usage_refusal_fixtures.usage_refusals

_CHECK_USAGE = "ee.usage.services.metering.check_usage"

_REFUSALS = [
    pytest.param(
        "PAYMENT_REQUIRED",
        "Your subscription has unpaid invoices.",
        id="unpaid",
    ),
    pytest.param(
        "FREE_TIER_LIMIT",
        "Free tier AI credits limit reached (100.00 / 100.00 credits)",
        id="free-tier-cap",
    ),
    pytest.param(
        "BUDGET_PAUSED",
        "Usage paused - you set a budget limit for ai_credits",
        id="paused-budget",
    ),
]


@pytest.fixture
def billing(monkeypatch):
    """Billing's check, raising ``error`` or answering with ``refusal`` when set;
    the calls it received are in ``.calls`` as ``(org_id, event_type)``."""
    state = SimpleNamespace(calls=[], refusal=None, error=None)

    def check_usage(org_id, event_type, amount=0):
        state.calls.append((org_id, event_type))
        if state.error is not None:
            raise state.error
        if state.refusal is None:
            return SimpleNamespace(allowed=True, error_code="", reason="")
        code, reason = state.refusal
        return SimpleNamespace(allowed=False, error_code=code, reason=reason)

    monkeypatch.setattr(_CHECK_USAGE, check_usage)
    return state


@pytest.fixture
def cost_log(monkeypatch, stub_cost_log):
    """The stubbed cost log, recording the event type of every billed call."""
    billed = []

    def _record(**kwargs):
        billed.append(kwargs["api_call_type"])
        return stub_cost_log(**kwargs)

    monkeypatch.setattr(
        "tracer.utils.eval.log_and_deduct_cost_for_api_request", _record
    )
    return billed


def _span_entry(task, span, config):
    return EvalLogger.objects.create(
        target_type=EvalTargetType.SPAN,
        observation_span=span,
        trace=span.trace,
        custom_eval_config=config,
        eval_task_id=str(task.id),
        status=EvalEntryStatus.RUNNING,
    )


def _trace_entry(task, project, trace, config):
    root = ObservationSpan.objects.create(
        id=f"root-{uuid.uuid4().hex[:8]}",
        project=project,
        trace=trace,
        name="root",
        observation_type="llm",
        parent_span_id="",
        input={"prompt": "hi"},
    )
    seed_ch_span(root)
    return EvalLogger.objects.create(
        target_type=EvalTargetType.TRACE,
        observation_span=root,
        trace=trace,
        custom_eval_config=config,
        eval_task_id=str(task.id),
        status=EvalEntryStatus.RUNNING,
    )


def _session_entry(task, project, config):
    session = TraceSession.objects.create(project=project, name="sess")
    seed_ch_trace_sessions([session])
    return EvalLogger.objects.create(
        target_type=EvalTargetType.SESSION,
        trace_session=session,
        custom_eval_config=config,
        eval_task_id=str(task.id),
        status=EvalEntryStatus.RUNNING,
    )


def _assert_refused(
    entry, code, reason, billing, stub_run_eval, cost_log, usage_refusals
):
    assert run_entry(entry) == EvalEntryStatus.SKIPPED
    entry.refresh_from_db()
    assert entry.status == EvalEntryStatus.SKIPPED
    assert entry.error is False
    assert entry.skipped_reason == f"usage_limit: {code}: {reason}"
    assert entry.config_hash and len(entry.config_hash) == 64
    assert len(billing.calls) == 1
    assert stub_run_eval.requests == []
    assert cost_log == []
    organization_id, _event_type = billing.calls[0]
    usage_refusals.assert_one_warning(
        organization_id, billing.refusal[0] or "unknown", "unknown"
    )


@pytest.mark.integration
@pytest.mark.django_db
class TestBillingRefusesTheEvaluatorCall:
    @pytest.mark.parametrize(("code", "reason"), _REFUSALS)
    def test_span_entry_is_skipped_without_an_evaluator_call(
        self,
        code,
        reason,
        billing,
        observation_span,
        custom_eval_config,
        eval_task,
        stub_run_eval,
        cost_log,
        usage_refusals,
    ):
        billing.refusal = (code, reason)
        entry = _span_entry(eval_task, observation_span, custom_eval_config)
        _assert_refused(
            entry, code, reason, billing, stub_run_eval, cost_log, usage_refusals
        )

    @pytest.mark.parametrize(("code", "reason"), _REFUSALS)
    def test_trace_entry_is_skipped_without_an_evaluator_call(
        self,
        code,
        reason,
        billing,
        project,
        trace,
        custom_eval_config,
        eval_task,
        stub_run_eval,
        cost_log,
        usage_refusals,
    ):
        billing.refusal = (code, reason)
        entry = _trace_entry(eval_task, project, trace, custom_eval_config)
        _assert_refused(
            entry, code, reason, billing, stub_run_eval, cost_log, usage_refusals
        )

    @pytest.mark.parametrize(("code", "reason"), _REFUSALS)
    def test_session_entry_is_skipped_without_an_evaluator_call(
        self,
        code,
        reason,
        billing,
        project,
        custom_eval_config,
        eval_task,
        stub_run_eval,
        cost_log,
        usage_refusals,
    ):
        billing.refusal = (code, reason)
        entry = _session_entry(eval_task, project, custom_eval_config)
        _assert_refused(
            entry, code, reason, billing, stub_run_eval, cost_log, usage_refusals
        )

    def test_a_refusal_without_a_code_or_message_still_records_a_reason(
        self,
        billing,
        observation_span,
        custom_eval_config,
        eval_task,
        stub_run_eval,
        cost_log,
        usage_refusals,
    ):
        billing.refusal = ("", "")
        entry = _span_entry(eval_task, observation_span, custom_eval_config)
        _assert_refused(
            entry,
            "USAGE_LIMIT",
            "Usage limit exceeded",
            billing,
            stub_run_eval,
            cost_log,
            usage_refusals,
        )


@pytest.mark.integration
@pytest.mark.django_db
class TestBillingErrorKeepsTheGateClosed:
    def test_a_failing_check_raises_and_leaves_the_entry_running(
        self,
        billing,
        observation_span,
        custom_eval_config,
        eval_task,
        stub_run_eval,
        cost_log,
    ):
        """A billing outage reaches the activity's retry: nothing is evaluated
        or billed, and the entry is not recorded as skipped."""
        billing.error = RedisError("billing store unavailable")
        entry = _span_entry(eval_task, observation_span, custom_eval_config)

        with pytest.raises(RedisError):
            run_entry(entry)

        entry.refresh_from_db()
        assert entry.status == EvalEntryStatus.RUNNING
        assert entry.skipped_reason in (None, "")
        assert len(billing.calls) == 1
        assert stub_run_eval.requests == []
        assert cost_log == []


@pytest.mark.integration
@pytest.mark.django_db
class TestBillingAllowsTheEvaluatorCall:
    def test_allowed_entry_runs_and_checks_the_billed_event_once(
        self,
        billing,
        organization,
        observation_span,
        custom_eval_config,
        eval_task,
        stub_run_eval,
        cost_log,
    ):
        entry = _span_entry(eval_task, observation_span, custom_eval_config)
        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        entry.refresh_from_db()
        assert entry.status == EvalEntryStatus.COMPLETED
        assert entry.skipped_reason in (None, "")
        assert len(stub_run_eval.requests) == 1
        # One check, for the organization that owns the task and for the event
        # the evaluator call was then billed as.
        assert len(cost_log) == 1
        assert billing.calls == [(str(organization.id), cost_log[0])]

    def test_a_composite_is_left_to_its_childrens_own_checks(
        self,
        monkeypatch,
        billing,
        eval_template,
        observation_span,
        custom_eval_config,
        eval_task,
    ):
        """Each child of a composite is checked as it runs, through the shared
        evaluator; checking the composite as well would check those calls
        twice."""
        EvalTemplate.no_workspace_objects.filter(id=eval_template.id).update(
            template_type="composite"
        )
        billing.refusal = ("BUDGET_PAUSED", "Usage paused")
        ran = []
        monkeypatch.setattr(
            "tracer.services.eval_tasks.run_entry._run_for_target",
            lambda *a, **k: ran.append(1),
        )
        entry = _span_entry(eval_task, observation_span, custom_eval_config)

        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        assert billing.calls == []
        assert ran == [1]
