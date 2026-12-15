import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agentic_eval.core.llm.llm import LLM
from ee.agenthub.synthetic_data_agent.synthetic_data_agent import SyntheticDataAgent


@pytest.mark.parametrize(
    "contents", [[], [None]], ids=["transport-retry", "json-repair"]
)
def test_empty_generation_can_recover(contents, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")

    def reply(texts):
        choices = [SimpleNamespace(message=SimpleNamespace(content=t)) for t in texts]
        return SimpleNamespace(choices=choices)

    with (
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_requires_managed_transport", return_value=False),
        patch.object(LLM, "_try_gateway_completion_async", return_value=None),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion", new_callable=AsyncMock
        ) as create,
        patch(f"{SyntheticDataAgent.__module__}.EmbeddingManager"),
        patch(f"{SyntheticDataAgent.__module__}.SyntheticTaskManager"),
        patch.object(SyntheticDataAgent, "should_continue_async", return_value=True),
    ):
        create.side_effect = [reply(contents), reply(['{"1":{"answer":"North"}}'])]
        agent = SyntheticDataAgent(
            provider="openai", model_name="gpt-4o", api_key="test-only-key"
        )
        params = {"requirements": "", "schema": {"answer": "string"}, "constraints": []}
        result = asyncio.run(agent._generate_data_for_plan_async({}, params, 1))

    assert result == {"1": {"answer": "North"}}
    assert create.await_count == 2
    first, second = [call.kwargs["messages"] for call in create.await_args_list]
    if contents:
        assert "JSON repair agent" in second[0]["content"][0]["text"]
    else:
        assert second == first
