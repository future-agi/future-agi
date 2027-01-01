"""Unit tests for eval LLM final fallback error handling and exception chaining."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

from agentic_eval.core.llm import llm as llm_mod
from agentic_eval.core.llm.completion_result import (
    EmptyCompletionError,
    ProviderRequestRefusalError,
)
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.model_config import ModelConfigs

_SAMPLE_MESSAGES = [{"role": "user", "content": "hi"}]
_SAMPLE_PAYLOAD = {"model": "gpt-4o-mini", "messages": _SAMPLE_MESSAGES}

_VERTEX = ModelConfigs.VERTEX_GEMINI_3_7_FLASH.model_name
_OPENAI = ModelConfigs.OPENAI_GPT_5_1.model_name
_ANTHROPIC = "anthropic/claude-sonnet-4-6"
_OPENROUTER = "openrouter/openai/gpt-4o-mini"


@pytest.fixture(autouse=True)
def _no_env_key_fallbacks(monkeypatch):
    """The key fallbacks run only for the tests that set a key."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)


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


def _transport(answers, calls):
    """A completion call; ``answers`` maps a model to its text or error."""

    def reply(**request):
        calls.append(request)
        answer = answers.get(request["model"], RuntimeError("unavailable"))
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=answer), finish_reason="stop"
                )
            ],
            usage=None,
        )

    return reply


def _run_fallback(instance, payload, answers, asynchronous, **kwargs):
    """Run a final fallback; ``answers`` are those of the direct calls."""
    calls = []
    reply = _transport(answers, calls)
    instance._record_call = MagicMock()
    transport = "acompletion" if asynchronous else "completion"
    mock_class = AsyncMock if asynchronous else MagicMock
    with patch.object(llm_mod.litellm, transport, mock_class(side_effect=reply)):
        try:
            if asynchronous:
                result = asyncio.run(
                    instance._handle_final_fallback_async(
                        _SAMPLE_MESSAGES, payload, **kwargs
                    )
                )
            else:
                result = instance._handle_final_fallback(_SAMPLE_MESSAGES, payload)
        except ValueError as error:
            result = error
    return result, calls


_BOTH = pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])


@_BOTH
def test_env_key_fallbacks_run_after_vertex_and_openai(monkeypatch, asynchronous):
    monkeypatch.setenv("ANTHROPIC_API_KEY", " env-anthropic ")
    monkeypatch.setenv("OPENROUTER_API_KEY", "env-openrouter")

    result, calls = _run_fallback(
        _stub_llm(), dict(_SAMPLE_PAYLOAD), {_OPENROUTER: "recovered"}, asynchronous
    )

    assert result == "recovered"
    assert [call["model"] for call in calls] == [
        _VERTEX,
        _OPENAI,
        _ANTHROPIC,
        _OPENROUTER,
    ]
    assert "api_key" not in calls[0] and "api_key" not in calls[1]
    assert calls[2]["api_key"] == "env-anthropic"
    assert calls[3]["api_key"] == "env-openrouter"
    assert calls[3]["messages"] == _SAMPLE_MESSAGES


@_BOTH
@pytest.mark.parametrize("blank", ["", "   "])
def test_env_key_fallback_needs_a_key(monkeypatch, asynchronous, blank):
    monkeypatch.setenv("ANTHROPIC_API_KEY", blank)
    monkeypatch.setenv("OPENROUTER_API_KEY", "env-openrouter")

    result, calls = _run_fallback(
        _stub_llm(), dict(_SAMPLE_PAYLOAD), {_OPENROUTER: "recovered"}, asynchronous
    )

    assert result == "recovered"
    assert [call["model"] for call in calls] == [_VERTEX, _OPENAI, _OPENROUTER]


@_BOTH
def test_exhausted_env_key_fallbacks_chain_the_last_error(monkeypatch, asynchronous):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-anthropic")
    last = RuntimeError("anthropic refused")

    result, calls = _run_fallback(
        _stub_llm(), dict(_SAMPLE_PAYLOAD), {_ANTHROPIC: last}, asynchronous
    )

    assert str(result) == "FAILED_TO_PROCESS_EVALUATION"
    assert result.__cause__ is last
    assert len(calls) == 3


@_BOTH
def test_a_judge_never_switches_to_an_env_key_fallback(monkeypatch, asynchronous):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-anthropic")
    monkeypatch.setenv("OPENROUTER_API_KEY", "env-openrouter")
    instance = _stub_llm()
    instance.is_judge = True

    result, calls = _run_fallback(instance, dict(_SAMPLE_PAYLOAD), {}, asynchronous)

    assert isinstance(result, ValueError)
    assert [call["model"] for call in calls] == [_VERTEX, _OPENAI]


_ROUTING = {
    "api_key": "customer-key",
    "api_base": "https://customer.example/v1",
    "vertex_location": "europe-west1",
    "vertex_project": "customer-project",
    "vertex_credentials": "{}",
    "aws_access_key_id": "customer-access-key",
    "aws_secret_access_key": "customer-secret",
    "aws_region_name": "us-east-1",
    "aws_session_token": "customer-session",
    "extra_headers": {"x-customer": "1"},
}


@_BOTH
def test_credentials_and_routing_never_reach_another_provider(
    monkeypatch, asynchronous
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-anthropic")
    monkeypatch.setenv("OPENROUTER_API_KEY", "env-openrouter")
    instance = _stub_llm()
    instance.provider = "aws_bedrock_anthropic"
    payload = {**_SAMPLE_PAYLOAD, **_ROUTING}

    _, (vertex, openai, anthropic, openrouter) = _run_fallback(
        instance, payload, {}, asynchronous
    )

    assert set(vertex) & set(_ROUTING) == {"vertex_location"}
    assert (
        vertex["vertex_location"]
        == ModelConfigs.VERTEX_GEMINI_3_7_FLASH.vertex_location
    )
    assert not set(openai) & set(_ROUTING)
    assert set(anthropic) & set(_ROUTING) == {"api_key"}
    assert set(openrouter) & set(_ROUTING) == {"api_key"}
    assert all(call["drop_params"] is True for call in (vertex, openai, anthropic))
    # The caller's payload is not changed.
    assert payload == {**_SAMPLE_PAYLOAD, **_ROUTING}


@_BOTH
@pytest.mark.parametrize(
    ("api_base", "kept"), [(None, True), ("https://customer.example/v1", False)]
)
def test_the_same_provider_keeps_the_callers_key_without_its_own_endpoint(
    asynchronous, api_base, kept
):
    payload = {**_SAMPLE_PAYLOAD, "api_key": "customer-key"}
    if api_base:
        payload["api_base"] = api_base

    _, (vertex, openai) = _run_fallback(_stub_llm(), payload, {}, asynchronous)

    assert "api_key" not in vertex
    assert openai.get("api_key") == ("customer-key" if kept else None)
    assert "api_base" not in openai


def test_a_direct_prompt_recovers_on_an_env_key_and_logs_only_error_types(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-anthropic")
    job = SimpleNamespace(
        kind="generate", stop_requested=False, denied=False, outcome=None, calls=[]
    )
    warning = MagicMock()
    monkeypatch.setattr(llm_mod.logger, "warning", warning)
    monkeypatch.setattr(
        llm_mod.direct_metering.DirectCall,
        "observe_usage",
        lambda call, _response: call.row.update(actual_cost=0.1),
    )

    result, calls = _run_fallback(
        _stub_llm(),
        dict(_SAMPLE_PAYLOAD),
        {
            _VERTEX: RuntimeError("secret vertex detail"),
            _OPENAI: KeyError("secret openai detail"),
            _ANTHROPIC: "A generated prompt",
        },
        True,
        direct_job=job,
    )

    assert result == "A generated prompt"
    assert len(calls) == len(job.calls) == 3
    assert [call.kwargs for call in warning.call_args_list] == [
        {"provider": "vertex", "error_type": "RuntimeError"},
        {"provider": "openai", "error_type": "KeyError"},
    ]


def test_a_direct_prompt_that_exhausts_every_fallback_has_no_provider_detail(
    monkeypatch,
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-anthropic")
    job = SimpleNamespace(
        kind="improve", stop_requested=False, denied=False, outcome=None, calls=[]
    )

    result, calls = _run_fallback(
        _stub_llm(), dict(_SAMPLE_PAYLOAD), {}, True, direct_job=job
    )

    assert str(result) == "Direct prompt fallback failed"
    assert result.__cause__ is None
    assert len(calls) == 3


@_BOTH
@pytest.mark.parametrize(
    ("provider", "kept_by_vertex", "kept_by_openai"),
    [
        (
            "vertex_ai",
            {"vertex_location", "vertex_project", "vertex_credentials"},
            set(),
        ),
        ("openai", {"vertex_location"}, {"api_key"}),
    ],
)
def test_the_same_provider_keeps_only_its_own_fields_of_a_mixed_request(
    asynchronous, provider, kept_by_vertex, kept_by_openai
):
    instance = _stub_llm()
    instance.provider = provider
    mixed = {key: val for key, val in _ROUTING.items() if key != "api_base"}

    _, (vertex, openai) = _run_fallback(
        instance, {**_SAMPLE_PAYLOAD, **mixed}, {}, asynchronous
    )

    assert set(vertex) & set(_ROUTING) == kept_by_vertex
    assert set(openai) & set(_ROUTING) == kept_by_openai


@pytest.mark.parametrize("provider", ["openai", "anthropic", "openrouter"])
def test_a_key_provider_keeps_only_the_key(provider):
    instance = _stub_llm()
    instance.provider = provider
    mixed = {key: val for key, val in _ROUTING.items() if key != "api_base"}

    assert instance._same_provider_routing(mixed, provider) == {
        "api_key": "customer-key"
    }
    assert instance._same_provider_routing(_ROUTING, provider) == {}


def _add_gateway(instance, answers, asynchronous, calls=None):
    """Give ``instance`` a gateway client and return the requests it gets."""
    calls = [] if calls is None else calls
    mock_class = AsyncMock if asynchronous else MagicMock
    create = mock_class(side_effect=_transport(answers, calls))
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    name = "_async_gateway_client" if asynchronous else "_gateway_client"
    setattr(instance, name, client)
    instance.GATEWAY_MAX_ATTEMPTS = 1
    return calls


def _org_rule():
    """The gateway's refusal by the organization's provider lock."""
    return openai.PermissionDeniedError(
        "provider lock",
        response=httpx.Response(
            403, request=httpx.Request("POST", "http://gateway.test/v1")
        ),
        body={
            "message": "provider lock",
            "code": "model_not_permitted",
            "metadata": {"reason": "org_provider_denied"},
        },
    )


@_BOTH
@pytest.mark.parametrize("model", [_VERTEX, _OPENAI])
def test_a_fallback_answers_through_the_gateway(asynchronous, model):
    instance = _stub_llm()
    instance.api_key = None
    gateway = _add_gateway(instance, {model: "recovered"}, asynchronous)

    result, direct = _run_fallback(
        instance, {**_SAMPLE_PAYLOAD, **_ROUTING}, {}, asynchronous
    )

    assert result == "recovered"
    assert gateway[-1]["model"] == model
    # Only a model the gateway could not answer for is tried directly.
    assert [call["model"] for call in direct] == [_VERTEX][: len(gateway) - 1]
    # The gateway routes the call itself; nothing of the refused one is sent.
    assert not set(gateway[-1]) & (set(_ROUTING) - {"extra_headers"})
    assert gateway[-1]["extra_headers"] is None
    instance._record_call.assert_called_once()
    assert instance._record_call.call_args.kwargs == {"model_name": model}


def test_a_direct_prompt_fallback_adds_one_metered_gateway_call(monkeypatch):
    refused = {"ordinal": 1, "model": "refused", "actual_cost": 0}
    job = SimpleNamespace(
        kind="generate",
        stop_requested=False,
        denied=False,
        outcome=None,
        calls=[dict(refused)],
    )
    instance = _stub_llm()
    gateway = _add_gateway(instance, {_VERTEX: "A generated prompt"}, True)
    monkeypatch.setattr(
        llm_mod.direct_metering.DirectCall,
        "observe_usage",
        lambda call, _response: call.row.update(actual_cost=0.5),
    )

    result, direct = _run_fallback(
        instance, dict(_SAMPLE_PAYLOAD), {}, True, direct_job=job
    )

    assert result == "A generated prompt"
    assert len(gateway) == 1 and direct == []
    # The refused call keeps its row; the answer is one more, priced once.
    assert job.calls[0] == refused
    assert [
        (row["ordinal"], row["model"], row["actual_cost"]) for row in job.calls[1:]
    ] == [(2, _VERTEX, 0.5)]


@_BOTH
def test_each_fallback_tries_the_gateway_then_the_provider(asynchronous):
    instance = _stub_llm()
    order = []
    _add_gateway(instance, {}, asynchronous, calls=order)
    direct = _transport({_OPENAI: "recovered"}, order)
    mock_class = AsyncMock if asynchronous else MagicMock
    transport = "acompletion" if asynchronous else "completion"
    with patch.object(llm_mod.litellm, transport, mock_class(side_effect=direct)):
        if asynchronous:
            result = asyncio.run(
                instance._handle_final_fallback_async(
                    _SAMPLE_MESSAGES, dict(_SAMPLE_PAYLOAD)
                )
            )
        else:
            result = instance._handle_final_fallback(
                _SAMPLE_MESSAGES, dict(_SAMPLE_PAYLOAD)
            )

    assert result == "recovered"
    # Only a direct request carries litellm's own retry setting.
    assert [
        ("direct" if "num_retries" in call else "gateway", call["model"])
        for call in order
    ] == [
        ("gateway", _VERTEX),
        ("direct", _VERTEX),
        ("gateway", _OPENAI),
        ("direct", _OPENAI),
    ]


@_BOTH
def test_a_callers_key_is_never_sent_to_the_gateway_for_a_fallback(asynchronous):
    instance = _stub_llm()
    instance.api_key = "customer-key"
    gateway = _add_gateway(instance, {_VERTEX: "unexpected"}, asynchronous)
    name = "_try_gateway_completion" + ("_async" if asynchronous else "")
    attempt = AsyncMock() if asynchronous else MagicMock()
    setattr(instance, name, attempt)

    result, direct = _run_fallback(
        instance, dict(_SAMPLE_PAYLOAD), {_OPENAI: "recovered"}, asynchronous
    )

    assert result == "recovered"
    assert [call["model"] for call in direct] == [_VERTEX, _OPENAI]
    attempt.assert_not_called()
    assert gateway == []


@_BOTH
@pytest.mark.parametrize("model", [_VERTEX, _OPENAI])
def test_an_org_rule_on_a_fallback_is_raised(monkeypatch, asynchronous, model):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-anthropic")
    instance = _stub_llm()
    rule = _org_rule()
    gateway = _add_gateway(instance, {model: rule}, asynchronous)

    with pytest.raises(openai.PermissionDeniedError) as caught:
        _run_fallback(instance, dict(_SAMPLE_PAYLOAD), {}, asynchronous)

    assert caught.value is rule
    assert gateway[-1]["model"] == model


@_BOTH
def test_the_caller_reports_an_org_rule_on_a_fallback_as_a_refusal(asynchronous):
    instance = _stub_llm()
    del instance._raise_if_non_retryable_client_error  # the real one
    _add_gateway(instance, {_VERTEX: _org_rule()}, asynchronous)
    direct = []
    mock_class = AsyncMock if asynchronous else MagicMock
    transport = "acompletion" if asynchronous else "completion"

    with (
        patch.object(llm_mod, "MAX_RETRIES", 1),
        patch.object(llm_mod, "log_to_clickhouse"),
        patch.object(
            llm_mod.litellm, transport, mock_class(side_effect=_transport({}, direct))
        ),
        pytest.raises(ProviderRequestRefusalError, match="provider lock") as caught,
    ):
        if asynchronous:
            asyncio.run(instance._get_completion_content_async(_SAMPLE_MESSAGES))
        else:
            instance._get_completion_content(_SAMPLE_MESSAGES)

    assert caught.value.status_code == 403
    assert [call["model"] for call in direct] == [_SAMPLE_PAYLOAD["model"]]


@_BOTH
def test_an_empty_gateway_verdict_is_tagged_as_a_fallback(asynchronous):
    instance = _stub_llm()
    instance.is_judge = True
    _add_gateway(instance, {_VERTEX: ""}, asynchronous)

    result, direct = _run_fallback(instance, dict(_SAMPLE_PAYLOAD), {}, asynchronous)

    assert isinstance(result, EmptyCompletionError)
    assert result.from_fallback is True
    assert direct == []
    instance._record_call.assert_not_called()
