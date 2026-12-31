"""R-16, R-17: attempt identities and usage units, with mocked emission."""

import sys
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator
from ee.jev.metering import build_usage_events, usage_event_id
from ee.usage.schemas.event_types import BillingEventType
from evaluations.tests.activity_usage_support import given_ids, ids_by_run, in_activity
from evaluations.usage_step import scheduled_activity

pytestmark = pytest.mark.requires_ee


def instance():
    client = Mock()
    client.evaluate.return_value = {
        "model": "jev-1.13.0",
        "answers": {"q1": {"type": "noul", "noul": 0.8}},
        "usage": {"input_tokens": 412, "output_tokens": 6},
    }
    client.attempts = [
        {"attempt": 1, "outcome": "error", "usage": {}},
        {
            "attempt": 2,
            "outcome": "success",
            "usage": {"input_tokens": 412, "output_tokens": 6},
        },
    ]
    client.attempt = 2
    client.gateway_request_id = None
    evaluator = JevEvaluator(rule_prompt="Judge", model="jev-latest", client=client)
    evaluator._evaluate()
    return evaluator


def test_r17_usage_properties_and_attempt_ids():
    """The answer's event is keyed to the run alone, and each other attempt to
    the run and its attempt."""
    events = build_usage_events(
        instance(), org_id="trusted-org", cell_or_run_id="run-1", amount=0
    )
    assert len(events) == 2
    assert events[0].event_id == usage_event_id("run-1", 1)
    event = events[1]
    assert event.event_id == usage_event_id("run-1")
    assert event.org_id == "trusted-org"
    assert event.event_type == "jev_evaluator"
    assert event.amount == 0
    assert event.properties == {
        "provider": "typesafe",
        "service": "jev",
        "requested_model": "jev-latest",
        "actual_model": "jev-1.13.0",
        "mapping_revision": instance().last_jev["mapping_revision"],
        "input_tokens": 412,
        "output_tokens": 6,
        "attempt": 2,
        "outcome": "success",
    }
    assert events[0].properties["actual_model"] is None
    assert events[0].properties["outcome"] == "error"


def test_usage_events_are_accepted_by_the_billing_consumer():
    """The consumer drops unknown event types and parses event_id as a UUID."""
    events = build_usage_events(
        instance(), org_id="org", cell_or_run_id="run-1", amount=0.1
    )
    for event in events:
        assert BillingEventType(event.event_type) is BillingEventType.JEV_EVALUATOR
        assert str(uuid.UUID(event.event_id)) == event.event_id
    assert events[0].event_id != events[1].event_id


def test_flat_price_ignores_token_counts():
    # Bring your own key: the eval costs the same however many tokens it used.
    assert instance().cost["total_cost"] == 0


def test_v2_credits_per_answer_uses_usd_rate_instead_of_run_count(monkeypatch):
    """Pricing V2's ``per_call`` field is a run quantity, never dollars."""
    from ee.jev import metering

    config = SimpleNamespace(
        # An AI provider's markup, which the flat judge fee must not carry.
        calculate_ai_credits=lambda usd: float(usd) * 1.2 * 100,
        get_eval_per_run_fee=lambda: 0.0005,
        # This deliberately looks like the old broken path.  A value of one
        # here must not become 100 credits.
        get_call_type=lambda _name: SimpleNamespace(per_call=1),
    )
    from ee.usage.services.config import BillingConfig

    monkeypatch.setattr(BillingConfig, "get", classmethod(lambda cls: config))
    monkeypatch.setattr(
        "ee.usage.services.metering.get_cached_plan", lambda _org_id: "developer"
    )
    monkeypatch.setattr(metering, "_v2_eval_judge_usd_rate", lambda: 0.001)

    assert metering.credits_per_answer(SimpleNamespace(id="org-v2")) == 0.1


@pytest.mark.parametrize("error", ["validation", "database", "interface"])
def test_an_unreadable_plan_is_charged_the_eval_fee(monkeypatch, error):
    """The plan lookup failing must not drop the run's usage event."""
    from django.core.exceptions import ValidationError
    from django.db import DatabaseError, InterfaceError

    from ee.jev import metering
    from ee.usage.services.config import BillingConfig

    raised = {
        "validation": ValidationError("not an organization's id"),
        "database": DatabaseError("down"),
        "interface": InterfaceError("connection already closed"),
    }[error]
    config = SimpleNamespace(
        calculate_ai_credits=lambda usd: float(usd) * 100,
        get_eval_per_run_fee=lambda: 0.0005,
    )
    monkeypatch.setattr(BillingConfig, "get", classmethod(lambda cls: config))
    monkeypatch.setattr(
        "ee.usage.services.metering.get_cached_plan", Mock(side_effect=raised)
    )

    assert metering.credits_per_answer("org") == pytest.approx(0.05)


@pytest.mark.parametrize("takes_a_path", [True, False])
def test_v2_eval_judge_rate_reads_first_usd_tier(monkeypatch, settings, takes_a_path):
    """From the configured catalog, whose path the loader's one-path cache is
    kept under; a loader that takes no path is asked without it."""
    from ee.jev import metering

    settings.BILLING_CONFIG_PATH = "/configured/billing.yaml"
    paths = []

    catalog = SimpleNamespace(
        usage_rates={
            "eval_judge_runs": SimpleNamespace(tiers=[SimpleNamespace(usd=0.001)])
        }
    )
    pricing_v2 = SimpleNamespace(
        load_catalog=(lambda path=None: paths.append(path) or catalog)
        if takes_a_path
        else (lambda: catalog)
    )
    billing = SimpleNamespace(pricing_v2=pricing_v2)
    cloud = SimpleNamespace(billing=billing)
    monkeypatch.setitem(sys.modules, "ee.cloud", cloud)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", billing)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pricing_v2)

    assert metering._v2_eval_judge_usd_rate() == pytest.approx(0.001)
    assert paths == (["/configured/billing.yaml"] if takes_a_path else [])


@pytest.mark.parametrize(("markup", "credits"), [("1.2", 0.06), ("1.0", 0.05)])
def test_an_answer_costs_the_eval_fee_in_credits_and_is_charged_that(markup, credits):
    """credits_per_answer is the one price of a Jev answer: Instant eval
    estimates with it and the usage event charges it."""
    from decimal import Decimal

    from ee.jev.metering import credits_per_answer, emit_usage_events
    from ee.usage.schemas.billing_config import BillingConfigSchema
    from ee.usage.services.config import BillingConfig

    config = BillingConfig(
        BillingConfigSchema(
            plans={},
            dimensions={},
            pricing_tiers={},
            entitlements={},
            api_call_types={},
            ee_bands={},
            ai_credit_models={},
            ai_cost_markup=Decimal(markup),
            eval_per_run_fee=Decimal("0.0005"),
        )
    )
    with (
        patch("ee.usage.services.config.BillingConfig.get", return_value=config),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        price = credits_per_answer()
        emit_usage_events(instance(), org_id="org", cell_or_run_id="run")
    assert price == config.calculate_ai_credits(config.get_eval_per_run_fee())
    assert price == pytest.approx(credits)
    # The failed attempt is free; the answer is charged the price.
    assert [call.args[0].amount for call in emit.call_args_list] == [0, price]


def test_r17_completed_result_redelivery_has_same_idempotency_keys():
    evaluator = instance()
    first = build_usage_events(
        evaluator, org_id="org", cell_or_run_id="run", amount=0.1
    )
    redelivered = build_usage_events(
        evaluator, org_id="org", cell_or_run_id="run", amount=0.1
    )
    assert [e.event_id for e in first] == [e.event_id for e in redelivered]
    assert [e.amount for e in first] == [0, 0.1]


def test_r17_dataset_runner_emits_jev_properties():
    from model_hub.views.eval_runner import EvaluationRunner

    evaluator = instance()
    runner = object.__new__(EvaluationRunner)
    runner.user_eval_metric = SimpleNamespace(
        config={"config": {}},
        error_localizer=False,
        id="metric",
        model="jev-latest",
        organization=SimpleNamespace(id="trusted-org"),
        template=SimpleNamespace(error_localizer_enabled=False),
    )
    runner.organization_id = "trusted-org"
    runner.source = "dataset"
    runner.source_id = "dataset-id"
    runner.replace_column_id = "column-id"
    runner.eval_template = SimpleNamespace(eval_type="llm", config={})
    runner.experiment_dataset = False
    runner.optimize = False
    # As the constructor sets them: no version is pinned for this run.
    runner.version_number = None
    runner._resolved_version = None
    runner.update_config_list_values = Mock(return_value={})
    runner._handle_api_call = Mock(
        return_value=SimpleNamespace(log_id="run-1", config="{}", save=Mock())
    )
    runner._handle_api_call_status = Mock()
    runner._run_evaluation = Mock(
        return_value=(None, None, None, None, evaluator, None)
    )
    runner._format_response = Mock(return_value={"reason": None})
    runner.format_output = Mock(return_value="Passed")
    with (
        patch("model_hub.views.eval_runner.Column.objects.filter") as columns,
        patch("ee.usage.services.config.BillingConfig.get") as billing,
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        columns.return_value.values.return_value = []
        billing.return_value.get_eval_per_run_fee.return_value = 0.0005
        billing.return_value.calculate_ai_credits.return_value = 0.06
        runner._process_eval_result(
            SimpleNamespace(id="row", dataset_id="dataset-id"), {}
        )
        columns.assert_called_once_with(id__in=[], dataset_id="dataset-id")
    # Flat pricing: only the per-run fee is converted to credits, and the
    # answer is charged that (credits_per_answer, as on every Jev path).
    conversions = billing.return_value.calculate_ai_credits.call_args_list
    assert conversions and all(c.args == (0.0005,) for c in conversions)
    events = [call.args[0] for call in emit.call_args_list]
    assert [event.amount for event in events] == [0, 0.06]
    assert [event.event_id for event in events] == [
        usage_event_id("run-1", 1),
        usage_event_id("run-1"),
    ]
    assert events[-1].properties["output_tokens"] == 6


def test_billing_event_type_relabels_only_jev_runs():
    from sdk.utils.helpers import _get_billing_event_type

    legacy = "turing_large_evaluator"
    assert _get_billing_event_type(legacy, "jev-latest") == "jev_evaluator"
    assert _get_billing_event_type(legacy, None, "jev-1.13.0") == "jev_evaluator"
    assert _get_billing_event_type(legacy, None, evaluator=instance()) == (
        "jev_evaluator"
    )
    assert _get_billing_event_type(legacy, "gpt-4o", evaluator=object()) == legacy
    assert _get_billing_event_type(legacy) == legacy


def test_tracer_eval_billing_labels_jev_by_model_used():
    """A trace eval whose config leaves the model to the template still bills
    as jev_evaluator, from the model the engine actually ran."""
    from tracer.utils.eval import _emit_eval_billing

    result = SimpleNamespace(
        model_used="jev-1.13.0",
        cost={"total_cost": 0.0},
        token_usage={"prompt_tokens": 412, "completion_tokens": 6},
    )
    with (
        patch("ee.usage.services.config.BillingConfig.get") as billing,
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        billing.return_value.get_eval_per_run_fee.return_value = 0.0005
        billing.return_value.calculate_ai_credits.return_value = 0.06
        _emit_eval_billing(
            org_id="org",
            api_call_type="turing_large_evaluator",
            source_id="eval",
            target_type="span",
            result=result,
            custom_eval_config=SimpleNamespace(model=None),
            ws_id=None,
            api_call_log_row=None,
        )
    event = emit.call_args.args[0]
    assert event.event_type == "jev_evaluator"
    assert event.amount == 0.06


def test_tracer_eval_billing_emits_the_jev_events_for_a_jev_run():
    """Span, trace and session evals bill a Jev run with the metering events,
    keyed to the run, whatever model name TypeSafe reported."""
    from tracer.utils.eval import _emit_eval_billing

    evaluator = instance()
    result = SimpleNamespace(
        model_used="jev-1.14.0",
        cost={"total_cost": 0.0},
        token_usage={"prompt_tokens": 412, "completion_tokens": 6},
        evaluator=evaluator,
    )
    with (
        patch("ee.usage.services.config.BillingConfig.get") as billing,
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        billing.return_value.get_eval_per_run_fee.return_value = 0.0005
        billing.return_value.calculate_ai_credits.return_value = 0.06
        _emit_eval_billing(
            org_id="org",
            api_call_type="turing_large_evaluator",
            source_id="eval",
            target_type="span",
            result=result,
            custom_eval_config=SimpleNamespace(model=None),
            ws_id=None,
            api_call_log_row=SimpleNamespace(log_id="run-1"),
        )
    billing.return_value.calculate_ai_credits.assert_called_once_with(0.0005)
    events = [
        call.args[0].model_dump(exclude={"timestamp"}) for call in emit.call_args_list
    ]
    expected = build_usage_events(
        evaluator, org_id="org", cell_or_run_id="run-1", amount=0.06
    )
    assert events == [event.model_dump(exclude={"timestamp"}) for event in expected]
    assert [event["amount"] for event in events] == [0, 0.06]


def test_emit_jev_usage_forwards_workspace_id_as_extra_property():
    from sdk.utils.helpers import _emit_jev_usage

    evaluator = instance()
    with patch("sdk.utils.helpers._emit_jev_usage_billed", return_value=0.06) as billed:
        assert (
            _emit_jev_usage(
                evaluator, org_id="org-1", run_id="run-1", workspace_id="ws-1"
            )
            is True
        )
        billed.assert_called_once_with(
            evaluator,
            org_id="org-1",
            run_id="run-1",
            extra_properties={"workspace_id": "ws-1"},
        )

    with patch("sdk.utils.helpers._emit_jev_usage_billed", return_value=0.06) as billed:
        assert _emit_jev_usage(evaluator, org_id="org-1", run_id="run-1") is True
        billed.assert_called_once_with(
            evaluator,
            org_id="org-1",
            run_id="run-1",
            extra_properties=None,
        )


def test_emit_jev_usage_leaves_other_evaluators_to_the_caller():
    from sdk.utils.helpers import _emit_jev_usage

    with patch("ee.usage.services.emitter.emit") as emit:
        assert _emit_jev_usage(object(), org_id="org", run_id="run") is False
        assert _emit_jev_usage(None, org_id="org", run_id="run") is False
    emit.assert_not_called()


def test_resolve_charge_event_id_reuses_unconsumed_legacy_charge_in_redis_stream():
    """An unconsumed legacy attempt-keyed charge sitting in Redis usage:events
    must be reused by a newer worker so the billing consumer never double-charges."""
    import redis
    from django.conf import settings

    from ee.jev.metering import (
        _CHARGE_FENCE_KEY_PREFIX,
        emit_usage_events,
        resolve_charge_event_id,
    )
    from ee.usage.services import emitter

    rds = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    run_id = f"stream-legacy-{uuid.uuid4().hex[:10]}"
    legacy_id = usage_event_id(run_id, 1)
    fence_key = f"{_CHARGE_FENCE_KEY_PREFIX}{run_id}"
    entry_id = None
    try:
        rds.delete(fence_key)
        entry_id = rds.xadd(
            emitter.STREAM_KEY,
            {
                "event_id": legacy_id,
                "org_id": "org-stream",
                "event_type": BillingEventType.JEV_EVALUATOR.value,
                "amount": "0.05",
            },
        )
        resolved = resolve_charge_event_id(run_id, redis_client=rds)
        assert resolved == legacy_id

        # Second call after stream entry is trimmed still hits the Redis fence.
        rds.xdel(emitter.STREAM_KEY, entry_id)
        entry_id = None
        assert resolve_charge_event_id(run_id, redis_client=rds) == legacy_id

        emitted = []
        with (
            patch("ee.usage.services.emitter.get_redis", return_value=rds),
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
            patch("ee.jev.metering.credits_per_answer", return_value=0.05),
        ):
            emit_usage_events(instance(), org_id="org-stream", cell_or_run_id=run_id)
        charge_events = [e for e in emitted if e.amount > 0]
        assert len(charge_events) == 1
        assert charge_events[0].event_id == legacy_id
    finally:
        if entry_id is not None:
            rds.xdel(emitter.STREAM_KEY, entry_id)
        rds.delete(fence_key)


def test_resolve_charge_event_id_fence_binds_concurrent_retries_to_one_id():
    """Once a run claims its charge event_id in Redis, retries reuse that exact id."""
    import redis
    from django.conf import settings

    from ee.jev.metering import _CHARGE_FENCE_KEY_PREFIX, resolve_charge_event_id

    rds = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    run_id = f"fence-run-{uuid.uuid4().hex[:10]}"
    fence_key = f"{_CHARGE_FENCE_KEY_PREFIX}{run_id}"
    try:
        rds.delete(fence_key)
        first = resolve_charge_event_id(run_id, redis_client=rds)
        assert first == usage_event_id(run_id)
        assert rds.get(fence_key) == first
        second = resolve_charge_event_id(run_id, redis_client=rds)
        assert second == first
    finally:
        rds.delete(fence_key)


def _bill_a_span(target_id="span-1", config_id="config-1"):
    from tracer.utils.eval import _emit_eval_billing

    _emit_eval_billing(
        org_id="org",
        api_call_type="turing_large_evaluator",
        source_id="eval",
        target_type="span",
        result=SimpleNamespace(
            model_used="jev-1.14.0", cost={}, token_usage={}, evaluator=instance()
        ),
        custom_eval_config=SimpleNamespace(id=config_id, model=None),
        ws_id=None,
        # Each try logs its call anew.
        api_call_log_row=SimpleNamespace(log_id=str(uuid.uuid4())),
        target_id=target_id,
    )


def _bill_a_cell(row_id="row-1", column_id="column-1"):
    from model_hub.views.eval_runner import EvaluationRunner

    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.user_eval_metric_id = "metric-1"
    runner.user_eval_metric = SimpleNamespace(
        id="metric-1", model="jev-latest", config=None, template=None
    )
    runner.organization_id = "org"
    runner.eval_template = SimpleNamespace(eval_type="llm")
    runner.source, runner.source_id = "dataset", "dataset-1"
    runner.replace_column_id = runner.usage_column_id = column_id
    runner.usage_scope = scheduled_activity()
    runner._emit_cell_usage(
        instance(),
        SimpleNamespace(log_id=str(uuid.uuid4())),
        SimpleNamespace(id=row_id),
    )


@pytest.fixture
def jev_events():
    events = []
    with (
        patch("ee.usage.services.config.BillingConfig.get") as billing,
        patch("ee.usage.services.emitter.emit", events.append),
    ):
        billing.return_value.get_eval_per_run_fee.return_value = 0.0005
        billing.return_value.calculate_ai_credits.return_value = 0.06
        yield events


@pytest.mark.parametrize("bill", [_bill_a_span, _bill_a_cell])
def test_a_task_that_runs_again_reports_the_same_jev_events(jev_events, bill):
    """Its first try can end after its events and before its result."""
    ids = ids_by_run(bill, jev_events)
    assert len(ids.first_try) == 2  # one per attempt: refused, then answered
    assert ids.first_try == ids.second_try
    assert ids.first_try.isdisjoint(ids.scheduled_once_more | ids.new_run)
    assert ids.scheduled_once_more.isdisjoint(ids.new_run)


@pytest.mark.parametrize("bill", [_bill_a_span, _bill_a_cell])
def test_other_jev_runs_of_one_activity_never_share_an_id(jev_events, bill):
    def several():
        for one in "ab":
            for other in "ab":
                bill(one, other)

    in_activity(several)
    assert len(given_ids(jev_events)) == len(jev_events) == 8


@pytest.mark.parametrize("bill", [_bill_a_span, _bill_a_cell])
def test_jev_runs_outside_a_task_are_each_billed(jev_events, bill):
    bill()
    bill()
    assert len(given_ids(jev_events)) == len(jev_events) == 4
