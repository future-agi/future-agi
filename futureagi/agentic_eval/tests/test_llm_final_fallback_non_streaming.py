"""Unit tests ensuring LLM final fallbacks strip streaming payload keys."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from agentic_eval.core.llm.llm import LLM


def _make_llm():
    llm = LLM.__new__(LLM)
    llm.provider = "openai"
    llm._refuse_fallback_on_managed_route = MagicMock()
    llm._validate_judge_choice = MagicMock()
    llm._update_token_usage = MagicMock()
    llm._update_cost = MagicMock()
    return llm


def _fake_response(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def test_sync_final_fallback_strips_stream_keys_on_vertex_and_openai():
    llm = _make_llm()
    seen_kwargs = []

    def _fake_completion(**kwargs):
        seen_kwargs.append(dict(kwargs))
        if len(seen_kwargs) == 1:
            raise RuntimeError("vertex unavailable")
        return _fake_response("recovered-sync")

    messages = [{"role": "user", "content": "hello"}]
    streamed_payload = {
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": 256,
    }

    with patch(
        "agentic_eval.core.llm.llm.litellm.completion",
        side_effect=_fake_completion,
    ):
        result = llm._handle_final_fallback(messages, streamed_payload)

    assert result == "recovered-sync"
    assert len(seen_kwargs) == 2
    for call_kwargs in seen_kwargs:
        assert "stream" not in call_kwargs
        assert "stream_options" not in call_kwargs
    assert streamed_payload["stream"] is True
    assert streamed_payload["stream_options"] == {"include_usage": True}


def test_async_final_fallback_strips_stream_keys_on_vertex_and_openai():
    llm = _make_llm()
    seen_kwargs = []

    async def _fake_acompletion(**kwargs):
        seen_kwargs.append(dict(kwargs))
        if len(seen_kwargs) == 1:
            raise RuntimeError("vertex unavailable")
        return _fake_response("recovered-async")

    messages = [{"role": "user", "content": "hello"}]
    streamed_payload = {
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": 256,
    }

    with patch(
        "agentic_eval.core.llm.llm.litellm.acompletion",
        new=AsyncMock(side_effect=_fake_acompletion),
    ):
        result = asyncio.run(
            llm._handle_final_fallback_async(messages, streamed_payload)
        )

    assert result == "recovered-async"
    assert len(seen_kwargs) == 2
    for call_kwargs in seen_kwargs:
        assert "stream" not in call_kwargs
        assert "stream_options" not in call_kwargs
    assert streamed_payload["stream"] is True
    assert streamed_payload["stream_options"] == {"include_usage": True}
