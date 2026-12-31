"""An eval task's weekly spend limit stops its runs, and every run's cost is
recorded once.

run_entry checks the costs recorded for the task this week before anything is
billed: at or over the limit, or with an unknown cost recorded, the entry is
skipped and neither the evaluator nor the cost log is reached. Each evaluator
execution inside an entry run records one cost row for the task and entry;
recording the same execution again leaves that one row.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.utils import timezone
from structlog.testing import capture_logs

from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskCost
from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
)
from tracer.models.trace_session import TraceSession
from tracer.services.eval_tasks import gates
from tracer.services.eval_tasks.costs import (
    billable_eval_cost,
    ledger_run_id,
    record_eval_cost,
)
from tracer.services.eval_tasks.entries import (
    engine_cost_owner,
    running_entry_epoch,
    writing_onto_entry,
)
from tracer.services.eval_tasks.gates import (
    CONDITION_NOT_MET,
    SPEND_REASON,
    running_spend,
    spend_gate,
    week_start,
)
from tracer.services.eval_tasks.run_entry import run_entry
from tracer.tests._ch_seed import seed_ch_span, seed_ch_trace, seed_ch_trace_sessions
from tracer.utils.eval import _run_eval_with_task_cost

_BILLING_CONFIG = "ee.usage.services.config.BillingConfig"


def _billing_config(fee):
    class _Config:
        @classmethod
        def get(cls):
            return cls()

        def get_eval_per_run_fee(self):
            if isinstance(fee, Exception):
                raise fee
            return fee

        def calculate_ai_credits(self, cost_usd):
            return float(cost_usd or 0) * 100.0

    return _Config


@pytest.fixture
def fee(monkeypatch):
    """The per-run eval fee billing charges; 0 unless a test sets it."""

    def set_fee(value):
        monkeypatch.setattr(_BILLING_CONFIG, _billing_config(value))

    set_fee(0.0)
    return set_fee


@pytest.fixture
def allow_usage(monkeypatch):
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *a, **k: SimpleNamespace(allowed=True, error_code="", reason=""),
    )


@pytest.fixture
def cost_log(monkeypatch, stub_cost_log):
    """The stubbed cost log, recording every billed call."""
    billed = []

    def _record(**kwargs):
        billed.append(kwargs["api_call_type"])
        return stub_cost_log(**kwargs)

    monkeypatch.setattr(
        "tracer.utils.eval.log_and_deduct_cost_for_api_request", _record
    )
    return billed


@pytest.fixture
def priced_run_eval(monkeypatch):
    """``run_eval`` returning a result that cost ``state.cost``; with
    ``state.fail`` set it raises instead, after a paid model call started when
    ``state.paid`` is set. Every request is in ``state.requests``."""
    from agentic_eval.core.utils.paid_dispatch import mark_paid_dispatch
    from evaluations.engine.runner import EvalResult

    state = SimpleNamespace(
        cost={"total_cost": 0.6}, fail=False, paid=True, requests=[]
    )

    def _stub(request):
        state.requests.append(request)
        if state.fail:
            if state.paid:
                mark_paid_dispatch()
            raise RuntimeError("provider went away")
        return EvalResult(
            value=True,
            data={"stub": True},
            reason="stubbed pass",
            failure=None,
            runtime=0.001,
            model_used="stub-model",
            metrics=None,
            metadata={"stub": True},
            output_type="Pass/Fail",
            start_time=0.0,
            end_time=0.001,
            duration=0.001,
            cost=state.cost,
            token_usage={"prompt_tokens": 1, "completion_tokens": 1},
        )

    monkeypatch.setattr("evaluations.engine.run_eval", _stub, raising=False)
    monkeypatch.setattr("evaluations.engine.runner.run_eval", _stub, raising=False)
    return state


def _limit(task, amount):
    EvalTask.objects.filter(id=task.id).update(
        weekly_spend_limit_usd=None if amount is None else Decimal(amount)
    )
    task.refresh_from_db()


def _span(project, trace):
    span = ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="Spend Span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        input={"messages": [{"role": "user", "content": "Hello"}]},
        output={"choices": [{"message": {"content": "Hi there"}}]},
        model="gpt-4",
        status="OK",
    )
    seed_ch_span(span)
    return span


def _entry(task, span, config):
    return EvalLogger.objects.create(
        target_type=EvalTargetType.SPAN,
        observation_span=span,
        trace=span.trace,
        custom_eval_config=config,
        eval_task_id=str(task.id),
        status=EvalEntryStatus.RUNNING,
    )


def _seed_cost(task, amount, *, incurred_at=None):
    return EvalTaskCost.objects.create(
        task_id=task.id,
        entry_id=uuid.uuid4(),
        billable_run_id=uuid.uuid4(),
        cost=None if amount is None else Decimal(amount),
        incurred_at=incurred_at or timezone.now(),
    )


def _costs(task):
    return list(
        EvalTaskCost.objects.filter(task_id=task.id)
        .order_by("id")
        .values_list("entry_id", "cost")
    )


class TestBillableEvalCost:
    def test_reported_cost_plus_the_per_run_fee(self, fee):
        fee(0.01)
        assert billable_eval_cost({"total_cost": 0.5}) == Decimal("0.51")

    def test_an_evaluator_reporting_no_cost_costs_the_fee(self, fee):
        fee(0.01)
        assert billable_eval_cost(None) == Decimal("0.01")
        assert billable_eval_cost({}) == Decimal("0.01")

    def test_an_unpriced_model_is_unknown_not_free(self, fee):
        fee(0.01)
        unpriced = {"total_cost": None, "pricing_source": "unknown"}
        assert billable_eval_cost(unpriced) is None

    @pytest.mark.parametrize("bad", ["nan", "inf", -1, "abc", [1]])
    def test_an_invalid_amount_is_unknown(self, fee, bad):
        assert billable_eval_cost({"total_cost": bad}) is None

    def test_a_fee_that_cannot_be_read_is_unknown(self, fee):
        fee(RuntimeError("config store down"))
        with capture_logs() as logs:
            assert billable_eval_cost({"total_cost": 0.5}) is None
        assert [(log["event"], log["error_type"]) for log in logs] == [
            ("eval_task_cost_fee_unreadable", "RuntimeError")
        ]

    def test_jev_costs_the_fee_alone(self, fee, monkeypatch):
        fee(0.02)
        monkeypatch.setattr("sdk.utils.helpers._is_jev_evaluator", lambda e: True)
        assert billable_eval_cost({"total_cost": 0.5}, object()) == Decimal("0.02")


@pytest.mark.django_db
class TestRecordEvalCost:
    def test_nothing_is_recorded_outside_an_entry_run(self):
        assert engine_cost_owner() is None
        assert (
            record_eval_cost(Decimal("1"), custom_eval_config_id=uuid.uuid4()) is None
        )
        assert EvalTaskCost.objects.count() == 0

    def test_an_entry_run_records_against_its_task_and_entry(self):
        task_id, entry_id, config_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        with writing_onto_entry(str(entry_id), task_id=str(task_id)):
            assert engine_cost_owner() == (str(task_id), str(entry_id))
            row = record_eval_cost(Decimal("0.25"), custom_eval_config_id=config_id)
        assert engine_cost_owner() is None
        row.refresh_from_db()
        assert (row.task_id, row.entry_id, row.cost) == (
            task_id,
            entry_id,
            Decimal("0.25"),
        )
        assert row.billable_run_id == ledger_run_id(
            (str(task_id), str(entry_id)), config_id
        )

    def test_an_entry_run_without_a_task_records_nothing(self):
        with writing_onto_entry(str(uuid.uuid4())):
            assert engine_cost_owner() is None
            record_eval_cost(Decimal("1"), custom_eval_config_id=uuid.uuid4())
        assert EvalTaskCost.objects.count() == 0

    def test_one_execution_recorded_again_is_one_row_never_replaced(self):
        owner = (str(uuid.uuid4()), str(uuid.uuid4()))
        config_id = uuid.uuid4()
        first = record_eval_cost(
            Decimal("0.25"), custom_eval_config_id=config_id, owner=owner
        )
        again = record_eval_cost(
            Decimal("9"), custom_eval_config_id=config_id, owner=owner
        )
        assert again.id == first.id
        assert EvalTaskCost.objects.count() == 1
        assert EvalTaskCost.objects.get().cost == Decimal("0.25")

    def test_each_claim_of_an_entry_is_its_own_row(self):
        owner = (str(uuid.uuid4()), str(uuid.uuid4()))
        config_id = uuid.uuid4()
        first_claim = timezone.now()
        for run in (first_claim, first_claim + timedelta(seconds=1), first_claim):
            record_eval_cost(
                Decimal("1"), custom_eval_config_id=config_id, owner=owner, run=run
            )
        assert EvalTaskCost.objects.count() == 2

    def test_each_eval_of_an_entry_is_its_own_row(self):
        owner = (str(uuid.uuid4()), str(uuid.uuid4()))
        record_eval_cost(Decimal("1"), custom_eval_config_id=uuid.uuid4(), owner=owner)
        record_eval_cost(Decimal("1"), custom_eval_config_id=uuid.uuid4(), owner=owner)
        assert EvalTaskCost.objects.count() == 2


@pytest.mark.django_db
class TestEvaluatorBoundary:
    def test_outside_an_entry_run_the_evaluator_just_runs(self, fee, priced_run_eval):
        from evaluations.engine import run_eval

        _run_eval_with_task_cost(
            run_eval, "req", custom_eval_config=SimpleNamespace(id=uuid.uuid4())
        )
        assert priced_run_eval.requests == ["req"]
        assert EvalTaskCost.objects.count() == 0

    def test_the_same_execution_recorded_twice_is_one_row(self, fee, priced_run_eval):
        from evaluations.engine import run_eval

        config = SimpleNamespace(id=uuid.uuid4())
        task_id, entry_id = uuid.uuid4(), uuid.uuid4()
        with (
            running_entry_epoch(timezone.now()),
            writing_onto_entry(str(entry_id), task_id=str(task_id)),
        ):
            _run_eval_with_task_cost(run_eval, "req", custom_eval_config=config)
            _run_eval_with_task_cost(run_eval, "req", custom_eval_config=config)
        assert len(priced_run_eval.requests) == 2
        assert list(EvalTaskCost.objects.values_list("cost", flat=True)) == [
            Decimal("0.6")
        ]

    def test_a_failure_before_any_paid_call_records_nothing(self, fee, priced_run_eval):
        from evaluations.engine import run_eval

        priced_run_eval.fail, priced_run_eval.paid = True, False
        with writing_onto_entry(str(uuid.uuid4()), task_id=str(uuid.uuid4())):
            with pytest.raises(RuntimeError):
                _run_eval_with_task_cost(
                    run_eval, "req", custom_eval_config=SimpleNamespace(id=1)
                )
        assert EvalTaskCost.objects.count() == 0


@pytest.mark.integration
@pytest.mark.django_db
class TestRunEntrySpendLimit:
    def test_a_run_is_refused_when_the_week_is_at_the_limit(
        self,
        fee,
        allow_usage,
        observation_span,
        custom_eval_config,
        eval_task,
        priced_run_eval,
        cost_log,
    ):
        _limit(eval_task, "1.00")
        _seed_cost(eval_task, "0.40")
        _seed_cost(eval_task, "0.60")
        entry = _entry(eval_task, observation_span, custom_eval_config)

        assert run_entry(entry) == EvalEntryStatus.SKIPPED
        entry.refresh_from_db()
        assert entry.status == EvalEntryStatus.SKIPPED
        assert entry.error is False
        assert entry.skipped_reason == SPEND_REASON
        assert priced_run_eval.requests == []
        assert cost_log == []
        assert len(_costs(eval_task)) == 2

    def test_an_unknown_cost_this_week_keeps_the_gate_closed(
        self,
        fee,
        allow_usage,
        observation_span,
        custom_eval_config,
        eval_task,
        priced_run_eval,
        cost_log,
    ):
        _limit(eval_task, "100")
        _seed_cost(eval_task, None)
        entry = _entry(eval_task, observation_span, custom_eval_config)

        assert run_entry(entry) == EvalEntryStatus.SKIPPED
        entry.refresh_from_db()
        assert entry.skipped_reason == "spend unknown"
        assert priced_run_eval.requests == []
        assert cost_log == []

    def test_last_weeks_spend_does_not_count(
        self,
        fee,
        allow_usage,
        observation_span,
        custom_eval_config,
        eval_task,
        priced_run_eval,
        cost_log,
    ):
        _limit(eval_task, "1.00")
        _seed_cost(
            eval_task,
            "5",
            incurred_at=week_start(timezone.now()) - timedelta(seconds=1),
        )
        entry = _entry(eval_task, observation_span, custom_eval_config)

        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        assert len(priced_run_eval.requests) == 1

    def test_runs_record_their_cost_until_the_limit_refuses_the_next(
        self,
        fee,
        allow_usage,
        project,
        trace,
        observation_span,
        custom_eval_config,
        eval_task,
        priced_run_eval,
        cost_log,
    ):
        fee(0.05)
        _limit(eval_task, "1.00")
        first = _entry(eval_task, observation_span, custom_eval_config)
        second = _entry(eval_task, _span(project, trace), custom_eval_config)
        third = _entry(eval_task, _span(project, trace), custom_eval_config)

        assert run_entry(first) == EvalEntryStatus.COMPLETED
        assert _costs(eval_task) == [(first.id, Decimal("0.65"))]
        assert spend_gate(eval_task) is None

        assert run_entry(second) == EvalEntryStatus.COMPLETED
        assert _costs(eval_task) == [
            (first.id, Decimal("0.65")),
            (second.id, Decimal("0.65")),
        ]
        assert spend_gate(eval_task) == SPEND_REASON

        assert run_entry(third) == EvalEntryStatus.SKIPPED
        third.refresh_from_db()
        assert third.skipped_reason == SPEND_REASON
        assert len(priced_run_eval.requests) == 2
        assert len(cost_log) == 2
        assert len(_costs(eval_task)) == 2

    def test_the_gate_of_each_run_adds_up_only_the_new_charges(
        self, eval_task, monkeypatch
    ):
        start = timezone.now() - timedelta(days=3)
        earlier = _seed_cost(
            eval_task, "1.00", incurred_at=start + timedelta(minutes=1)
        )
        _seed_cost(eval_task, "9.00", incurred_at=start - timedelta(minutes=1))
        _seed_cost(eval_task, "0.25")
        assert running_spend(eval_task.id, start) == Decimal("1.25")

        # The ledger never changes, so what was added up is not read again.
        earlier.delete()
        _seed_cost(eval_task, "0.50")
        assert running_spend(eval_task.id, start) == Decimal("1.75")
        monkeypatch.setattr(gates, "SPEND_SETTLES_AFTER", timedelta(0))
        assert running_spend(eval_task.id, start) == Decimal("1.75")
        assert running_spend(eval_task.id, start) == Decimal("1.75")

        # Without the cache it reads the week, and an unknown charge still counts.
        monkeypatch.setattr(gates, "cache", None)
        assert running_spend(eval_task.id, start) == Decimal("0.75")
        _seed_cost(eval_task, None)
        assert running_spend(eval_task.id, start) is None

    def test_an_entry_claimed_again_is_a_new_execution_and_recorded_again(
        self,
        fee,
        allow_usage,
        observation_span,
        custom_eval_config,
        eval_task,
        priced_run_eval,
        cost_log,
    ):
        """A reconcile requeue (an edited eval, a changed row) or a requeue
        after a lost worker claims the same entry again, and the evaluator is
        billed again: that execution is recorded as its own row."""
        entry = _entry(eval_task, observation_span, custom_eval_config)
        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        EvalLogger.objects.filter(id=entry.id).update(status=EvalEntryStatus.RUNNING)
        entry.refresh_from_db()
        assert run_entry(entry) == EvalEntryStatus.COMPLETED

        assert len(priced_run_eval.requests) == 2
        assert len(cost_log) == 2
        assert _costs(eval_task) == [
            (entry.id, Decimal("0.6")),
            (entry.id, Decimal("0.6")),
        ]

    def test_a_trace_entry_records_its_cost_once(
        self,
        monkeypatch,
        fee,
        allow_usage,
        project,
        trace,
        custom_eval_config,
        eval_task,
        priced_run_eval,
        cost_log,
    ):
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
        seed_ch_trace(trace)
        # The mapping is not under test: only that the trace evaluator call
        # records its cost.
        monkeypatch.setattr(
            "tracer.utils.eval.resolve_trace_mapping_lean_first",
            lambda *a, **k: {"input": "hi", "output": "there"},
        )
        entry = EvalLogger.objects.create(
            target_type=EvalTargetType.TRACE,
            observation_span=root,
            trace=trace,
            custom_eval_config=custom_eval_config,
            eval_task_id=str(eval_task.id),
            status=EvalEntryStatus.RUNNING,
        )

        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        assert len(priced_run_eval.requests) == 1
        assert _costs(eval_task) == [(entry.id, Decimal("0.6"))]

    def test_a_session_entry_records_its_cost_once(
        self,
        monkeypatch,
        fee,
        allow_usage,
        project,
        custom_eval_config,
        eval_task,
        priced_run_eval,
        cost_log,
    ):
        session = TraceSession.objects.create(project=project, name="sess")
        seed_ch_trace_sessions([session])
        monkeypatch.setattr(
            "tracer.utils.eval.resolve_session_mapping_lean_first",
            lambda *a, **k: {"input": "hi", "output": "there"},
        )
        entry = EvalLogger.objects.create(
            target_type=EvalTargetType.SESSION,
            trace_session=session,
            custom_eval_config=custom_eval_config,
            eval_task_id=str(eval_task.id),
            status=EvalEntryStatus.RUNNING,
        )

        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        assert len(priced_run_eval.requests) == 1
        assert _costs(eval_task) == [(entry.id, Decimal("0.6"))]

    def test_without_a_limit_runs_proceed_and_are_still_recorded(
        self,
        fee,
        allow_usage,
        observation_span,
        custom_eval_config,
        eval_task,
        priced_run_eval,
        cost_log,
    ):
        assert eval_task.weekly_spend_limit_usd is None
        _seed_cost(eval_task, "1000")
        entry = _entry(eval_task, observation_span, custom_eval_config)

        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        assert len(priced_run_eval.requests) == 1
        assert (entry.id, Decimal("0.6")) in _costs(eval_task)

    def test_a_failed_paid_call_records_an_unknown_cost_that_closes_the_gate(
        self,
        fee,
        allow_usage,
        observation_span,
        custom_eval_config,
        eval_task,
        priced_run_eval,
        cost_log,
    ):
        _limit(eval_task, "100")
        priced_run_eval.fail = True
        entry = _entry(eval_task, observation_span, custom_eval_config)

        assert run_entry(entry) == EvalEntryStatus.ERRORED
        assert _costs(eval_task) == [(entry.id, None)]
        assert spend_gate(eval_task) == "spend unknown"

    def test_an_unpriced_model_records_an_unknown_cost(
        self,
        fee,
        allow_usage,
        observation_span,
        custom_eval_config,
        eval_task,
        priced_run_eval,
        cost_log,
    ):
        priced_run_eval.cost = {"total_cost": None, "pricing_source": "unknown"}
        entry = _entry(eval_task, observation_span, custom_eval_config)

        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        assert _costs(eval_task) == [(entry.id, None)]


@pytest.fixture
def judged(monkeypatch):
    """The judge calls of a composite's children. Each hands over its evaluator
    as ``run_eval_func`` does, reporting ``state.cost`` and ``state.tokens``; a
    child named in ``state.failing`` fails after its paid call started."""
    from agentic_eval.core.utils.paid_dispatch import mark_paid_dispatch

    state = SimpleNamespace(
        cost={"total_cost": 0.6}, tokens=None, failing=set(), calls=[]
    )

    def _run_eval_func(config, mapping, template, org, **kwargs):
        state.calls.append(template.name)
        if kwargs.get("on_evaluator"):
            kwargs["on_evaluator"](
                SimpleNamespace(cost=state.cost, token_usage=state.tokens)
            )
        if template.name in state.failing:
            mark_paid_dispatch()
            raise RuntimeError("provider went away")
        return {"output": 0.9, "reason": "fine", "output_type": "score"}

    monkeypatch.setattr("model_hub.views.utils.evals.run_eval_func", _run_eval_func)
    return state


@pytest.fixture
def composite_config(project, organization, workspace):
    """A composite of two evaluators, as a task runs it."""

    def _template(name, **fields):
        return EvalTemplate.no_workspace_objects.create(
            name=name, organization=organization, workspace=workspace, **fields
        )

    parent = _template(
        "both",
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        config={},
    )
    for order, name in enumerate(("first", "second")):
        child = _template(
            name,
            config={"output": "score"},
            output_type_normalized="percentage",
            model="gpt-4o",
        )
        CompositeEvalChild.objects.create(
            parent=parent, child=child, order=order, weight=1.0
        )
    return CustomEvalConfig.objects.create(
        name="Both",
        project=project,
        eval_template=parent,
        config={},
        mapping={"input": "input"},
        filters={},
    )


@pytest.mark.integration
@pytest.mark.django_db
class TestCompositeSpend:
    """A composite is paid by its children, and the limit counts each of them."""

    def test_its_children_count_until_the_limit_refuses_the_next_row(
        self,
        fee,
        project,
        trace,
        observation_span,
        composite_config,
        eval_task,
        judged,
    ):
        fee(0.05)
        _limit(eval_task, "1.00")
        first = _entry(eval_task, observation_span, composite_config)
        second = _entry(eval_task, _span(project, trace), composite_config)

        assert run_entry(first) == EvalEntryStatus.COMPLETED
        assert _costs(eval_task) == [(first.id, Decimal("0.65"))] * 2
        assert run_entry(second) == EvalEntryStatus.SKIPPED
        second.refresh_from_db()
        assert second.skipped_reason == SPEND_REASON
        assert judged.calls == ["first", "second"]

    def test_a_child_that_reports_only_tokens_is_recorded_as_it_is_billed(
        self, fee, observation_span, composite_config, eval_task, judged
    ):
        from agentic_eval.core_evals.fi_utils.token_count_helper import (
            calculate_total_cost,
        )

        judged.cost = {}
        judged.tokens = {
            "prompt_tokens": 1000,
            "completion_tokens": 1000,
            "total_tokens": 2000,
        }
        entry = _entry(eval_task, observation_span, composite_config)

        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        priced = calculate_total_cost("gpt-4o", judged.tokens)["total_cost"]
        assert priced > 0
        assert _costs(eval_task) == [(entry.id, Decimal(str(priced)))] * 2

    def test_a_child_of_unknown_cost_closes_the_gate(
        self, fee, observation_span, composite_config, eval_task, judged
    ):
        _limit(eval_task, "100")
        judged.failing = {"first"}
        entry = _entry(eval_task, observation_span, composite_config)

        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        assert _costs(eval_task) == [(entry.id, None), (entry.id, Decimal("0.6"))]
        assert spend_gate(eval_task) == "spend unknown"

    def test_a_child_run_again_for_the_same_row_is_paid_again(
        self, fee, organization, workspace, composite_config, judged
    ):
        """A jury asks one evaluator once for every step of a row."""
        from model_hub.utils.composite_execution import _execute_child

        link = CompositeEvalChild.objects.filter(
            parent=composite_config.eval_template
        ).first()

        def _ask():
            return _execute_child(
                child_template=link.child,
                link=link,
                weight=1.0,
                mapping={"input": "step"},
                config={},
                model=None,
                org=organization,
                workspace=workspace,
                input_data_types={},
                row_context=None,
                span_context=None,
                trace_context=None,
                session_context=None,
                call_context=None,
                error_localizer=False,
                source="tracer_composite",
            )

        with (
            running_entry_epoch(timezone.now()),
            writing_onto_entry(str(uuid.uuid4()), task_id=str(uuid.uuid4())),
        ):
            assert [_ask().status, _ask().status] == ["completed", "completed"]
        assert EvalTaskCost.objects.count() == 2
        # Outside a task (a dataset, an experiment) there is no limit to count for.
        assert _ask().status == "completed"
        assert EvalTaskCost.objects.count() == 2


_CREATE = "/tracer/eval-task/"
_UPDATE = "/tracer/eval-task/update_eval_task/"


@pytest.fixture
def no_workflow(monkeypatch):
    """Creates and edits save the task without starting its workflow."""
    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync",
        lambda task, **_kwargs: f"eval-task-{task.id}",
    )


def _stored_limit(task_id):
    return EvalTask.objects.values_list("weekly_spend_limit_usd", flat=True).get(
        id=task_id
    )


@pytest.mark.django_db
class TestLimitIsStored:
    """The limit a caller sends is the one the gate reads."""

    def _create(self, client, project, config, **extra):
        return client.post(
            _CREATE,
            {
                "project": str(project.id),
                "name": "Limited task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "evals": [str(config.id)],
                **extra,
            },
            format="json",
        )

    def _update(self, client, task, **extra):
        return client.patch(
            _UPDATE,
            {"eval_task_id": str(task.id), "edit_type": "edit_rerun", **extra},
            format="json",
        )

    def test_create_stores_the_limit(
        self, auth_client, project, custom_eval_config, no_workflow
    ):
        response = self._create(
            auth_client, project, custom_eval_config, weekly_spend_limit_usd=12.5
        )
        assert response.status_code == 200, response.content
        assert _stored_limit(response.json()["result"]["id"]) == Decimal("12.5")

    def test_create_without_a_limit_stores_none(
        self, auth_client, project, custom_eval_config, no_workflow
    ):
        response = self._create(auth_client, project, custom_eval_config)
        assert response.status_code == 200, response.content
        assert _stored_limit(response.json()["result"]["id"]) is None

    def test_a_negative_limit_is_refused(
        self, auth_client, project, custom_eval_config, eval_task, no_workflow
    ):
        response = self._create(
            auth_client, project, custom_eval_config, weekly_spend_limit_usd=-1
        )
        assert response.status_code == 400
        assert "weekly_spend_limit_usd" in response.content.decode()
        response = self._update(auth_client, eval_task, weekly_spend_limit_usd=-1)
        assert response.status_code == 400
        assert _stored_limit(eval_task.id) is None

    def test_update_stores_keeps_and_removes_the_limit(
        self, auth_client, eval_task, no_workflow
    ):
        response = self._update(auth_client, eval_task, weekly_spend_limit_usd=12.5)
        assert response.status_code == 200, response.content
        assert _stored_limit(eval_task.id) == Decimal("12.5")

        # An edit that does not name the limit leaves it alone.
        response = self._update(auth_client, eval_task, name="Renamed")
        assert response.status_code == 200, response.content
        assert _stored_limit(eval_task.id) == Decimal("12.5")

        # An explicit null removes it.
        response = self._update(auth_client, eval_task, weekly_spend_limit_usd=None)
        assert response.status_code == 200, response.content
        assert _stored_limit(eval_task.id) is None

    def test_removing_the_limit_puts_back_the_rows_it_held(
        self,
        auth_client,
        project,
        trace,
        observation_span,
        custom_eval_config,
        eval_task,
        no_workflow,
    ):
        """The passes of a continuous task without a limit do not look for them."""
        _limit(eval_task, "1.00")
        held = _entry(eval_task, observation_span, custom_eval_config)
        left_out = _entry(eval_task, _span(project, trace), custom_eval_config)
        for entry, reason in ((held, SPEND_REASON), (left_out, CONDITION_NOT_MET)):
            EvalLogger.objects.filter(id=entry.id).update(
                status=EvalEntryStatus.SKIPPED, skipped_reason=reason
            )

        response = self._update(auth_client, eval_task, name="Renamed")
        assert response.status_code == 200, response.content
        held.refresh_from_db()
        assert held.status == EvalEntryStatus.SKIPPED

        response = self._update(auth_client, eval_task, weekly_spend_limit_usd=None)
        assert response.status_code == 200, response.content
        held.refresh_from_db()
        left_out.refresh_from_db()
        assert (held.status, held.skipped_reason) == (EvalEntryStatus.PENDING, None)
        assert left_out.skipped_reason == CONDITION_NOT_MET

    def test_public_create_stores_and_shows_the_limit(
        self, auth_client, project, custom_eval_config, no_workflow
    ):
        response = auth_client.post(
            f"/tracer/public/v1/projects/{project.id}/eval-tasks/",
            {
                "name": "Limited public task",
                "eval_config_ids": [str(custom_eval_config.id)],
                "sampling_rate": 100,
                "run_type": "continuous",
                "weekly_spend_limit_usd": 12.5,
            },
            format="json",
        )
        assert response.status_code == 201, response.content
        body = response.json()
        assert body["weekly_spend_limit_usd"] == "12.5"
        assert _stored_limit(body["id"]) == Decimal("12.5")

    def test_a_limit_set_through_the_api_stops_the_next_run(
        self,
        auth_client,
        no_workflow,
        fee,
        allow_usage,
        observation_span,
        custom_eval_config,
        eval_task,
        priced_run_eval,
        cost_log,
    ):
        _seed_cost(eval_task, "12.50")
        response = self._update(auth_client, eval_task, weekly_spend_limit_usd=12.5)
        assert response.status_code == 200, response.content
        entry = _entry(eval_task, observation_span, custom_eval_config)

        assert run_entry(entry) == EvalEntryStatus.SKIPPED
        entry.refresh_from_db()
        assert entry.skipped_reason == SPEND_REASON
        assert priced_run_eval.requests == []
        assert cost_log == []
