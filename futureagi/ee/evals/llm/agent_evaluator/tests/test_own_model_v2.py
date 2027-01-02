"""A judge of the v2 loop on the organization's own model, with its own settings.

Every rule of ``test_own_model_transport`` holds on the v2 engines as well: its tests
run here once more on each of them. Below are the temperature, the output limit and
the reasoning effort of a judge, as they reach the provider in every request of a run.
"""

import json
from contextlib import nullcontext
from unittest.mock import patch

import pytest

from ai_tools.base import ToolContext
from ee.evals.llm.agent_evaluator.evaluator import (
    AgentEvaluator,
    ProviderRefusedGradingError,
)
from ee.evals.llm.agent_evaluator.tests.test_judge_v2 import (
    DECISIVE,
    GET_POLICY,
    READ_POLICY,
    TRACE_RUN,
)
from ee.evals.llm.agent_evaluator.tests.test_own_model_transport import *  # noqa: F403
from ee.evals.llm.agent_evaluator.tests.test_own_model_transport import (  # noqa: F401
    _clean_workspace_context,
    _operator_env,
    _save_model,
)
from ee.evals.llm.agent_evaluator.tests.test_second_look import (  # noqa: F401
    LOOK,
    answer_on,
    the_loop_that_looks_twice,
    verdict,
)
from ee.evals.llm.agent_evaluator.tests.v2_judge import (
    LEGACY,
    V2,
    judge,
    text_of,
)
from ee.falcon_ai.llm_client import FalconLLMClient
from ee.falcon_ai.tests.test_llm_client_tool_free_call import (  # noqa: F401
    ROUTES,
    provider,
)

pytestmark = pytest.mark.django_db

ENGINES = {"python_v2": V2, "omega": LOOK}
FIRST, OTHER = verdict("Pass", "First."), verdict("Fail", "Other.")


@pytest.fixture(autouse=True, params=ENGINES.values(), ids=ENGINES)
def engine(request):
    with patch(
        "model_hub.services.agent_engine_groups.engine_for_eval",
        return_value=request.param,
    ):
        yield request.param


# ── The settings of a judge ──

RATES = (3.0, 12.0)
AWS_KEYS = {
    "aws_access_key_id": "AKIAOWNMODEL",
    "aws_secret_access_key": "own-secret",
    "aws_region_name": "us-west-2",
}
MODELS = {
    "managed": "my-model",  # the gateway runs its own model for it
    "openai": "gpt-5.2",
    "vertex_ai": "gemini-3-pro-preview",
    "anthropic": "claude-opus-4-6",
    "bedrock": "us.anthropic.claude-opus-4-6-v1:0",
}
SETTINGS = {"temperature": 0.7, "max_tokens": 3_000, "reasoning_effort": "high"}
TOOL = {"tool": READ_POLICY}


@pytest.fixture
def judged(scope, allowed_address, provider):  # noqa: F405, F811
    """Runs one evaluation on a saved model, all the way to the bytes on the wire.
    Returns the stored result, the evaluator and the requests."""
    organization, workspace = scope
    saved = set()

    def run(route, replies, *, model=None, address=True, engine=None, **config):
        model = model or MODELS[route]
        if route != "managed" and model not in saved:
            saved.add(model)
            key = AWS_KEYS if route == "bedrock" else {"key": "own-key"}
            if address and route != "bedrock":
                key = {**key, "api_base": provider.url}
            _save_model(
                scope, model, "gemini" if route == "vertex_ai" else route, key, RATES
            )
        provider.bodies.clear()
        for one in replies:
            answer_on(provider, route, **one)
            if route != "managed":
                # Only our gateway reports a cost.
                status, headers, parts = provider.answers.pop()
                cost = b', "agentcc_metadata": {"cost": 0.25}'
                parts = [part.replace(cost, b"") for part in parts]
                provider.answers.append((status, headers, parts))
        evaluator = AgentEvaluator(
            rule_prompt=TRACE_RUN["rule_prompt"],
            data_injection=TRACE_RUN["data_injection"],
            model=model,
            output_type="Pass/Fail",
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            **config,
        )
        with (
            patch.object(
                AgentEvaluator,
                "_managed_ai_available",
                staticmethod(lambda: route == "managed"),
            ),
            patch.object(
                evaluator,
                "_build_tool_context",
                return_value=ToolContext.unauthenticated(),
            ),
            patch(
                "model_hub.services.agent_engine_groups.engine_for_eval",
                return_value=engine,
            )
            if engine
            else nullcontext(),
        ):
            result = evaluator.run(**TRACE_RUN["inputs"]).eval_results[0]
        return result, evaluator, [json.loads(body) for body in provider.bodies]

    return run


def settings_of(body):
    """What a request says about how the model shall answer."""
    names = ("temperature", "max_tokens", "max_completion_tokens", "reasoning_effort")
    said = {name: body[name] for name in names if name in body}
    effort = (body.get("output_config") or {}).get("effort")
    return {**said, "effort": effort} if effort else said


def every_request(judged, engine, route, **run):
    """The settings of a legacy run, and those of each request of a v2 run with
    everything a run can ask for: evidence, a verdict, its check, a repair."""
    _, _, bodies = judged(route, [TOOL, {"text": FIRST}], engine=LEGACY, **run)
    replies = [TOOL, {"text": "Hm."}, {"text": OTHER}]
    if engine.second_look:
        replies = [TOOL, {"text": FIRST}, {"text": OTHER}, *replies[1:]]
    result, evaluator, sent = judged(route, replies, **run)
    assert (result["data"]["result"], len(sent)) == ("Fail", len(replies))
    return settings_of(bodies[0]), list(map(settings_of, sent)), evaluator


@pytest.mark.parametrize("route", ROUTES)
def test_every_request_has_the_settings_that_a_legacy_run_sends(judged, engine, route):
    legacy, sent, evaluator = every_request(
        judged, engine, route, model_params=SETTINGS
    )

    assert "high" in legacy.values() and 3_000 in legacy.values()
    assert sent == [legacy] * len(sent)
    if route != "managed":
        # Each request reported 1,000 and 9 tokens. The rates are per million.
        cost = len(sent) * (1_000 * RATES[0] + 9 * RATES[1]) / 1_000_000
        assert evaluator.cost["total_cost"] == pytest.approx(cost)


@pytest.mark.parametrize(
    "route, model",
    [
        ("openai", "gpt-4o"),
        ("anthropic", "claude-haiku-4-5"),
        ("bedrock", "anthropic.claude-haiku-4-5"),
    ],
)
def test_a_model_without_a_reasoning_effort_gets_none(judged, engine, route, model):
    legacy, sent, _ = every_request(
        judged, engine, route, model=model, model_params=SETTINGS
    )

    assert not {"reasoning_effort", "effort"} & legacy.keys()
    assert sent == [legacy] * len(sent)


def test_openais_own_rules_for_tools_hold_in_every_request(
    judged,
    engine,
    provider,  # noqa: F811
    monkeypatch,
):
    """OpenAI takes tools for this model only with the effort "none"."""
    monkeypatch.setattr(
        FalconLLMClient, "_openai_chat_completions_url", lambda self: provider.url
    )
    legacy, sent, _ = every_request(
        judged, engine, "openai", model="gpt-5.6", address=False, reasoning_effort="low"
    )

    assert legacy["reasoning_effort"] == "none"
    assert sent == [legacy] * len(sent)


def test_a_model_that_openai_does_not_run_with_tools_is_refused_unsent(
    judged,
    provider,  # noqa: F811
):
    with pytest.raises(ProviderRefusedGradingError, match="Responses API"):
        judged("openai", [], model="gpt-6-astra", address=False)

    assert provider.bodies == []


def test_a_large_output_limit_takes_no_evidence_away(monkeypatch):
    """The limit is what a reply may have, not what it will have."""
    monkeypatch.setattr(
        AgentEvaluator, "_managed_ai_available", staticmethod(lambda: True)
    )
    long_rule = f"{TRACE_RUN['rule_prompt']} {'word ' * 38_000}"

    run = judge(
        [READ_POLICY, GET_POLICY, FIRST],
        engine=V2,
        **{**TRACE_RUN, "rule_prompt": long_rule},
        model="my-model",
        model_params={"max_tokens": 65_536},
    )

    assert (run.verdict, len(run.calls)) == ("Pass", 3)
    assert run.calls[-1].client.max_tokens == 65_536
    assert run.calls[-1].tool_choice is None
    read = [text_of(one) for one in run.calls[-1].messages if one["role"] == "tool"]
    assert [DECISIVE in result for result in read] == [True, True]
