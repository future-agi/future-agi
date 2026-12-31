"""An organization's provider lock and data policy hold on platform calls.

The gateway refuses such a call with 403 ``model_not_permitted`` and the rule in
``metadata.reason``. No caller may then send the call to the provider itself. A
403 about the platform key keeps the direct call. The gateway client is a real
OpenAI SDK client on a mock transport, so the error is the SDK's own.

Calls with the organization's own key go through the gateway only where the
operator sets AGENTCC_PLATFORM_BYOK_ROUTING_ENABLED, so every test here sets it.
test_platform_byok_gateway_routing.py covers the default, a direct call.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.run_prompt.error_handler import is_provider_auth_error
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from agentic_eval.core_evals.run_prompt.runprompt_handlers.base_handler import (
    ModelHandlerContext,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler import (
    LLMHandler,
)
from tfc.temporal.experiments import provider_policy

ORG_ID = "00000000-0000-0000-0000-000000000001"
MESSAGES = [{"role": "user", "content": "hi"}]
TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {}}}]
RULE_MESSAGE = "your organization's provider lock does not allow provider openai"
ORG_RULE = {
    "code": "model_not_permitted",
    "metadata": {"reason": "org_provider_denied"},
}
# The gateway's other 403s: they are about the platform key, not about a rule.
KEY_REFUSALS = {
    "key-model": {
        "code": "model_not_permitted",
        "metadata": {"reason": "key_model_denied"},
    },
    "key-provider": {"code": "permission_denied"},
    "org-mismatch": {"code": "org_mismatch"},
    "key-scope": {"code": "key_scope_denied"},
}
each_key_refusal = pytest.mark.parametrize(
    "key_refusal", KEY_REFUSALS.values(), ids=KEY_REFUSALS
)


@pytest.fixture(autouse=True)
def _own_key_routing_on(monkeypatch):
    monkeypatch.setenv("AGENTCC_PLATFORM_BYOK_ROUTING_ENABLED", "true")


class _Gateway:
    """A gateway that answers every call with a 403 of ``refusal``."""

    def __init__(self, refusal):
        self.refusal = refusal
        self.calls = 0
        self.sync = openai.OpenAI(
            base_url="http://gateway.test/v1",
            api_key="test-key",
            max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(self._answer)),
        )

    def client(self, async_client=False):
        if not async_client:
            return self.sync
        return openai.AsyncOpenAI(
            base_url="http://gateway.test/v1",
            api_key="test-key",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self._answer)),
        )

    def for_org(self, _org_id, *, async_client=False, **_kwargs):
        return self.client(async_client), MagicMock()

    def _answer(self, _request):
        self.calls += 1
        return httpx.Response(
            403,
            json={
                "error": {
                    "message": RULE_MESSAGE,
                    "type": "permission_error",
                    "param": None,
                    **self.refusal,
                }
            },
        )


def _completion():
    message = SimpleNamespace(content="direct", tool_calls=None)
    usage = MagicMock(total_tokens=3, prompt_tokens=2, completion_tokens=1)
    usage.model_dump.return_value = {"total_tokens": 3}
    return SimpleNamespace(
        model="gpt-4o-mini",
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        usage=usage,
        model_dump=lambda: {"model": "gpt-4o-mini"},
    )


def _stream():
    delta = SimpleNamespace(content="direct", tool_calls=None)
    return [
        SimpleNamespace(
            model="gpt-4o-mini",
            choices=[SimpleNamespace(delta=delta, finish_reason="stop")],
            usage=_completion().usage,
            model_dump=lambda: {"model": "gpt-4o-mini"},
        )
    ]


async def _astream():
    for chunk in _stream():
        yield chunk


@pytest.fixture
def direct():
    """The model library, which calls the provider directly."""

    def complete(**kwargs):
        return iter(_stream()) if kwargs.get("stream") else _completion()

    async def acomplete(**kwargs):
        return _astream() if kwargs.get("stream") else _completion()

    with (
        patch("litellm.completion", side_effect=complete) as sync_call,
        patch("litellm.acompletion", side_effect=acomplete) as async_call,
    ):
        yield SimpleNamespace(
            count=lambda: sync_call.call_count + async_call.call_count
        )


def _llm(gateway, monkeypatch, *, own_key):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform-test-key")
    monkeypatch.setattr("agentic_eval.core.llm.llm.log_to_clickhouse", MagicMock())
    monkeypatch.setattr(LLM, "GATEWAY_RETRY_BACKOFF", (0, 0, 0))
    monkeypatch.setattr(
        "model_hub.services.gateway_provider_keys.lookup_gateway_provider_credential",
        lambda *_args, **_kwargs: (None, None),
    )
    monkeypatch.setattr(
        "agentcc.services.platform_key.get_org_gateway_client", gateway.for_org
    )
    llm = LLM(
        provider="openai",
        model_name="gpt-4o-mini",
        api_key="sk-own-test-key" if own_key else None,
        org_id=ORG_ID,
    )
    llm._gateway_client = None if own_key else gateway.client()
    llm._async_gateway_client = None if own_key else gateway.client(async_client=True)
    return llm


LLM_CALLS = {
    "content": lambda llm: llm._get_completion_content(MESSAGES),
    "tools": lambda llm: llm._get_completion_with_tools(MESSAGES, TOOLS),
    "async": lambda llm: asyncio.run(llm._get_completion_content_async(MESSAGES)),
}


@pytest.mark.parametrize("own_key", [True, False], ids=["own-key", "platform-key"])
@pytest.mark.parametrize("call", LLM_CALLS.values(), ids=LLM_CALLS)
class TestEvaluationCalls:
    def test_an_org_rule_ends_the_call(self, monkeypatch, direct, call, own_key):
        gateway = _Gateway(ORG_RULE)
        llm = _llm(gateway, monkeypatch, own_key=own_key)

        with pytest.raises(ProviderRequestRefusalError) as caught:
            call(llm)

        assert caught.value.status_code == 403
        assert RULE_MESSAGE in str(caught.value)
        assert gateway.calls == 1
        assert direct.count() == 0

    @each_key_refusal
    def test_a_refusal_of_the_key_still_falls_back(
        self, monkeypatch, direct, call, own_key, key_refusal
    ):
        gateway = _Gateway(key_refusal)

        call(_llm(gateway, monkeypatch, own_key=own_key))

        assert gateway.calls == (1 if own_key else LLM.GATEWAY_MAX_ATTEMPTS)
        assert direct.count() == 1


def _ws_manager(run_async):
    manager = AsyncMock() if run_async else MagicMock()
    manager.is_streaming_stopped.return_value = False
    return manager


def _run_prompt(gateway, *, run_async, streaming, manager=None):
    handler = LLMHandler(
        ModelHandlerContext(
            model="gpt-4o-mini",
            messages=MESSAGES,
            organization_id=ORG_ID,
            provider="openai",
            api_key="sk-own-test-key",
            uses_saved_provider_key=True,
            template_id="tpl-1",
            ws_manager=manager or _ws_manager(run_async),
        )
    )
    with patch("agentcc.services.platform_key.get_org_gateway_client", gateway.for_org):
        if run_async:
            return asyncio.run(handler.execute_async(streaming=streaming))
        return handler.execute_sync(streaming=streaming)


@pytest.mark.parametrize("streaming", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize("run_async", [False, True], ids=["sync", "async"])
class TestPromptRuns:
    def test_an_org_rule_ends_the_run(self, direct, run_async, streaming):
        gateway = _Gateway(ORG_RULE)

        with pytest.raises(Exception, match="provider lock") as caught:
            _run_prompt(gateway, run_async=run_async, streaming=streaming)

        assert gateway.calls == 1
        assert direct.count() == 0
        # The provider never saw the key, so the key is not marked rejected.
        assert not is_provider_auth_error(caught.value)

    @each_key_refusal
    def test_a_refusal_of_the_key_still_falls_back(
        self, direct, run_async, streaming, key_refusal
    ):
        gateway = _Gateway(key_refusal)

        response = _run_prompt(gateway, run_async=run_async, streaming=streaming)

        assert response.response == "direct"
        assert gateway.calls == 1
        assert direct.count() == 1


@pytest.mark.parametrize("run_async", [False, True], ids=["sync", "async"])
def test_a_refused_stream_tells_the_page_it_failed(direct, run_async):
    manager = _ws_manager(run_async)

    with pytest.raises(Exception, match="provider lock"):
        _run_prompt(
            _Gateway(ORG_RULE), run_async=run_async, streaming=True, manager=manager
        )

    manager.send_error_message.assert_called_once()
    assert RULE_MESSAGE in manager.send_error_message.call_args.kwargs["error"]


def _experiment_call(gateway):
    with (
        patch("agentcc.services.platform_key.get_org_gateway_client", gateway.for_org),
        patch(
            "model_hub.utils.model_endpoints.guarded_completion",
            return_value=_completion(),
        ) as direct_call,
    ):
        try:
            result = provider_policy.guarded_completion(
                {
                    "model": "gpt-4o-mini",
                    "messages": MESSAGES,
                    "organization_id": ORG_ID,
                    "api_key": "sk-own-test-key",
                    "provider": "openai",
                }
            )
        except openai.PermissionDeniedError as refused:
            result = refused
    return result, direct_call


def test_an_org_rule_ends_an_experiment_call():
    result, direct_call = _experiment_call(_Gateway(ORG_RULE))

    assert isinstance(result, openai.PermissionDeniedError)
    direct_call.assert_not_called()


@each_key_refusal
def test_an_experiment_call_still_falls_back_on_a_refusal_of_the_key(key_refusal):
    result, direct_call = _experiment_call(_Gateway(key_refusal))

    assert result.choices[0].message.content == "direct"
    direct_call.assert_called_once()


def _experiment_row(gateway):
    """The model call of an experiment row, from the experiment down to the
    gateway. Only the row's limits, its credit and the key lookup are stood in."""
    run_prompt = RunPrompt(
        model="gpt-4o-mini",
        messages=MESSAGES,
        organization_id=ORG_ID,
        output_format="string",
        temperature=0.0,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        max_tokens=100,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        tools=None,
    )
    with (
        patch("agentcc.services.platform_key.get_org_gateway_client", gateway.for_org),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.LiteLLMModelManager"
        ) as models,
        patch(
            "model_hub.services.experiment_row_budget.budget_for_prompt",
            return_value=None,
        ),
        patch("model_hub.services.credit_ledger_port.call_meter"),
        patch(
            "model_hub.services.credit_ledger_port.run_metered",
            side_effect=lambda _meter, call, **_kwargs: (call(), None),
        ),
    ):
        models.return_value.get_provider.return_value = "openai"
        models.return_value.get_api_key.return_value = "sk-own-test-key"
        models.return_value.api_key_entry = None
        models.return_value.uses_gateway_provider_key = True
        return provider_policy.prompt_response(
            run_prompt, MagicMock(), "row-1", "column-1"
        )


def test_an_org_rule_ends_an_experiment_row(direct):
    gateway = _Gateway(ORG_RULE)

    with pytest.raises(Exception, match="provider lock"):
        _experiment_row(gateway)

    assert gateway.calls == 1
    assert direct.count() == 0


@each_key_refusal
def test_an_experiment_row_still_falls_back_on_a_refusal_of_the_key(
    direct, key_refusal
):
    gateway = _Gateway(key_refusal)

    response, _info = _experiment_row(gateway)

    assert response == "direct"
    assert gateway.calls == 1
    assert direct.count() == 1
