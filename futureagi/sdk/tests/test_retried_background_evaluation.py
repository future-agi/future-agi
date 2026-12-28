"""A background evaluation is counted once, also when its worker ends.

Temporal runs the evaluation again when the worker process of the first try is
gone. The first try had claimed the charge by then, so the retry must send what
that one could not, and never a second charge.
"""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from model_hub.models.evaluation import Evaluation, StatusChoices
from sdk.tests import test_evaluations as evaluation_fixtures
from sdk.utils import evaluations
from tfc.temporal.evaluations.activities import _run_single_evaluation_sync

pytest.importorskip("ee.usage.models.usage")
pytest.importorskip("ee.usage.services.emitter")

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

eval_template = evaluation_fixtures.eval_template
standalone_eval_result = evaluation_fixtures.standalone_eval_result

INPUTS = {"input": "hello", "output": "world"}


class _WorkerGone(BaseException):
    """The process ends: no handler of the evaluation runs any more."""


@pytest.fixture
def evaluation(user, organization, workspace, eval_template):
    return Evaluation.no_workspace_objects.create(
        user=user,
        organization=organization,
        workspace=workspace,
        eval_template=eval_template,
        input_data=INPUTS,
        status=StatusChoices.PENDING,
    )


@pytest.fixture
def cost_rows(organization, monkeypatch):
    """The cost row is written for real; what may be charged for it is not asked."""
    from ee.usage.models.usage import APICallLog

    def log(**kwargs):
        return APICallLog.no_workspace_objects.create(
            organization=kwargs["organization"],
            cost=0,
            status="processing",
            config=json.dumps(kwargs["config"], default=str),
            source=kwargs["source"],
            source_id=str(kwargs["source_id"]),
        )

    monkeypatch.setattr(evaluations, "log_and_deduct_cost_for_api_request", log)
    monkeypatch.setattr(evaluations, "raise_if_rate_limited", lambda _row: None)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_a, **_kw: SimpleNamespace(allowed=True, reason=""),
    )
    return lambda: list(
        APICallLog.no_workspace_objects.filter(organization=organization)
    )


@pytest.fixture
def emitted(monkeypatch):
    events = []
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get",
        Mock(
            return_value=SimpleNamespace(
                get_eval_per_run_fee=lambda: 0, calculate_ai_credits=lambda _cost: 1
            )
        ),
    )
    monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)
    return events


def _first_try(evaluation, engine):
    """The first try up to the end of its worker. Only what it had stored by then
    is left."""
    Evaluation.no_workspace_objects.filter(pk=evaluation.pk).update(
        status=StatusChoices.PROCESSING
    )
    with patch("evaluations.engine.run_eval", engine):
        evaluations._run_eval(
            evaluation.eval_template,
            evaluation.input_data,
            None,
            evaluation.user,
            evaluation.workspace,
            organization=evaluation.organization,
            evaluation_id=str(evaluation.pk),
        )


def _retry(evaluation, result):
    with (
        patch("tfc.temporal.evaluations.activities.close_old_connections"),
        patch("tracer.utils.inline_evals.trigger_inline_eval"),
        patch("evaluations.engine.run_eval", return_value=result),
    ):
        outcome = _run_single_evaluation_sync(str(evaluation.pk))
    assert outcome["status"] == StatusChoices.COMPLETED


def test_the_retry_counts_what_the_first_worker_could_not(
    evaluation, cost_rows, emitted, standalone_eval_result
):
    with pytest.raises(_WorkerGone):
        _first_try(evaluation, Mock(side_effect=_WorkerGone))
    assert emitted == []

    _retry(evaluation, standalone_eval_result)

    assert len(emitted) == 1
    # Charged once: the retry finishes the cost row of the first try.
    (row,) = cost_rows()
    assert row.status == "success"
    assert emitted[0].properties["log_id"] == str(row.log_id)


def test_a_first_try_that_had_sent_its_usage_is_not_counted_twice(
    evaluation, cost_rows, emitted, standalone_eval_result
):
    _first_try(evaluation, Mock(return_value=standalone_eval_result))
    # Its worker ends before the result is stored.
    _retry(evaluation, standalone_eval_result)

    first, second = emitted
    # Billing keeps one event for each id.
    assert first.event_id == second.event_id
    assert len(cost_rows()) == 1


@pytest.mark.parametrize("remembered", [True, False])
def test_a_jev_run_keeps_its_id(
    evaluation, cost_rows, emitted, standalone_eval_result, monkeypatch, remembered
):
    """The id is the evaluation's own, whether or not a retry finds the cost row."""
    jev = Mock(return_value=True)
    monkeypatch.setattr(evaluations, "_emit_jev_usage", jev)
    if not remembered:
        monkeypatch.setattr(evaluations, "_keep_cost_row", lambda *_a: None)

    _first_try(evaluation, Mock(return_value=standalone_eval_result))
    _retry(evaluation, standalone_eval_result)

    first, second = (call.kwargs["run_id"] for call in jev.call_args_list)
    assert first == second
    assert len(cost_rows()) == 1


def test_the_parts_of_a_composite_keep_their_ids(evaluation, monkeypatch):
    from model_hub.utils.composite_execution import CompositeRunOutcome

    composite = SimpleNamespace(
        id=evaluation.eval_template_id,
        name="Composite",
        template_type="composite",
        aggregation_enabled=True,
        config={},
    )
    children = Mock()
    children.objects.filter.return_value.select_related.return_value.order_by.return_value = [
        SimpleNamespace(child_id="child")
    ]
    monkeypatch.setattr("model_hub.models.evals_metric.CompositeEvalChild", children)
    monkeypatch.setattr(
        "model_hub.utils.composite_execution.prepare_composite_child", Mock()
    )
    run = Mock(
        return_value=CompositeRunOutcome(
            child_results=[],
            aggregate_score=1.0,
            aggregate_pass=True,
            summary="",
            error_localizer_results=None,
        )
    )
    monkeypatch.setattr(
        "model_hub.utils.composite_execution.execute_composite_children_sync", run
    )

    def step(evaluation_id):
        evaluations._run_eval(
            composite,
            INPUTS,
            None,
            evaluation.user,
            evaluation.workspace,
            organization=evaluation.organization,
            evaluation_id=evaluation_id,
        )
        return run.call_args.kwargs["usage_step"]

    stored = str(evaluation.pk)
    assert step(stored) == step(stored)
    assert step(stored)["run"] == stored
    # A direct call is not stored: each one is a run of its own.
    assert step(None) is None


@pytest.fixture
def ledger(organization, monkeypatch):
    """What the real counting job writes for the organization."""
    consumer = pytest.importorskip("ee.cloud.billing.consumer")
    from ee.usage.models.usage import (
        OrganizationSubscription,
        PlanChoices,
        SubscriptionTier,
        UsageEventLog,
    )
    from ee.usage.services.emitter import get_redis

    tier, _ = SubscriptionTier.objects.get_or_create(
        name="free", defaults={"wallet_refill_amount": 0}
    )
    OrganizationSubscription.objects.create(
        organization=organization, subscription_tier=tier, plan=PlanChoices.FREE.value
    )
    redis = get_redis()

    def purge():
        for key in redis.keys("usage:*"):
            redis.delete(key)

    def count():
        while consumer.process_batch():
            pass
        return UsageEventLog.objects.filter(organization=organization).count()

    purge()
    consumer._ensure_consumer_group()
    yield count
    purge()


@pytest.mark.requires_ee
@pytest.mark.parametrize("ends", ["during the run", "after the usage was sent"])
def test_the_ledger_holds_it_once(
    evaluation, cost_rows, ledger, standalone_eval_result, ends
):
    if ends == "during the run":
        with pytest.raises(_WorkerGone):
            _first_try(evaluation, Mock(side_effect=_WorkerGone))
        assert ledger() == 0
    else:
        _first_try(evaluation, Mock(return_value=standalone_eval_result))
        assert ledger() == 1

    _retry(evaluation, standalone_eval_result)

    assert ledger() == 1
