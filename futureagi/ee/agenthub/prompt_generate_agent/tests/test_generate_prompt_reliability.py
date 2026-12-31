"""Tests for prompt generation planning brevity and non-streaming fallback."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from agentic_eval.core.llm.llm import LLM
from ee.agenthub.prompt_generate_agent import prompt_generate
from ee.agenthub.prompt_generate_agent.prompt_generate import PromptGenerator
from ee.agenthub.prompt_generate_agent.prompts import ANALYSIS_AND_PLANNING_PROMPT
from model_hub.utils.direct_prompt_settlement import PROVIDER_REFUSED_MESSAGE
from model_hub.utils.prompt_generate_llm import (
    MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE,
    PromptGenerateCredentialsError,
)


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
    llm._record_call = lambda _resp, *_args, **_kw: None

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


_STAGES = pytest.mark.parametrize(
    ("stage", "arguments"),
    [
        ("_get_analysis_async", {}),
        ("_get_analysis_and_planning_async", {}),
        ("_generate_prompt_content_async", {"analysis": "plan"}),
    ],
)


def _failing_generator(error):
    generator = PromptGenerator.__new__(PromptGenerator)
    generator.llm = SimpleNamespace(
        _get_completion_content_async=AsyncMock(side_effect=error)
    )
    return generator


@_STAGES
@pytest.mark.parametrize(
    "error",
    [
        ProviderRequestRefusalError("refused", status_code=400),
        PromptGenerateCredentialsError("no key"),
        asyncio.CancelledError(),
    ],
    ids=["refused", "no-credentials", "cancelled"],
)
@pytest.mark.asyncio
async def test_a_stage_raises_a_failure_that_has_a_reason(stage, arguments, error):
    generator = _failing_generator(error)

    with pytest.raises(type(error)):
        await getattr(generator, stage)(
            description="Summarize tickets", ws_manager=AsyncMock(), **arguments
        )


@_STAGES
@pytest.mark.asyncio
async def test_a_stage_stays_empty_on_any_other_failure(stage, arguments):
    generator = _failing_generator(RuntimeError("connection reset"))

    result = await getattr(generator, stage)(
        description="Summarize tickets", ws_manager=AsyncMock(), **arguments
    )

    assert result == ""


_SHOWN_REASONS = pytest.mark.parametrize(
    ("error", "shown"),
    [
        (
            ProviderRequestRefusalError(
                "not allowed for arn:aws:bedrock:us-east-1:123456789012:"
                "inference-profile/test at https://internal.example/v1",
                status_code=400,
            ),
            PROVIDER_REFUSED_MESSAGE,
        ),
        (
            PromptGenerateCredentialsError(MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE),
            MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE,
        ),
    ],
    ids=["refused", "no-credentials"],
)


@_SHOWN_REASONS
@pytest.mark.parametrize("kind", ["generate", "improve"])
@pytest.mark.asyncio
async def test_a_run_without_a_direct_job_sends_only_a_safe_reason(kind, error, shown):
    generator = _failing_generator(error)
    manager = AsyncMock(direct_job=None)
    if kind == "generate":
        ids = {"generation_id": "run-1"}
        run = generator._generate_prompt_async(
            description="Summarize tickets", ws_manager=manager, **ids
        )
    else:
        ids = {"improve_id": "run-1"}
        run = generator._improve_prompt_async(
            original_prompt="Summarize tickets", ws_manager=manager, **ids
        )

    with pytest.raises(type(error)):
        await run

    send = getattr(manager, f"send_{kind}_prompt_error_message")
    send.assert_awaited_once_with(**ids, error=shown)


@_SHOWN_REASONS
@pytest.mark.parametrize("kind", ["generate", "improve"])
def test_a_background_run_sends_only_a_safe_reason(monkeypatch, kind, error, shown):
    generator = PromptGenerator.__new__(PromptGenerator)
    generator.organization_id = "org-1"
    generator._get_analysis_and_planning = Mock(side_effect=error)
    generator._understand_intention = Mock(side_effect=error)
    sent = Mock()
    monkeypatch.setattr(prompt_generate, "call_websocket", sent)

    if kind == "generate":
        generator.generate_prompt(
            {"description": "Summarize tickets", "generation_id": "run-1"}, None
        )
    else:
        generator._improve_prompt(
            original_prompt="Summarize tickets",
            improve_id="run-1",
            organization_id="org-1",
        )

    message = sent.call_args.kwargs["message"]
    assert (message["status"], message["error"]) == ("error", shown)
