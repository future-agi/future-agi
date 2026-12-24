"""The legacy error localizer keeps an unknown price unknown.

A model with no known price reports ``total_cost: None`` and
``pricing_source: "unknown"``. The legacy localizer added its picker cost and
its agent loop cost to one running number, turning an unknown into 0 first, so
the usage event it feeds could not say the price was a guess. It must carry the
unknown itself, in the same form as an LLM object's cost, and keep it in any
order of stages. A cost the gateway reported stays a known cost.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core_evals.fi_utils.token_count_helper import cost_is_unknown
from ee.evals.localizer.agentcc_transport import AgentCCTransport, GatewayConfig
from ee.evals.localizer.claude_harness import ClaudeAgentLocalizer
from ee.evals.localizer.error_localizer import ErrorLocalizer

pytestmark = pytest.mark.unit

UNKNOWN = {
    "total_cost": None,
    "prompt_cost": None,
    "completion_cost": None,
    "pricing_source": "unknown",
}
PRICING = "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost"
CLIENT = "ee.evals.llm.agent_evaluator.context.client.EvalLLMClient"


def _localizer(picker_cost=None, keys=("a", "b")):
    el = ErrorLocalizer(
        eval_name="test_eval",
        rule_prompt="Check the {{a}}",
        input=dict.fromkeys(keys, "x"),
        input_type=dict.fromkeys(keys, "text"),
        evaluation_result="Failed",
        evaluation_explanation="wrong answer",
        choices=[],
    )
    el._llm = MagicMock()
    el._llm.model_name = "test-model"
    el._llm._get_completion_content.return_value = (
        "<selected_input_key>a</selected_input_key>"
    )
    el._llm.cost = picker_cost if picker_cost is not None else {"total_cost": 0.0}
    return el


def _invoke_agent_loop(el, gateway_cost=0, pricing=None, pricing_error=None):
    """Run the agent loop stage with the gateway reporting ``gateway_cost`` and
    the token pricing returning ``pricing`` (or raising ``pricing_error``)."""
    with (
        patch("ee.evals.localizer.error_localizer.asyncio.run") as run,
        patch(CLIENT) as client_cls,
        patch(PRICING, return_value=pricing, side_effect=pricing_error),
    ):
        run.return_value = {"content": '{"entries": []}'}
        client_cls.return_value = MagicMock(_gateway_cost=gateway_cost)
        el._invoke_llm("text", "a", [], "rid")


def test_an_unknown_picker_price_makes_the_cost_unknown():
    el = _localizer(picker_cost=dict(UNKNOWN))
    el._select_target_input()
    assert cost_is_unknown(el.cost)


def test_an_unknown_token_price_makes_the_cost_unknown():
    el = _localizer()
    _invoke_agent_loop(el, pricing=dict(UNKNOWN))
    assert cost_is_unknown(el.cost)


def test_a_token_pricing_that_raises_makes_the_cost_unknown():
    el = _localizer()
    _invoke_agent_loop(el, pricing_error=RuntimeError("no price"))
    assert cost_is_unknown(el.cost)


def test_an_unknown_stage_followed_by_a_known_one_stays_unknown():
    el = _localizer(picker_cost=dict(UNKNOWN))
    el._select_target_input()
    _invoke_agent_loop(el, gateway_cost=0.005)
    assert cost_is_unknown(el.cost)


def test_a_known_stage_followed_by_an_unknown_one_is_unknown():
    el = _localizer(picker_cost={"total_cost": 0.003})
    el._select_target_input()
    _invoke_agent_loop(el, pricing=dict(UNKNOWN))
    assert cost_is_unknown(el.cost)


def test_a_gateway_cost_above_zero_stays_a_known_cost():
    el = _localizer(picker_cost={"total_cost": 0.003})
    el._select_target_input()
    _invoke_agent_loop(el, gateway_cost=0.005, pricing=dict(UNKNOWN))
    assert el.cost["total_cost"] == pytest.approx(0.008)
    assert not cost_is_unknown(el.cost)


def test_a_known_token_price_adds_to_the_cost():
    el = _localizer()
    _invoke_agent_loop(el, pricing={"total_cost": 0.002})
    assert el.cost["total_cost"] == pytest.approx(0.002)
    assert not cost_is_unknown(el.cost)


HELD = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
IN_2027 = datetime(2027, 1, 2, tzinfo=UTC)


@pytest.mark.parametrize("gateway_cost", [0, 3.0], ids=["tokens", "gateway"])
@pytest.mark.parametrize("held, expected", [(HELD, 1.5), (None, 3.0)])
def test_the_agent_loop_costs_what_the_held_prices_say(
    settings, monkeypatch, gateway_cost, held, expected
):
    """2M input tokens of gemini-3.7-flash after its price doubled, priced from
    the tokens or reported by the gateway at the new price."""
    from agentic_eval.core_evals.run_prompt import model_pricing

    settings.PLATFORM_AI_PRICES_AT = held
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: IN_2027)
    el = _localizer()
    el._llm.model_name = "vertex_ai/gemini-3.7-flash"
    with (
        patch("ee.evals.localizer.error_localizer.asyncio.run") as run,
        patch(CLIENT) as client_cls,
    ):
        run.return_value = {
            "content": '{"entries": []}',
            "input_tokens": 2_000_000,
            "output_tokens": 0,
        }
        client_cls.return_value = MagicMock(_gateway_cost=gateway_cost)
        el._invoke_llm("text", "a", [], "rid")
    assert el.cost["total_cost"] == pytest.approx(expected)


@pytest.mark.parametrize("pricing", [dict(UNKNOWN), {"total_cost": 0.004}])
def test_the_claude_agent_class_keeps_the_pricing_helpers_cost_as_it_is(
    monkeypatch, settings, pricing
):
    """Pin: this class sets its cost from the pricing helper in a ``finally``,
    so a missing total and the unknown source survive. It asks for the price
    PLATFORM_AI_PRICES_AT holds."""
    from agentic_eval.core_evals.run_prompt import model_pricing

    settings.PLATFORM_AI_PRICES_AT = HELD
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: IN_2027)
    priced_at = []

    def price(model, usage, at=None):
        priced_at.append(at)
        return dict(pricing)

    claude_agent_sdk = pytest.importorskip("claude_agent_sdk")

    class Client:
        def __init__(self, options):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def query(self, prompt):
            pass

        async def receive_response(self):
            return
            yield

    @asynccontextmanager
    async def no_network(self):
        yield self

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)
    monkeypatch.setattr(claude_agent_sdk, "ResultMessage", SimpleNamespace)
    monkeypatch.setattr(AgentCCTransport, "serve", no_network)
    monkeypatch.setattr(PRICING, price)
    el = ClaudeAgentLocalizer(
        eval_name="Accuracy",
        rule_prompt="The response {{output}} must be right.",
        input={"output": "It was delivered."},
        input_type={"output": "text"},
        evaluation_result="Failed",
        evaluation_explanation="wrong",
        choices=[],
    )
    with pytest.raises(RuntimeError):
        asyncio.run(
            el._run(GatewayConfig("http://unused.invalid", "fake", timeout=0.05))
        )
    assert el.cost["total_cost"] == pricing["total_cost"]
    assert cost_is_unknown(el.cost) is cost_is_unknown(pricing)
    assert priced_at == [HELD]
