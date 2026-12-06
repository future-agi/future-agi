from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core.llm.completion_result import EmptyCompletionError
from agentic_eval.core.llm.llm import LLM
from ee.agenthub.deterministic_agent.deterministic_agent import DeterministicAgent


PAYLOAD = {
    "inputs": ["yes"],
    "input_type": ["text"],
    "choices": ["yes", "no"],
    "rule_prompt": "Is the answer affirmative?",
}


def _reply(content):
    choice = SimpleNamespace(message=SimpleNamespace(content=content))
    return SimpleNamespace(choices=[choice])


@pytest.fixture
def agent_transport():
    with (
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_requires_managed_transport", return_value=False),
        patch.object(LLM, "_try_gateway_completion", return_value=None),
        patch.object(LLM, "_handle_final_fallback") as fallback,
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch("agentic_eval.core.llm.llm.litellm.completion") as transport,
    ):
        yield DeterministicAgent(), transport
        fallback.assert_not_called()


def test_empty_validation_retries_same_judge_and_parses_verdict(agent_transport):
    agent, transport = agent_transport
    call_llm = agent._call_llm

    # Only the two validation attempts need to reach the transport in this case.
    def call_stage(*, stage, **kwargs):
        if stage == "planning":
            return "Check for an affirmative answer."
        if stage == "analysis":
            return "Category: yes"
        return call_llm(stage=stage, **kwargs)

    transport.side_effect = [
        _reply(None),
        _reply('{"choices": ["yes"], "explanation": "Affirmative."}'),
    ]
    with patch.object(agent, "_call_llm", side_effect=call_stage):
        assert agent.evaluate(PAYLOAD) == {
            "choices": ["yes"],
            "explanation": "Affirmative.",
        }

    first, retry = transport.call_args_list
    assert first.kwargs["model"] == retry.kwargs["model"] == agent.llm.model_name
    assert first.kwargs["messages"] == retry.kwargs["messages"]


def test_empty_planning_reply_fails_without_later_stages(agent_transport):
    agent, transport = agent_transport
    transport.return_value = SimpleNamespace(choices=[])
    with pytest.raises(EmptyCompletionError, match="^Empty response from model$"):
        agent.evaluate(PAYLOAD)

    # Planning raises on its first empty reply; no stage sees empty text.
    models = [call.kwargs["model"] for call in transport.call_args_list]
    assert models == [agent.llm.model_name]


def test_empty_analysis_reply_fails_before_validation(agent_transport):
    agent, transport = agent_transport
    call_llm = agent._call_llm
    stages = []

    def call_stage(*, stage, **kwargs):
        stages.append(stage)
        if stage == "planning":
            return "Check for an affirmative answer."
        return call_llm(stage=stage, **kwargs)

    transport.return_value = SimpleNamespace(choices=[])
    with patch.object(agent, "_call_llm", side_effect=call_stage):
        with pytest.raises(EmptyCompletionError):
            agent.evaluate(PAYLOAD)

    assert stages == ["planning", "analysis"]
    assert transport.call_count == 1


def test_validation_empty_on_every_retry_fails(agent_transport):
    agent, transport = agent_transport
    call_llm = agent._call_llm

    def call_stage(*, stage, **kwargs):
        if stage == "planning":
            return "Check for an affirmative answer."
        if stage == "analysis":
            return "Category: yes"
        return call_llm(stage=stage, **kwargs)

    transport.return_value = SimpleNamespace(choices=[])
    with patch.object(agent, "_call_llm", side_effect=call_stage):
        with pytest.raises(EmptyCompletionError):
            agent.evaluate(PAYLOAD)

    # The first validation call plus each retry, all on the same judge.
    models = [call.kwargs["model"] for call in transport.call_args_list]
    assert models == [agent.llm.model_name] * (1 + agent.EMPTY_RESPONSE_RETRIES)
