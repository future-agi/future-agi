"""Tests for prompt generation planning brevity and non-streaming fallback."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agentic_eval.core.llm.llm import LLM
from ee.agenthub.prompt_generate_agent.prompts import ANALYSIS_AND_PLANNING_PROMPT


def test_analysis_and_planning_prompt_is_concise_and_renders_description():
    rendered = ANALYSIS_AND_PLANNING_PROMPT.format(
        description="Summarize customer tickets"
    )
    assert "Summarize customer tickets" in rendered
    assert "{{VARIABLE_NAME}}" in rendered
    assert len(ANALYSIS_AND_PLANNING_PROMPT) < 900


@pytest.mark.asyncio
async def test_final_fallback_async_strips_streaming_options():
    llm = LLM.__new__(LLM)
    llm.provider = "anthropic"
    llm.model_name = "claude-sonnet"
    llm.is_judge = False
    llm._refuse_fallback_on_managed_route = lambda: None
    llm._validate_judge_choice = lambda _resp: None
    llm._update_token_usage = lambda _resp: None
    llm._update_cost = lambda _resp, **_kw: None

    fake_resp = SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="Fallback prompt text"))
        ]
    )
    acompletion = AsyncMock(return_value=fake_resp)

    with patch(
        "agentic_eval.core.llm.llm.litellm.acompletion",
        acompletion,
    ):
        result = await llm._handle_final_fallback_async(
            [{"role": "user", "content": "Generate a prompt"}],
            {
                "model": "claude-sonnet",
                "messages": [{"role": "user", "content": "Generate a prompt"}],
                "stream": True,
                "stream_options": {"include_usage": True},
                "max_tokens": 512,
            },
        )

    assert result == "Fallback prompt text"
    acompletion.assert_awaited_once()
    call_kwargs = acompletion.await_args.kwargs
    assert "stream" not in call_kwargs
    assert "stream_options" not in call_kwargs
