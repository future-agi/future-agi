"""evaluate_with_agent charges AI credits for its managed-model calls.

The real scout and orchestrator run against a stubbed managed gateway that
answers each call with a reply and its token counts. Billing's credit check,
its conversion to credits, the model prices and the usage emitter are
stubbed, so each test reads the one event the tool emits.
"""

import json
import sys
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import call, patch

import pytest

from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_trace

pytestmark = pytest.mark.requires_ee

_TOOL = "ai_tools.tools.evaluations.evaluate_with_agent"
_CRITERIA = "Is the answer helpful?"
_EMPTY_RESOURCES = {"knowledge_bases": [], "feedback_count": 0, "mcp_tools": []}

# USD per million tokens, (prompt, completion), by model.
_PRICES = {
    "turing_flash": (1.0, 2.0),
    "turing_small": (10.0, 20.0),
    "turing_large": (100.0, 200.0),
}
# The stubbed conversion: one credit per cent.
_CREDITS_PER_USD = 100.0

_SCOUT_BRIEF = json.dumps(
    {
        "complexity": "simple",
        "recommended_model": "small",
        "criteria_needs_formalization": True,
        "data_plan": {"sufficient": True},
        "resource_plan": {"use_kb": False},
        "reasoning": "Short answer.",
    }
)
_SUBMIT = {"result": "Passed", "confidence": 0.9, "explanation": "Helpful."}


def _tool_call(tool, params):
    call = json.dumps({"tool": tool, "params": params})
    return f"<tool_call>\n{call}\n</tool_call>"


def _reply(content, prompt_tokens=0, completion_tokens=0):
    response = {"choices": [{"message": {"content": content}}]}
    if prompt_tokens or completion_tokens:
        response["usage"] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
    return response


def _price(model, token_usage, *, at=None):
    prompt_price, completion_price = _PRICES[model]
    total = (
        token_usage["prompt_tokens"] * prompt_price
        + token_usage["completion_tokens"] * completion_price
    ) / 1_000_000
    return {"total_cost": total, "pricing_source": "available_models"}


@pytest.fixture(autouse=True)
def allow_agentic_eval_feature():
    with patch("tfc.ee_gating.check_ee_feature", return_value=None):
        yield


@pytest.fixture(autouse=True)
def resources():
    """The resource lookup and input summary make no model calls."""
    with (
        patch(
            "ee.agenthub.eval_orchestrator.utils.gather_available_resources",
            return_value=_EMPTY_RESOURCES,
        ),
        patch(
            "ee.agenthub.eval_orchestrator.utils.build_input_summary",
            return_value="TRACE: Hello -> World",
        ),
    ):
        yield


@pytest.fixture
def gateway():
    """Every managed-model call: the model it asked for, and a scripted reply."""
    replies = []
    models = []

    def answer(client, payload):
        models.append(payload["model"])
        return replies.pop(0)

    with patch(
        "ee.turing.client.TuringClient._call_managed_gateway",
        autospec=True,
        side_effect=answer,
    ):
        yield SimpleNamespace(replies=replies, models=models)


@pytest.fixture
def single_turn_trace(tool_context, gateway):
    gateway.replies.extend(
        [
            _reply(_SCOUT_BRIEF, 100, 10),
            _reply(_tool_call("submit_result", _SUBMIT), 1_000, 50),
        ]
    )
    return make_trace(tool_context)


@pytest.fixture
def billing():
    allowed = SimpleNamespace(allowed=True, dimension="ai_credits")
    config = SimpleNamespace(
        calculate_ai_credits=lambda usd: usd * _CREDITS_PER_USD if usd > 0 else 1.0
    )
    with (
        patch(
            "ee.usage.services.metering.check_usage", return_value=allowed
        ) as check_usage,
        patch(
            "ee.usage.services.budgets.pause_budget_refusal", return_value=None
        ) as pause_budget,
        patch("ee.usage.services.config.BillingConfig.get", return_value=config),
        patch(
            "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
            side_effect=_price,
        ) as price,
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        yield SimpleNamespace(
            check_usage=check_usage, pause_budget=pause_budget, price=price, emit=emit
        )


def _evaluate(trace, context):
    return run_tool(
        "evaluate_with_agent",
        {"source_id": str(trace.id), "input_scope": "trace", "criteria": _CRITERIA},
        context,
    )


def _priced_tokens(price_mock):
    """Tokens priced, summed by model."""
    totals = defaultdict(lambda: [0, 0])
    for recorded_call in price_mock.call_args_list:
        model, token_usage = recorded_call.args
        totals[model][0] += token_usage["prompt_tokens"]
        totals[model][1] += token_usage["completion_tokens"]
    return {model: tuple(tokens) for model, tokens in totals.items()}


def _cost(tokens_by_model):
    return sum(
        _price(model, {"prompt_tokens": p, "completion_tokens": c})["total_cost"]
        for model, (p, c) in tokens_by_model.items()
    )


def _the_event(emit):
    assert emit.call_count == 1, emit.call_args_list
    return emit.call_args.args[0]


class TestCharge:
    @pytest.fixture(autouse=True)
    def fixed_estimate(self):
        # Observe only pricing for the charge. TestCreditCheck uses the real estimate.
        with patch(f"{_TOOL}._estimated_run_cost_usd", return_value=0.5):
            yield

    def test_every_model_call_is_charged_once_at_its_model_price(
        self, tool_context, gateway, billing
    ):
        trace = make_trace(tool_context)
        gateway.replies.extend(
            [
                _reply(_SCOUT_BRIEF, 100, 10),
                _reply(
                    _tool_call(
                        "formalize_criteria",
                        {"raw_criteria": _CRITERIA, "data_summary": "Hello"},
                    ),
                    1_000,
                    50,
                ),
                _reply(
                    json.dumps(
                        {
                            "formalized_criteria": _CRITERIA,
                            "choices": ["Passed", "Failed"],
                            "response_format": "boolean",
                            "reasoning": "Clear.",
                        }
                    ),
                    200,
                    20,
                ),
                _reply(
                    _tool_call(
                        "run_eval",
                        {
                            "criteria": _CRITERIA,
                            "data": "Hello -> World",
                            "choices": ["Passed", "Failed"],
                            "model": "large",
                        },
                    ),
                    1_500,
                    60,
                ),
                _reply(json.dumps(_SUBMIT), 300, 30),
                _reply(_tool_call("submit_result", _SUBMIT), 2_000, 70),
            ]
        )

        result = _evaluate(trace, tool_context)

        assert not result.is_error, result.content
        assert gateway.models == [
            "turing_flash",
            "turing_small",
            "turing_flash",
            "turing_small",
            "turing_large",
            "turing_small",
        ]
        # Each call's own tokens, once: not the orchestrator's running total
        # added again on every turn (8,000 prompt tokens for those three).
        expected = {
            "turing_flash": (100 + 200, 10 + 20),
            "turing_small": (1_000 + 1_500 + 2_000, 50 + 60 + 70),
            "turing_large": (300, 30),
        }
        assert _priced_tokens(billing.price) == expected

        event = _the_event(billing.emit)
        assert event.org_id == str(tool_context.organization.id)
        assert event.event_type == "falcon_ai_chat"
        assert event.amount == pytest.approx(_cost(expected) * _CREDITS_PER_USD)
        assert event.properties["prompt_tokens"] == 5_100
        assert event.properties["completion_tokens"] == 240
        assert event.properties["source_id"] == str(trace.id)
        billing.check_usage.assert_called_once()
        assert billing.check_usage.call_args.args[0] == str(
            tool_context.organization.id
        )

    def test_a_run_that_fails_after_model_calls_is_still_charged(
        self, tool_context, gateway, billing, single_turn_trace
    ):
        with patch(
            "ee.agenthub.eval_orchestrator.orchestrator.EvalOrchestrator"
            "._build_final_result",
            side_effect=RuntimeError("result could not be built"),
        ):
            result = _evaluate(single_turn_trace, tool_context)

        assert result.is_error
        assert gateway.models == ["turing_flash", "turing_small"]
        expected = {"turing_flash": (100, 10), "turing_small": (1_000, 50)}
        assert _priced_tokens(billing.price) == expected
        event = _the_event(billing.emit)
        assert event.amount == pytest.approx(_cost(expected) * _CREDITS_PER_USD)

    def test_calls_without_token_counts_are_not_charged(
        self, tool_context, gateway, billing
    ):
        """Billing turns a zero cost into one credit, so nothing is emitted."""
        trace = make_trace(tool_context)
        gateway.replies.extend(
            [
                _reply(_SCOUT_BRIEF),
                _reply(_tool_call("submit_result", _SUBMIT)),
            ]
        )

        result = _evaluate(trace, tool_context)

        assert not result.is_error, result.content
        assert len(gateway.models) == 2
        billing.emit.assert_not_called()

    def test_orchestrator_turns_with_and_without_reported_totals(
        self, tool_context, gateway, billing
    ):
        trace = make_trace(tool_context)
        target = {
            "target_type": "trace",
            "target_id": str(trace.id),
            "depth": "overview",
        }
        submit = _reply(_tool_call("submit_result", _SUBMIT), 20, 4)
        del submit["usage"]["total_tokens"]
        gateway.replies.extend(
            [
                _reply(_SCOUT_BRIEF),
                _reply(_tool_call("inspect_data", target), 10, 2),
                submit,
            ]
        )

        result = _evaluate(trace, tool_context)

        assert not result.is_error, result.content
        assert _the_event(billing.emit).properties["total_tokens"] == 36
        assert _priced_tokens(billing.price) == {"turing_small": (30, 6)}

    def test_total_only_usage_emits_the_minimum_without_inventing_a_split(
        self, tool_context, gateway, billing
    ):
        trace = make_trace(tool_context)
        judge_args = {"criteria": _CRITERIA, "data": "Hello", "choices": ["Passed"]}
        gateway.replies.extend(
            [
                _reply(_SCOUT_BRIEF),
                _reply(_tool_call("run_eval", judge_args)),
                {**_reply(json.dumps(_SUBMIT)), "usage": {"total_tokens": 37}},
                _reply(_tool_call("submit_result", _SUBMIT)),
            ]
        )

        result = _evaluate(trace, tool_context)

        assert not result.is_error, result.content
        event = _the_event(billing.emit)
        assert event.properties["total_tokens"] == 37
        assert event.properties["prompt_tokens"] == 0
        assert event.properties["completion_tokens"] == 0
        assert event.amount == 1.0

    def test_reported_tokens_at_zero_cost_emit_the_minimum(
        self, tool_context, billing, single_turn_trace
    ):
        billing.price.side_effect = None
        billing.price.return_value = {"total_cost": 0}

        result = _evaluate(single_turn_trace, tool_context)

        assert not result.is_error, result.content
        event = _the_event(billing.emit)
        assert event.properties["total_tokens"] == 1_160
        assert event.amount == 1.0

    @pytest.mark.parametrize("failing_step", ["price", "emit"])
    def test_metering_failure_preserves_result_and_logs(
        self, tool_context, billing, single_turn_trace, failing_step
    ):
        getattr(billing, failing_step).side_effect = RuntimeError("metering is down")
        with patch(f"{_TOOL}.logger") as log:
            result = _evaluate(single_turn_trace, tool_context)

        assert not result.is_error, result.content
        assert result.data["result"] == _SUBMIT["result"]
        log.exception.assert_called_once_with(
            "evaluate_with_agent_usage_emit_failed",
            org_id=str(tool_context.organization.id),
        )


def test_missing_billing_warns_for_check_and_charge(
    monkeypatch, tool_context, billing, single_turn_trace
):
    monkeypatch.setitem(sys.modules, "ee.usage.schemas.event_types", None)
    with patch(f"{_TOOL}.logger") as log:
        result = _evaluate(single_turn_trace, tool_context)

    assert not result.is_error, result.content
    assert result.data["result"] == _SUBMIT["result"]
    org_id = str(tool_context.organization.id)
    assert log.warning.call_args_list == [
        call("evaluate_with_agent_billing_unavailable", org_id=org_id, phase="check"),
        call("evaluate_with_agent_billing_unavailable", org_id=org_id, phase="charge"),
    ]
    billing.check_usage.assert_not_called()
    billing.emit.assert_not_called()


class TestCreditCheck:
    def test_insufficient_credits_refuse_before_any_model_call(
        self, tool_context, gateway, billing
    ):
        trace = make_trace(tool_context)
        allowed = billing.check_usage.return_value

        def check(org_id, event_type, amount=1):
            # Enough for the default per-call check, not the estimated run.
            if amount <= 2:
                return allowed
            return SimpleNamespace(
                allowed=False,
                dimension="ai_credits",
                reason="Free tier AI credits limit reached",
                error_code="FREE_TIER_LIMIT",
            )

        billing.check_usage.side_effect = check

        result = _evaluate(trace, tool_context)

        assert result.is_error
        assert result.error_code == "FREE_TIER_LIMIT"
        assert "Free tier AI credits limit reached" in result.content
        assert gateway.models == []
        billing.emit.assert_not_called()

    def test_pause_budget_checks_the_same_full_run_as_the_credit_cap(
        self, tool_context, gateway, billing
    ):
        trace = make_trace(tool_context)
        billing.pause_budget.return_value = SimpleNamespace(
            allowed=False, error_code="BUDGET_LIMIT", reason="Over budget"
        )

        result = _evaluate(trace, tool_context)

        # Independent of the estimator: scout, formalization on every turn,
        # all regular and forced turns, and all judges on the large model.
        amount = _CREDITS_PER_USD * _cost(
            {
                "turing_flash": (4_000 + 17 * 8_000, 2_000 + 17 * 2_000),
                "turing_small": (17 * 16_000, 17 * 16_000),
                "turing_large": (3 * 16_000, 3 * 4_000),
            }
        )
        org_id = str(tool_context.organization.id)
        billing.check_usage.assert_called_once_with(
            org_id, "falcon_ai_chat", amount=pytest.approx(amount)
        )
        billing.pause_budget.assert_called_once_with(
            org_id, "ai_credits", pytest.approx(amount)
        )
        assert result.is_error
        assert result.error_code == "BUDGET_LIMIT"
        assert "Over budget" in result.content
        assert gateway.models == []
        billing.emit.assert_not_called()

    @pytest.mark.parametrize(
        ("old_plan", "markup"),
        [(True, 1.2), (False, 1.0)],
        ids=["old-plan", "new-plan"],
    )
    def test_the_check_counts_what_the_plan_is_billed(
        self, monkeypatch, tool_context, billing, single_turn_trace, old_plan, markup
    ):
        # A plan sold before Pricing V2 pays 20% on top of model cost, which only
        # the usage consumer adds: the check includes it, the event stays at cost.
        consumer = pytest.importorskip("ee.cloud.billing.consumer")
        monkeypatch.setattr(consumer, "_org_uses_v2_first", lambda *_: not old_plan)

        with patch(f"{_TOOL}._estimated_run_cost_usd", return_value=0.5):
            result = _evaluate(single_turn_trace, tool_context)

        assert not result.is_error, result.content
        org_id = str(tool_context.organization.id)
        checked = pytest.approx(0.5 * _CREDITS_PER_USD * markup)
        billing.check_usage.assert_called_once_with(
            org_id, "falcon_ai_chat", amount=checked
        )
        billing.pause_budget.assert_called_once_with(org_id, "ai_credits", checked)
        event = _the_event(billing.emit)
        cost_usd = float(event.properties["raw_cost_usd"])
        assert event.amount == pytest.approx(cost_usd * _CREDITS_PER_USD)
        if old_plan:
            booked = consumer._legacy_plan_credits(
                event.amount, event.event_type, event.properties
            )
            assert booked == pytest.approx(event.amount * markup)

    def test_an_unanswered_check_refuses_before_any_model_call(
        self, tool_context, gateway, billing
    ):
        trace = make_trace(tool_context)
        billing.check_usage.side_effect = ConnectionError("billing is down")

        result = _evaluate(trace, tool_context)

        assert result.is_error
        assert result.error_code == "USAGE_CHECK_UNAVAILABLE"
        assert "billing is down" not in result.content
        assert gateway.models == []
        billing.emit.assert_not_called()
