"""Agent and custom-code setup can fail inside run, before a paid request."""

from unittest.mock import MagicMock, Mock

import httpx
import pytest

from agentic_eval.core_evals.fi_evals import CustomCodeEval, base_evaluator
from agentic_eval.core_evals.fi_utils import custom_code_pause
from agentic_eval.core_evals.fi_utils.exceptions import CustomCodeEvalPausedError
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator


def test_paused_custom_code_never_runs_the_executor(monkeypatch):
    from agentic_eval.core_evals.fi_utils.fi_code_execution import CodeExecution

    evaluator = CustomCodeEval(code="def evaluate(): return 0.5")
    execute = Mock(side_effect=AssertionError("paused code reached executor"))
    monkeypatch.setattr(base_evaluator.FiApiService, "log_usage", Mock())
    monkeypatch.setattr(evaluator, "_log_evaluation_request", Mock())
    monkeypatch.setattr(custom_code_pause, "custom_code_paused", lambda: True)
    monkeypatch.setattr(custom_code_pause, "_system_code_index", lambda: (set(), {}))
    monkeypatch.setattr(CodeExecution, "execute", execute)

    with pytest.raises(CustomCodeEvalPausedError):
        evaluator.run()
    execute.assert_not_called()
    assert evaluator.paid_call_started is False


def test_protect_unknown_after_timeout_but_not_after_missing_key_on_reuse(monkeypatch):
    from agentic_eval.core.llm.llm import LLM
    from ee.licensing.activation_client import ManagedServiceError
    from ee.usage.deployment import DeploymentMode
    from ee.usage.services import gateway_llm_client

    evaluator = AgentEvaluator(rule_prompt="toxicity", model="protect_flash")
    configured = {
        "AGENTCC_INTERNAL_URL": "https://fixture.invalid",
        "AGENTCC_INTERNAL_API_KEY": "dummy",
    }
    monkeypatch.setattr(gateway_llm_client, "_get_setting", configured.get)
    monkeypatch.setattr(DeploymentMode, "is_cloud", lambda: True)
    monkeypatch.setattr(LLM, "_init_client", Mock())
    monkeypatch.setattr(LLM, "_requires_managed_transport", lambda *args: True)
    at_dispatch = []

    def send(*args, **kwargs):
        at_dispatch.append(getattr(evaluator, "paid_call_started", None))
        raise httpx.ReadTimeout("mock timeout")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    with pytest.raises(ManagedServiceError) as error:
        evaluator.run(call_type="protect_flash", input="test")
    assert error.value.code == "GATEWAY_TIMEOUT"
    assert at_dispatch == [True]
    assert evaluator.paid_call_started is True

    del configured["AGENTCC_INTERNAL_API_KEY"]
    with pytest.raises(ManagedServiceError) as error:
        evaluator.run(call_type="protect_flash", input="test")
    assert error.value.code == "GATEWAY_UNCONFIGURED"
    assert at_dispatch == [True]
    assert evaluator.paid_call_started is False


@pytest.mark.parametrize("dispatch", [False, True], ids=["loop-preflight", "model-stream"])
@pytest.mark.parametrize(
    "provider", ["openai", "anthropic", None], ids=["openai", "anthropic", "managed"]
)
def test_agent_loop_entry_is_not_the_paid_boundary(monkeypatch, provider, dispatch):
    from ee.falcon_ai import agent
    from ee.falcon_ai.llm_client import FalconLLMClient
    from ee.licensing import managed_ai
    from ee.usage.deployment import DeploymentMode
    from tracer.services import background_transport

    evaluator = AgentEvaluator(
        rule_prompt="Grade the input", model="gpt-4o", agent_mode="quick"
    )
    loop = MagicMock()
    loop.llm_client = FalconLLMClient(provider=provider)
    marks = []

    def model_call(request):
        marks.append(getattr(evaluator, "paid_call_started", None))
        raise ValueError("mock provider failed")

    async def run(**kwargs):
        if not dispatch:
            raise ValueError("loop could not prepare messages")
        messages = [{"role": "user", "content": "test"}]
        async for _ in loop.llm_client.stream_completion(messages):
            pass

    monkeypatch.setattr(evaluator, "_build_tool_context", Mock())
    monkeypatch.setattr(evaluator, "_managed_ai_available", lambda: True)
    monkeypatch.setattr(DeploymentMode, "is_cloud", lambda: True)
    monkeypatch.setattr(
        managed_ai, "_cloud_gateway_credentials", lambda: ("https://fixture.invalid", "dummy")
    )
    monkeypatch.setattr(
        background_transport,
        "async_client_options",
        lambda: {"transport": httpx.MockTransport(model_call)},
    )
    monkeypatch.setattr(agent, "AgentLoop", Mock(return_value=loop))
    loop.run = run
    with pytest.raises(ValueError) as error:
        evaluator.run(input="test")
    assert str(error.value.__cause__) == (
        "mock provider failed" if dispatch else "loop could not prepare messages"
    )
    assert marks == ([True] if dispatch else [])
    assert evaluator.paid_call_started is dispatch


@pytest.mark.parametrize("stream", [False, True], ids=["summary", "iteration"])
@pytest.mark.parametrize("valid", [False, True], ids=["invalid-model", "sent"])
def test_bedrock_marks_after_signing_even_in_worker_thread(monkeypatch, stream, valid):
    import boto3
    from botocore.exceptions import ParamValidationError

    from ee.falcon_ai import agent
    from ee.falcon_ai.llm_client import FalconLLMClient

    evaluator = AgentEvaluator(rule_prompt="grade", agent_mode="quick")
    loop = MagicMock()
    loop.llm_client = FalconLLMClient(provider="bedrock", model="test-model")
    sdk = boto3.Session(
        aws_access_key_id="test", aws_secret_access_key="test"
    ).client("bedrock-runtime", region_name="us-west-2")
    marks = []

    def send(request):
        marks.append(getattr(evaluator, "paid_call_started", None))
        raise ValueError("mock SDK transport timeout")

    monkeypatch.setattr(boto3, "client", Mock(return_value=sdk))
    monkeypatch.setattr(sdk._endpoint.http_session, "send", send)
    monkeypatch.setattr(evaluator, "_build_tool_context", Mock())
    monkeypatch.setattr(agent, "AgentLoop", Mock(return_value=loop))

    async def run(**kwargs):
        client = loop.llm_client
        if not valid:
            client.model = ""  # botocore rejects empty modelId before HTTP.
        try:
            if stream:
                messages = [{"role": "user", "content": "test"}]
                async for _ in client.stream_completion(messages):
                    pass
            else:
                await client._call_llm_simple("", "test")
        except (ParamValidationError, RuntimeError) as exc:
            # Surface without sleeping for the loop's transient-error retries.
            raise ValueError(str(exc)) from exc

    loop.run = run
    with pytest.raises(ValueError) as error:
        evaluator.run(input="test")
    message = str(error.value.__cause__)
    if valid:
        assert "mock SDK transport timeout" in message
    else:
        assert "Invalid length for parameter modelId" in message
    assert marks == ([True] if valid else [])
    assert evaluator.paid_call_started is valid
