"""One rule decides whether a usage event is flagged as an unknown price.

The flag (``pricing_source: "unknown"``) says the price list lacks the model
whose cost the event's amount came from. A cost nobody collected (``{}``, or
no total and no source) is not that. Two senders used to look the model's
price up again when the cost named no source and flagged on the result; they
now flag on the cost the amount came from, except for a composite child that
reports no amount but did use tokens, where the sender prices the tokens
itself and so its own lookup is the cost the amount came from.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

pytest.importorskip("ee.usage.services.emitter")

# Break the tracer.utils.eval <-> model_hub.tasks import cycle.
import model_hub.tasks  # noqa: E402,F401
from model_hub.models.choices import OwnerChoices  # noqa: E402
from model_hub.models.evals_metric import EvalTemplate  # noqa: E402
from model_hub.tests.test_unknown_model_cost_billing import (  # noqa: E402
    PER_RUN_FEE,
    UNKNOWN,
    _runner,
)

pytestmark = pytest.mark.requires_ee

UNPRICED_MODEL = "my-byok-model"
TOKENS = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
NOT_COLLECTED = {"total_cost": None, "pricing_source": "not_collected"}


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
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(PER_RUN_FEE)


def test_a_cell_with_an_unknown_cost_is_flagged_and_bills_the_fee_alone():
    event = _cell_event(dict(UNKNOWN))
    assert event.properties["pricing_source"] == "unknown"
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(PER_RUN_FEE)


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

    def run(*, source, cost, token_usage):
        captured = []

        class FakeEvalInstance:
            _effective_model = UNPRICED_MODEL

            def run(self, **_kwargs):
                return SimpleNamespace(
                    eval_results=[
                        {
                            "data": {"input": "hello"},
                            "failure": None,
                            "reason": "ok",
                            "runtime": 0.01,
                            "model": UNPRICED_MODEL,
                            "metrics": None,
                            "metadata": {},
                        }
                    ]
                )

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
            model=UNPRICED_MODEL,
            workspace=workspace,
            source=source,
        )
        assert len(captured) == 1
        return captured[0]

    return run


@pytest.mark.parametrize("cost", [{}, {"total_cost": None}], ids=["empty", "no-total"])
def test_a_plain_eval_whose_cost_nobody_collected_is_not_flagged_unknown(
    run_event, cost
):
    event = run_event(source="dataset", cost=dict(cost), token_usage=TOKENS)
    assert "pricing_source" not in event.properties
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(PER_RUN_FEE)


def test_a_plain_eval_with_an_unknown_cost_is_still_flagged(run_event):
    event = run_event(source="dataset", cost=dict(UNKNOWN), token_usage=TOKENS)
    assert event.properties["pricing_source"] == "unknown"


def test_a_composite_child_with_a_zero_cost_and_tokens_on_an_unpriced_model_is_flagged(
    run_event,
):
    """The sender prices the tokens itself here and finds no price: a real
    unknown price. The amount is the per-run fee alone, as before."""
    event = run_event(
        source="composite_eval", cost={"total_cost": 0}, token_usage=TOKENS
    )
    assert event.properties["pricing_source"] == "unknown"
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(PER_RUN_FEE)


def test_a_composite_child_with_no_cost_and_tokens_on_an_unpriced_model_is_flagged(
    run_event,
):
    event = run_event(source="composite_eval", cost={}, token_usage=TOKENS)
    assert event.properties["pricing_source"] == "unknown"
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(PER_RUN_FEE)


def test_a_composite_child_with_no_cost_and_no_tokens_is_not_flagged(run_event):
    event = run_event(source="composite_eval", cost={}, token_usage={})
    assert "pricing_source" not in event.properties
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(PER_RUN_FEE)


def test_a_composite_child_with_an_unknown_cost_and_no_tokens_is_still_flagged(
    run_event,
):
    event = run_event(source="composite_eval", cost=dict(UNKNOWN), token_usage={})
    assert event.properties["pricing_source"] == "unknown"
