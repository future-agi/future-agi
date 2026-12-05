"""evaluate_with_agent charges AI credits for its managed-model calls.

The real scout and orchestrator run against a stubbed managed gateway that
answers each call with a reply and its token counts. Billing's credit check,
its conversion to credits, the model prices and the usage emitter are
stubbed, so each test reads the one event the tool emits.
"""

import json
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_trace

pytestmark = pytest.mark.requires_ee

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


def _price(model, token_usage):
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
def billing():
    allowed = SimpleNamespace(allowed=True, reason="", error_code="")
    config = SimpleNamespace(calculate_ai_credits=lambda usd: usd * _CREDITS_PER_USD)
    with (
        patch(
            "ee.usage.services.metering.check_usage", return_value=allowed
        ) as check_usage,
        patch("ee.usage.services.config.BillingConfig.get", return_value=config),
        patch(
            "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
            side_effect=_price,
        ) as price,
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        yield SimpleNamespace(check_usage=check_usage, price=price, emit=emit)


def _evaluate(trace, context):
    return run_tool(
        "evaluate_with_agent",
        {"source_id": str(trace.id), "input_scope": "trace", "criteria": _CRITERIA},
        context,
    )


def _priced_tokens(price_mock):
    """Tokens priced, summed by model."""
    totals = defaultdict(lambda: [0, 0])
    for call in price_mock.call_args_list:
        model, token_usage = call.args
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
        self, tool_context, gateway, billing
    ):
        trace = make_trace(tool_context)
        gateway.replies.extend(
            [
                _reply(_SCOUT_BRIEF, 100, 10),
                _reply(_tool_call("submit_result", _SUBMIT), 1_000, 50),
            ]
        )

        with patch(
            "ee.agenthub.eval_orchestrator.orchestrator.EvalOrchestrator"
            "._build_final_result",
            side_effect=RuntimeError("result could not be built"),
        ):
            result = _evaluate(trace, tool_context)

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


class TestCreditCheck:
    def test_no_credits_left_refuses_before_any_model_call(
        self, tool_context, gateway, billing
    ):
        trace = make_trace(tool_context)
        billing.check_usage.return_value = SimpleNamespace(
            allowed=False,
            reason="Free tier AI credits limit reached",
            error_code="FREE_TIER_LIMIT",
        )

        result = _evaluate(trace, tool_context)

        assert result.is_error
        assert result.error_code == "FREE_TIER_LIMIT"
        assert "Free tier AI credits limit reached" in result.content
        assert gateway.models == []
        billing.emit.assert_not_called()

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
