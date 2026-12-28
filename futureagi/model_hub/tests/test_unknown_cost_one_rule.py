"""One rule decides whether a usage event is flagged as an unknown price.

The flag (``pricing_source: "unknown"``) says the price list lacks the model
whose cost the event's amount came from. A cost nobody collected (``{}``, or
no total and no source) is not that. Two senders used to look the model's
price up again when the cost named no source and flagged on the result; they
now flag on the cost the amount came from, except for a composite child that
reports no amount but did use tokens, where the sender prices the tokens
itself and so its own lookup is the cost the amount came from.
"""

import importlib
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt import model_pricing
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.tests.test_unknown_model_cost_billing import (
    PER_RUN_FEE,
    UNKNOWN,
    _runner,
)

# Break the tracer.utils.eval <-> model_hub.tasks import cycle.
importlib.import_module("model_hub.tasks")

pytestmark = pytest.mark.requires_ee

UNPRICED_MODEL = "my-byok-model"
PRICED_MODEL = "gpt-4o"
TOKENS = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
NOT_COLLECTED = {"total_cost": None, "pricing_source": "not_collected"}


def _assert_fee_only(event, amount=PER_RUN_FEE * 100):
    """The event carries the per-run fee alone as its cost."""
    assert event.amount == pytest.approx(amount)
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(PER_RUN_FEE)


@pytest.fixture(autouse=True)
def billing_config():
    config = Mock()
    config.get_eval_per_run_fee.return_value = PER_RUN_FEE
    config.calculate_ai_credits.side_effect = lambda usd: usd * 100
    with patch("ee.usage.services.config.BillingConfig.get", return_value=config):
        yield config


# --- the dataset cell sender --------------------------------------------------


def _cell_event(cost, token_usage=None):
    instance = SimpleNamespace(
        cost=cost,
        token_usage=TOKENS if token_usage is None else token_usage,
        _effective_model=UNPRICED_MODEL,
    )
    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        _runner()._emit_cell_usage(
            instance, SimpleNamespace(log_id="log-1"), SimpleNamespace(id="row-1")
        )
    emit.assert_called_once()
    return emit.call_args.args[0]


@pytest.mark.parametrize(
    "cost",
    [{}, {"total_cost": None}, NOT_COLLECTED],
    ids=["empty", "no-total-no-source", "not-collected"],
)
def test_a_cell_whose_cost_nobody_collected_is_not_flagged_unknown(cost):
    event = _cell_event(dict(cost))
    assert "pricing_source" not in event.properties
    _assert_fee_only(event, amount=1)  # the row is sent as one run


def test_a_cell_with_an_unknown_cost_is_flagged_and_bills_the_fee_alone():
    event = _cell_event(dict(UNKNOWN))
    assert event.properties["pricing_source"] == "unknown"
    _assert_fee_only(event, amount=1)  # the row is sent as one run


# --- the sender in views/utils/evals.py -------------------------------------


@pytest.fixture
def child_template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="unknown-cost-child",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "score", "eval_type_id": "CustomPromptEvaluator"},
        output_type_normalized="percentage",
        pass_threshold=0.5,
    )


@pytest.fixture
def run_event(monkeypatch, child_template, organization, workspace):
    """Run ``run_eval_func`` for a child whose evaluator reports ``cost`` and
    ``token_usage`` on the unpriced model; return the usage event it emits."""

    import model_hub.views.utils.evals as evals_module
    from model_hub.views.utils.evals import run_eval_func
    from tfc.constants.api_calls import APICallStatusChoices

    def run(*, source, cost, token_usage, model=UNPRICED_MODEL, own_key=False):
        captured = []

        class FakeEvalInstance:
            _effective_model = model

            def run(self, **_kwargs):
                return SimpleNamespace(
                    eval_results=[
                        {
                            "data": {"input": "hello"},
                            "failure": None,
                            "reason": "ok",
                            "runtime": 0.01,
                            "model": model,
                            "metrics": None,
                            "metadata": {},
                        }
                    ]
                )

        if own_key:
            FakeEvalInstance.ran_only_on_own_key = lambda _self: True
        FakeEvalInstance.cost = cost
        FakeEvalInstance.token_usage = token_usage
        log_row = SimpleNamespace(
            log_id="log-1",
            config="{}",
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(),
        )
        monkeypatch.setattr(
            evals_module, "log_and_deduct_cost_for_api_request", lambda **_k: log_row
        )
        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda *_a, **_k: SimpleNamespace(allowed=True),
        )
        monkeypatch.setattr(
            "ee.usage.services.emitter.emit", lambda event: captured.append(event)
        )
        monkeypatch.setattr(
            "model_hub.views.utils.evals.EvaluationRunner._create_eval_instance",
            lambda *_a, **_k: FakeEvalInstance(),
        )
        monkeypatch.setattr(
            "model_hub.views.utils.evals.EvaluationRunner.map_fields",
            lambda *_a, **_k: {"input": "hello"},
        )
        monkeypatch.setattr(
            "model_hub.views.utils.evals.EvaluationRunner.format_output",
            lambda *_a, **_k: 0.7,
        )
        run_eval_func(
            {"config": {}, "params": {}},
            {"input": "hello"},
            child_template,
            organization,
            model=model,
            workspace=workspace,
            source=source,
        )
        assert len(captured) == 1
        return captured[0]

    return run


@pytest.mark.parametrize(
    "cost",
    [{}, {"total_cost": None}, NOT_COLLECTED],
    ids=["empty", "no-total", "not-collected"],
)
def test_a_plain_eval_whose_cost_nobody_collected_is_not_flagged_unknown(
    run_event, cost
):
    event = run_event(source="dataset", cost=dict(cost), token_usage=TOKENS)
    assert "pricing_source" not in event.properties
    _assert_fee_only(event)


def test_a_plain_eval_with_an_unknown_cost_is_still_flagged(run_event):
    event = run_event(source="dataset", cost=dict(UNKNOWN), token_usage=TOKENS)
    assert event.properties["pricing_source"] == "unknown"
    _assert_fee_only(event)


def test_a_composite_child_with_a_zero_cost_and_tokens_on_an_unpriced_model_is_flagged(
    run_event,
):
    """The sender prices the tokens itself here and finds no price: a real
    unknown price. The amount is the per-run fee alone, as before."""
    event = run_event(
        source="composite_eval", cost={"total_cost": 0}, token_usage=TOKENS
    )
    assert event.properties["pricing_source"] == "unknown"
    _assert_fee_only(event)


def test_a_composite_child_with_no_cost_and_tokens_on_an_unpriced_model_is_flagged(
    run_event,
):
    event = run_event(source="composite_eval", cost={}, token_usage=TOKENS)
    assert event.properties["pricing_source"] == "unknown"
    _assert_fee_only(event)


def test_a_composite_child_with_no_cost_and_no_tokens_is_not_flagged(run_event):
    event = run_event(source="composite_eval", cost={}, token_usage={})
    assert "pricing_source" not in event.properties
    _assert_fee_only(event)


def test_a_composite_child_with_an_unknown_cost_and_no_tokens_is_still_flagged(
    run_event,
):
    event = run_event(source="composite_eval", cost=dict(UNKNOWN), token_usage={})
    assert event.properties["pricing_source"] == "unknown"
    _assert_fee_only(event)


# --- a composite child on a priced model ------------------------------------


def test_a_composite_child_with_an_unknown_cost_on_a_priced_model_is_not_flagged(
    run_event,
):
    """The evaluator's cost says unknown, but the sender prices the tokens itself
    and finds a price: the event is a priced amount and must not read as unknown.
    Every property the sender writes for that amount is checked."""
    priced = calculate_total_cost(PRICED_MODEL, dict(TOKENS))
    assert priced["total_cost"], "the price list must price this model"
    assert priced["pricing_source"] != "unknown"

    event = run_event(
        source="composite_eval",
        cost=dict(UNKNOWN),
        token_usage=TOKENS,
        model=PRICED_MODEL,
    )

    llm_cost = Decimal(str(priced["total_cost"]))
    raw_cost = llm_cost + Decimal(str(PER_RUN_FEE))
    assert event.properties["pricing_source"] == priced["pricing_source"]
    assert event.properties["llm_cost_source"] == "token_pricing"
    assert event.properties["llm_cost_usd"] == str(llm_cost)
    assert event.properties["reported_llm_cost_usd"] == "0"
    assert event.properties["raw_cost_usd"] == str(raw_cost)
    assert event.amount == pytest.approx(float(raw_cost) * 100)


@pytest.mark.parametrize(("held", "expected"), [(True, 0.75), (False, 1.5)])
def test_a_composite_child_is_priced_from_its_tokens_at_the_held_price(
    run_event, settings, monkeypatch, held, expected
):
    """Gemini 3.7 Flash costs twice as much from 1 January 2027;
    PLATFORM_AI_PRICES_AT keeps the price of the evaluation."""
    settings.PLATFORM_AI_PRICES_AT = (
        datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC) if held else None
    )
    monkeypatch.setattr(
        model_pricing, "_utcnow", lambda: datetime(2027, 1, 2, tzinfo=UTC)
    )
    event = run_event(
        source="composite_eval",
        cost={"total_cost": 0},
        token_usage={"prompt_tokens": 1_000_000, "completion_tokens": 0},
        model="gemini/gemini-3.7-flash",
    )
    assert event.properties["llm_cost_usd"] == str(expected)
    assert event.amount == pytest.approx((expected + PER_RUN_FEE) * 100)


# --- the cost the amount came from, when the lookup cannot answer -----------


@pytest.fixture
def lookup_raises(monkeypatch):
    monkeypatch.setattr(
        "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
        Mock(side_effect=RuntimeError("price list unavailable")),
    )


def test_a_composite_child_whose_price_lookup_raises_is_judged_by_its_own_cost(
    run_event, lookup_raises
):
    uncollected = run_event(source="composite_eval", cost={}, token_usage=TOKENS)
    assert "pricing_source" not in uncollected.properties
    _assert_fee_only(uncollected)

    unknown = run_event(source="composite_eval", cost=dict(UNKNOWN), token_usage=TOKENS)
    assert unknown.properties["pricing_source"] == "unknown"
    _assert_fee_only(unknown)


def test_a_composite_child_with_a_not_collected_cost_and_tokens_is_flagged_by_its_own_lookup(
    run_event,
):
    """Only a composite child is priced by the sender: a plain eval with the same
    cost is not flagged (see the plain-eval test above)."""
    event = run_event(
        source="composite_eval", cost=dict(NOT_COLLECTED), token_usage=TOKENS
    )
    assert event.properties["pricing_source"] == "unknown"
    _assert_fee_only(event)


# --- what counts as reporting tokens -------------------------------------------


@pytest.mark.parametrize(
    "usage, expected",
    [
        ({"prompt_tokens": 1}, True),
        ({"completion_tokens": 5}, True),
        ({"prompt_tokens": 0, "completion_tokens": 0}, False),
        ({"prompt_tokens": 0}, False),
        ({"total_tokens": 120}, False),
        ({"prompt_tokens": True}, False),
        ({"prompt_tokens": "5"}, False),
        ({"prompt_tokens": None, "completion_tokens": -1}, False),
        ({}, False),
        (None, False),
        ("tokens", False),
    ],
)
def test_only_a_positive_prompt_or_completion_count_reports_tokens(usage, expected):
    from model_hub.views.utils.evals import _reports_tokens

    assert _reports_tokens(usage) is expected


# --- the other senders --------------------------------------------------------


def test_a_tracer_eval_with_an_unknown_cost_is_flagged_and_bills_the_fee_alone():
    from tracer.utils import eval as tracer_eval

    def event_for(cost):
        result = SimpleNamespace(
            cost=cost,
            token_usage=TOKENS,
            model_used=UNPRICED_MODEL,
            evaluator=None,
        )
        with (
            patch.object(tracer_eval, "_emit_jev_usage", return_value=False),
            patch("ee.usage.services.emitter.emit") as emit,
        ):
            tracer_eval._emit_eval_billing(
                org_id="org-1",
                source_id="span-1",
                target_type="span",
                result=result,
                custom_eval_config=SimpleNamespace(
                    model=UNPRICED_MODEL, eval_template=None
                ),
                ws_id=None,
                api_call_log_row=SimpleNamespace(log_id="log-1"),
                api_call_type="turing_large_evaluator",
            )
        emit.assert_called_once()
        return emit.call_args.args[0]

    unknown = event_for(dict(UNKNOWN))
    assert unknown.properties["pricing_source"] == "unknown"
    _assert_fee_only(unknown)

    uncollected = event_for({})
    assert "pricing_source" not in uncollected.properties
    _assert_fee_only(uncollected)


def test_the_gateway_reports_an_unknown_price_and_charges_nothing_for_it():
    from agentcc.services import log_ingestion

    entry = {
        "cost": 0,
        "metadata": {},
        "model": UNPRICED_MODEL,
        "prompt_tokens": 100,
        "completion_tokens": 20,
    }
    unpriced_models = set()
    with (
        patch(
            "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
            return_value=dict(UNKNOWN),
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.model_pricing.get_model_info",
            return_value=None,
        ),
    ):
        assert log_ingestion._compute_cost(entry, unpriced_models) == 0
    assert unpriced_models == {UNPRICED_MODEL}
