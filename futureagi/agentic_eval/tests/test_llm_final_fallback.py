"""Unit tests for eval LLM final fallback error handling and exception chaining."""

from __future__ import annotations

import asyncio
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agentic_eval.core.llm import llm as llm_mod
from agentic_eval.core.llm.completion_result import EmptyCompletionError
from agentic_eval.core.llm.llm import LLM

_SAMPLE_MESSAGES = [{"role": "user", "content": "hi"}]
_SAMPLE_PAYLOAD = {"model": "gpt-4o-mini", "messages": _SAMPLE_MESSAGES}


def _stub_llm() -> LLM:
    instance = LLM.__new__(LLM)
    instance.provider = "openai"
    instance.model_name = "gpt-4o-mini"
    instance.max_tokens = 256
    instance.temperature = 0.0
    instance.is_judge = False
    instance.model_route = None
    instance.token_usage = {}
    instance.cost = {}
    instance._refuse_fallback_on_managed_route = MagicMock()
    instance._requires_managed_transport = MagicMock(return_value=False)
    instance._raise_if_non_retryable_client_error = MagicMock()
    instance._should_try_alternate_format = MagicMock(return_value=False)
    instance._prepare_completion_payload = MagicMock(
        side_effect=lambda *_a, **_kw: dict(_SAMPLE_PAYLOAD)
    )
    return instance


def test_handle_final_fallback_async_exhausted_chains_provider_error() -> None:
    instance = _stub_llm()
    vertex_err = RuntimeError("vertex unavailable")
    openai_err = RuntimeError("openai rate limited")

    acompletion = AsyncMock(side_effect=[vertex_err, openai_err])
    with (
        patch.object(llm_mod.litellm, "acompletion", acompletion),
        patch.object(
            llm_mod, "preprocess_messages_for_provider", side_effect=lambda m, _p: m
        ),
        pytest.raises(ValueError, match="FAILED_TO_PROCESS_EVALUATION") as excinfo,
    ):
        asyncio.run(
            instance._handle_final_fallback_async(
                _SAMPLE_MESSAGES,
                dict(_SAMPLE_PAYLOAD),
            )
        )

    assert excinfo.value.__cause__ is openai_err
    assert acompletion.await_count == 2


def test_handle_final_fallback_sync_exhausted_chains_provider_error() -> None:
    instance = _stub_llm()
    vertex_err = RuntimeError("vertex unavailable")
    openai_err = RuntimeError("openai rate limited")

    completion = MagicMock(side_effect=[vertex_err, openai_err])
    with (
        patch.object(llm_mod.litellm, "completion", completion),
        patch.object(
            llm_mod, "preprocess_messages_for_provider", side_effect=lambda m, _p: m
        ),
        pytest.raises(ValueError, match="FAILED_TO_PROCESS_EVALUATION") as excinfo,
    ):
        instance._handle_final_fallback(_SAMPLE_MESSAGES, dict(_SAMPLE_PAYLOAD))

    assert excinfo.value.__cause__ is openai_err
    assert completion.call_count == 2


def test_get_completion_content_async_runs_fallback_outside_except_context() -> None:
    instance = _stub_llm()
    observed_exc_info: list[tuple[object, object, object]] = []
    final_err = RuntimeError("openai fallback failed")

    async def _fake_fallback(_messages, _payload) -> str:
        observed_exc_info.append(sys.exc_info())
        raise ValueError("FAILED_TO_PROCESS_EVALUATION") from final_err

    instance._handle_final_fallback_async = _fake_fallback  # type: ignore[assignment]
    instance._try_managed_ai_completion_async = AsyncMock(return_value=None)
    instance._try_gateway_completion_async = AsyncMock(return_value=None)

    with (
        patch.object(llm_mod, "MAX_RETRIES", 1),
        patch.object(
            llm_mod.litellm,
            "acompletion",
            AsyncMock(side_effect=RuntimeError("primary failed")),
        ),
        pytest.raises(ValueError, match="FAILED_TO_PROCESS_EVALUATION") as excinfo,
    ):
        asyncio.run(
            instance._get_completion_content_async(
                _SAMPLE_MESSAGES,
                model="gpt-4o-mini",
            )
        )

    assert observed_exc_info == [(None, None, None)]
    assert excinfo.value.__cause__ is final_err


def test_get_completion_content_sync_runs_fallback_outside_except_context() -> None:
    instance = _stub_llm()
    observed_exc_info: list[tuple[object, object, object]] = []
    final_err = RuntimeError("openai fallback failed")

    def _fake_fallback(_messages, _payload) -> str:
        observed_exc_info.append(sys.exc_info())
        raise ValueError("FAILED_TO_PROCESS_EVALUATION") from final_err

    instance._handle_final_fallback = _fake_fallback  # type: ignore[assignment]
    instance._try_managed_ai_completion = MagicMock(return_value=None)
    instance._try_gateway_completion = MagicMock(return_value=None)

    with (
        patch.object(llm_mod, "MAX_RETRIES", 1),
        patch.object(
            llm_mod.litellm,
            "completion",
            MagicMock(side_effect=RuntimeError("primary failed")),
        ),
        pytest.raises(ValueError, match="FAILED_TO_PROCESS_EVALUATION") as excinfo,
    ):
        instance._get_completion_content(_SAMPLE_MESSAGES, model="gpt-4o-mini")

    assert observed_exc_info == [(None, None, None)]
    assert excinfo.value.__cause__ is final_err


def test_handle_final_fallback_preserves_empty_completion_error() -> None:
    instance = _stub_llm()

    with (
        patch.object(
            llm_mod.litellm,
            "acompletion",
            AsyncMock(side_effect=EmptyCompletionError()),
        ),
        patch.object(
            llm_mod, "preprocess_messages_for_provider", side_effect=lambda m, _p: m
        ),
        pytest.raises(EmptyCompletionError) as async_exc,
    ):
        asyncio.run(
            instance._handle_final_fallback_async(
                _SAMPLE_MESSAGES,
                dict(_SAMPLE_PAYLOAD),
            )
        )
    assert async_exc.value.from_fallback is True

    with (
        patch.object(
            llm_mod.litellm,
            "completion",
            MagicMock(side_effect=EmptyCompletionError()),
        ),
        patch.object(
            llm_mod, "preprocess_messages_for_provider", side_effect=lambda m, _p: m
        ),
        pytest.raises(EmptyCompletionError) as sync_exc,
    ):
        instance._handle_final_fallback(_SAMPLE_MESSAGES, dict(_SAMPLE_PAYLOAD))
    assert sync_exc.value.from_fallback is True
