"""A judge run on a model with no known price still bills its run (OME-2288).

An unpriced custom or BYOK model reports ``total_cost: None``. Every billing
site used to add the per-run fee to that None; the TypeError was swallowed, so
the run completed with no usage event. Each path must now send exactly one
event charged at the per-run fee, and log the unknown price.
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

pytest.importorskip("ee.usage.services.emitter")

# Break the tracer.utils.eval <-> model_hub.tasks import cycle.
import model_hub.tasks  # noqa: E402,F401
from agentic_eval.core_evals.fi_utils import token_count_helper  # noqa: E402
from agentic_eval.core_evals.fi_utils.token_count_helper import (  # noqa: E402
    known_total_cost,
)
from model_hub.views.eval_runner import EvaluationRunner  # noqa: E402

pytestmark = pytest.mark.requires_ee

PER_RUN_FEE = 0.0005
UNKNOWN = {
    "total_cost": None,
    "prompt_cost": None,
    "completion_cost": None,
    "pricing_source": "unknown",
}


@pytest.fixture(autouse=True)
def billing_config():
    config = Mock()
    config.get_eval_per_run_fee.return_value = PER_RUN_FEE
    config.calculate_ai_credits.side_effect = lambda usd: usd * 100
    with patch("ee.usage.services.config.BillingConfig.get", return_value=config):
        yield config


def test_an_unknown_price_counts_as_zero_and_is_logged():
    logger = Mock()
    with patch.object(token_count_helper, "logger", logger):
        assert known_total_cost(dict(UNKNOWN), model="my-byok-model") == 0
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args[0] == "eval_cost_unknown"
    assert logger.warning.call_args.kwargs["pricing_source"] == "unknown"
    assert logger.warning.call_args.kwargs["model"] == "my-byok-model"


@pytest.mark.parametrize("cost", [None, {}, {"total_cost": 0.0}])
def test_a_missing_or_zero_cost_is_not_flagged_as_unknown(cost):
    logger = Mock()
    with patch.object(token_count_helper, "logger", logger):
        assert known_total_cost(cost) == 0
    logger.warning.assert_not_called()


def test_a_known_price_is_kept():
    assert known_total_cost({"total_cost": 0.25}) == 0.25


def _runner():
    run = EvaluationRunner.__new__(EvaluationRunner)
    run.user_eval_metric = SimpleNamespace(
        id="metric-1",
        model="my-byok-model",
        config=None,
        template=SimpleNamespace(id="template-1"),
        organization=SimpleNamespace(id="org-1"),
    )
    run.organization_id = "org-1"
    run.eval_template = SimpleNamespace(eval_type="llm")
    run.source = "dataset"
    run.source_id = "dataset-1"
    run.replace_column_id = "column-1"
    return run


def test_a_dataset_cell_on_an_unpriced_model_sends_one_run_event():
    instance = SimpleNamespace(cost=dict(UNKNOWN), token_usage={})
    log = SimpleNamespace(log_id="log-1")
    logger = Mock()
    with (
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
        patch("model_hub.views.eval_runner.logger", logger),
    ):
        _runner()._emit_cell_usage(instance, log, SimpleNamespace(id="row-1"))
    emit.assert_called_once()
    event = emit.call_args.args[0]
    # A dataset cell counts runs; the per-run fee rides in its properties.
    assert event.amount == pytest.approx(PER_RUN_FEE * 100)
    assert "unit" not in event.properties
    assert "count_is_runs" not in event.properties
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(PER_RUN_FEE)
    failures = [
        c
        for c in logger.warning.call_args_list
        if c.args[0] == "eval_usage_emit_failed"
    ]
    assert failures == []


def test_a_tracer_eval_on_an_unpriced_model_sends_one_run_event():
    from tracer.utils import eval as tracer_eval

    result = SimpleNamespace(
        cost=dict(UNKNOWN), token_usage={}, model_used="my-byok-model", evaluator=None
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
                model="my-byok-model", eval_template=None
            ),
            ws_id=None,
            api_call_log_row=SimpleNamespace(log_id="log-1"),
            api_call_type="turing_large_evaluator",
        )
    emit.assert_called_once()
    assert emit.call_args.args[0].amount == pytest.approx(PER_RUN_FEE * 100)


def test_a_provider_cost_after_an_unknown_price_does_not_raise():
    from agentic_eval.core.llm import llm as llm_module

    llm = llm_module.LLM.__new__(llm_module.LLM)
    llm.model_name = "my-byok-model"
    llm.token_usage = {"prompt_tokens": 10, "completion_tokens": 5}
    llm.cost = dict(UNKNOWN)
    response = SimpleNamespace(_hidden_params={"response_cost": 0.01})
    with patch.object(
        llm_module,
        "calculate_total_cost",
        return_value={"total_cost": 0.0, "pricing_source": "default"},
    ):
        llm._record_call(response)
    # Once a call's price is unknown, the running cost stays unknown: a later
    # priced call cannot make a partial sum look complete. Billing charges the
    # per-run fee for an unknown cost (above).
    assert llm.cost["total_cost"] is None
    assert llm.cost["pricing_source"] == "unknown"
