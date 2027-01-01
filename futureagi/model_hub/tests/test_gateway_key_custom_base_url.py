"""An AI Gateway key saved with a custom base URL never leaves for the vendor.

The keys are real ``AgentccProviderCredential`` rows. The wire tests replace
only the socket (an ``httpx.MockTransport`` in the guarded client), so the URL
and headers asserted are the ones LiteLLM would send.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.core.exceptions import ValidationError

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentcc.models.provider_credential import AgentccProviderCredential
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.llm.provider_keys import optional_provider_key
from agentic_eval.core_evals.run_prompt.litellm_models import (
    LiteLLMModelManager,
    MissingProviderKeyError,
)
from agentic_eval.core_evals.run_prompt.other_services.manager import (
    OtherServicesManager,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.base_handler import (
    ModelHandlerContext,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler import (
    LLMHandler,
)
from evaluations.engine.instance import _get_typesafe_api_key
from integrations.services.credentials import CredentialManager
from model_hub.models.api_key import ApiKey
from model_hub.queries.tts_voices import create_custom_voice
from model_hub.services.gateway_provider_keys import (
    get_gateway_provider_names,
    get_gateway_provider_summaries,
    lookup_gateway_provider_credential,
    lookup_gateway_vendor_key,
)
from model_hub.utils.prompt_generate_llm import (
    PromptGenerateCredentialsError,
    resolve_prompt_generate_llm_config,
)
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

KEY = "private-host-key"
HOST = "llm.example.com"
PLATFORM_VARS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GROQ_API_KEY",
    "GEMINI_API_KEY",
    "XAI_API_KEY",
    "OPENROUTER_API_KEY",
)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for var in PLATFORM_VARS:
        monkeypatch.delenv(var, raising=False)
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.fixture
def org():
    organization = Organization.objects.create(name="Custom Host Org")
    Workspace.objects.create(
        name="Default",
        organization=organization,
        is_default=True,
        is_active=True,
    )
    return organization


def save_gateway_key(org, provider, base_url, *, extra_config=None, key=KEY):
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=org,
        provider_name=provider,
        encrypted_credentials=CredentialManager.encrypt({"api_key": key}),
        base_url=base_url,
        extra_config=extra_config or {},
        models_list=[],
    )


def resolve(org, provider):
    return LiteLLMModelManager("").get_provider_api_key(org.id, provider)


@pytest.mark.parametrize(
    ("gateway_name", "provider", "base_url", "extra", "api_base"),
    [
        ("openai", "openai", f"https://{HOST}/v1", {}, f"https://{HOST}/v1"),
        ("openai", "openai", f"https://{HOST}", {}, f"https://{HOST}/v1"),
        # The gateway adds the saved prefix, or none when it is empty.
        (
            "openai",
            "openai",
            f"https://{HOST}/",
            {"api_path_prefix": "/openai/v3"},
            f"https://{HOST}/openai/v3",
        ),
        (
            "openai",
            "openai",
            f"https://{HOST}",
            {"api_path_prefix": ""},
            f"https://{HOST}",
        ),
        # A regional host is not the default one.
        (
            "openai",
            "openai",
            "https://eu.api.openai.com/v1",
            {},
            "https://eu.api.openai.com/v1",
        ),
        ("anthropic", "anthropic", f"https://{HOST}/v1", {}, f"https://{HOST}"),
        ("groq", "groq", f"https://{HOST}/openai", {}, f"https://{HOST}/openai/v1"),
        ("together", "together_ai", f"https://{HOST}", {}, f"https://{HOST}/v1"),
        ("xai", "xai", f"https://{HOST}", {}, f"https://{HOST}/v1"),
        ("google", "gemini", f"https://{HOST}", {}, f"https://{HOST}/v1beta"),
        # The vendor's name inside another host is not the vendor.
        (
            "openai",
            "openai",
            "https://api.openai.com.example.com",
            {},
            "https://api.openai.com.example.com/v1",
        ),
    ],
)
def test_a_custom_base_url_travels_with_the_key(
    org, gateway_name, provider, base_url, extra, api_base
):
    save_gateway_key(org, gateway_name, base_url, extra_config=extra)

    assert resolve(org, provider) == {"api_key": KEY, "api_base": api_base}
    # Code that can only use a bare key finds none, instead of leaking it.
    assert lookup_gateway_vendor_key(org.id, provider) is None
    assert (
        optional_provider_key(
            None, "UNSET_VAR", provider=provider, organization_id=org.id
        )
        is None
    )
    # The provider is still connected.
    assert provider in get_gateway_provider_names(org.id)
    assert get_gateway_provider_summaries(org.id)[provider]["plain_key"] is False


@pytest.mark.parametrize(
    ("gateway_name", "provider", "base_url"),
    [
        ("openai", "openai", ""),
        ("openai", "openai", "https://api.openai.com/v1"),
        ("anthropic", "anthropic", "https://api.anthropic.com"),
        ("google", "gemini", "https://generativelanguage.googleapis.com"),
        ("groq", "groq", "https://api.groq.com/openai"),
        ("mistral", "mistral", "https://api.mistral.ai"),
        ("mistral", "codestral", "https://api.mistral.ai"),
        ("cohere", "cohere", "https://api.cohere.com/compatibility/v1"),
        ("cohere", "cohere_chat", "https://api.cohere.com/compatibility/v1"),
        ("deepseek", "deepseek", "https://api.deepseek.com"),
        ("deepinfra", "deepinfra", "https://api.deepinfra.com"),
        ("perplexity", "perplexity", "https://api.perplexity.ai"),
        ("cerebras", "cerebras", "https://api.cerebras.ai"),
        ("fireworks", "fireworks_ai", "https://api.fireworks.ai/inference"),
        ("together", "together_ai", "https://api.together.ai"),
        ("openrouter", "openrouter", "https://openrouter.ai/api"),
        ("huggingface", "huggingface", "https://router.huggingface.co"),
        ("deepgram", "deepgram", "https://api.deepgram.com"),
        ("typesafe", "typesafe", "https://api.typesafe.ai"),
        ("xai", "xai", "https://api.x.ai"),
    ],
)
def test_the_address_the_gateway_page_saves_by_default_stays_a_plain_key(
    org, gateway_name, provider, base_url
):
    save_gateway_key(org, gateway_name, base_url)

    assert resolve(org, provider) == KEY


def test_azure_keeps_its_endpoint_and_api_version(org):
    save_gateway_key(
        org,
        "azure",
        "https://res.openai.azure.com",
        extra_config={"api_version": "2024-10-21"},
    )

    assert resolve(org, "azure") == {
        "api_key": KEY,
        "api_base": "https://res.openai.azure.com",
        "api_version": "2024-10-21",
    }


def test_one_refused_row_does_not_fail_the_provider_lists(org):
    save_gateway_key(org, "azure", "http://169.254.169.254")
    save_gateway_key(org, "openai", "")

    assert get_gateway_provider_names(org.id) == {"openai"}
    assert set(get_gateway_provider_summaries(org.id)) == {"openai"}


# ------------------------------------------------------------------ the wire


def _openai_answer():
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "served",
        "service_tier": "default",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "pong"},
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _anthropic_answer():
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "served",
        "content": [{"type": "text", "text": "pong"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


def _sse(answer):
    chunk = {**answer, "object": "chat.completion.chunk"}
    chunk["choices"] = [
        {"index": 0, "finish_reason": "stop", "delta": {"content": "pong"}}
    ]
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


@pytest.fixture
def wire():
    """Every request the guarded clients send; nothing reaches the network."""
    sent: list[httpx.Request] = []

    def answer(request):
        sent.append(request)
        body = json.loads(request.content or b"{}")
        if body.get("stream"):
            return httpx.Response(
                200,
                content=_sse(_openai_answer()),
                headers={"content-type": "text/event-stream"},
            )
        anthropic = request.url.path.endswith("/messages")
        return httpx.Response(
            200, json=_anthropic_answer() if anthropic else _openai_answer()
        )

    transport = httpx.MockTransport(answer)
    guard = "model_hub.utils.litellm_client_guard"
    with (
        patch(
            f"{guard}.pinned_client",
            lambda **_: httpx.Client(transport=transport),
        ),
        patch(
            f"{guard}.pinned_async_client",
            lambda **_: httpx.AsyncClient(transport=transport),
        ),
        patch(
            "model_hub.utils.custom_model_credentials.api_base_url_error",
            return_value=None,
        ),
    ):
        yield sent


def _handler(org, model, provider):
    context = ModelHandlerContext(
        model=model,
        messages=[{"role": "user", "content": "ping"}],
        provider=provider,
        api_key=resolve(org, provider),
        organization_id=str(org.id),
    )
    context.uses_gateway_provider_key = True
    return LLMHandler(context)


@pytest.fixture
def failing_gateway():
    client = MagicMock()
    client.with_options.return_value = client
    client.chat.completions.create.side_effect = RuntimeError("gateway is down")
    with patch(
        "agentcc.services.platform_key.get_org_gateway_client",
        return_value=(client, MagicMock()),
    ):
        yield client


CASES = [
    ("openai", "openai", "gpt-4o-mini", "/v1/chat/completions"),
    ("anthropic", "anthropic", "claude-3-5-haiku-20241022", "/v1/messages"),
    ("groq", "groq", "groq/llama-3.1-8b-instant", "/v1/chat/completions"),
]


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(("gateway_name", "provider", "model", "path"), CASES)
def test_run_prompt_fallback_calls_the_saved_host(
    org, wire, failing_gateway, gateway_name, provider, model, path, mode
):
    save_gateway_key(org, gateway_name, f"https://{HOST}")
    handler = _handler(org, model, provider)

    if mode == "sync":
        response = handler.execute_sync()
    else:
        with patch(
            "agentcc.services.platform_key.get_org_gateway_client", return_value=None
        ):
            response = asyncio.run(
                handler._regular_execution_async(handler._build_payload(), 0.0)
            )

    assert response.response == "pong"
    assert [(r.url.host, r.url.path) for r in wire] == [(HOST, path)]
    assert KEY in str(wire[0].headers.raw)


def test_the_gateway_request_is_the_same_as_for_a_vendor_key(org, wire):
    save_gateway_key(org, "openai", f"https://{HOST}")
    gateway = MagicMock()
    gateway.with_options.return_value = gateway
    gateway.chat.completions.create.side_effect = RuntimeError("down")
    with patch(
        "agentcc.services.platform_key.get_org_gateway_client",
        return_value=(gateway, MagicMock()),
    ):
        _handler(org, "gpt-4o-mini", "openai").execute_sync()

    sent = gateway.chat.completions.create.call_args.kwargs
    assert sent["model"] == "gpt-4o-mini"
    assert "api_base" not in sent
    # The gateway holds the row's key itself: none crosses the wire.
    assert KEY not in str(sent)


def test_payload_of_every_run_prompt_path_names_the_saved_host(org):
    save_gateway_key(org, "openai", f"https://{HOST}")
    handler = _handler(org, "gpt-4o-mini", "openai")
    seen = []

    with (
        patch.object(
            handler, "_regular_execution", side_effect=lambda p, _s: seen.append(p)
        ),
        patch.object(
            handler, "_streaming_execution", side_effect=lambda p, _s: seen.append(p)
        ),
    ):
        handler.execute_sync(streaming=False)
        handler.execute_sync(streaming=True)

    async def record(payload, _start):
        seen.append(payload)

    with (
        patch.object(handler, "_regular_execution_async", side_effect=record),
        patch.object(handler, "_streaming_execution_async", side_effect=record),
    ):
        asyncio.run(handler.execute_async(streaming=False))
        asyncio.run(handler.execute_async(streaming=True))

    assert [p["api_base"] for p in seen] == [f"https://{HOST}/v1"] * 4


@pytest.mark.parametrize(("gateway_name", "provider", "model", "path"), CASES)
def test_eval_judge_call_goes_to_the_saved_host(
    org, wire, gateway_name, provider, model, path
):
    save_gateway_key(org, gateway_name, f"https://{HOST}")
    llm = LLM(
        provider=provider,
        model_name=model,
        api_key=resolve(org, provider),
        config={},
    )

    with patch.object(LLM, "_call_llm_through_gateway", return_value=None):
        answer = llm.call_llm([{"role": "user", "content": "ping"}], provider)

    assert answer == "pong"
    assert [(r.url.host, r.url.path) for r in wire] == [(HOST, path)]


def test_the_anthropic_sdk_client_is_built_for_the_saved_host(org):
    save_gateway_key(org, "anthropic", f"https://{HOST}/v1")

    llm = LLM(
        provider="anthropic",
        model_name="claude-3-5-haiku-20241022",
        api_key=resolve(org, "anthropic"),
        config={},
    )

    assert llm.llm_client.base_url.host == HOST
    assert llm.llm_client_async.base_url.host == HOST


def test_openai_transcription_keeps_the_saved_host(org):
    save_gateway_key(org, "openai", f"https://{HOST}")
    llm = LLM(
        provider="openai",
        model_name="gpt-4o-mini",
        api_key=resolve(org, "openai"),
        config={},
    )

    with patch("agentic_eval.core.llm.llm.OpenAI") as client:
        llm._try_openai_transcription(b"audio")

    client.assert_called_once_with(api_key=KEY, base_url=f"https://{HOST}/v1")


def test_a_settings_key_is_still_the_one_the_judge_sends_through_the_gateway(
    org, monkeypatch
):
    monkeypatch.setenv("AGENTCC_PLATFORM_BYOK_ROUTING_ENABLED", "true")
    save_gateway_key(org, "openai", f"https://{HOST}")
    llm = LLM.__new__(LLM)
    llm.provider = "openai"
    llm.org_id = str(org.id)
    llm.workspace_id = None
    llm.config = {}

    llm.api_key = "settings-key"
    assert "settings-key" in llm._resolve_org_byok_gateway_headers().values()
    llm.api_key = resolve(org, "openai")
    assert KEY not in str(llm._resolve_org_byok_gateway_headers())


# ----------------------------------- callers with only the vendor's address


def test_jev_reports_no_key_for_a_custom_typesafe_host(org):
    save_gateway_key(org, "typesafe", f"https://{HOST}")

    with pytest.raises(MissingProviderKeyError):
        _get_typesafe_api_key(org.id)


def _prompt_generation_deployment(monkeypatch, *, is_cloud):
    """A deployment whose only platform key is AGENTCC_INTERNAL_API_KEY."""
    from django.conf import settings

    monkeypatch.delattr(settings, "AGENTCC_INTERNAL_API_KEY", raising=False)
    monkeypatch.setattr(settings, "EE_LICENSE_KEY", "", raising=False)
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm._is_cloud_deployment", lambda: is_cloud
    )
    for var in (
        "EE_LICENSE_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "PROMPT_GENERATE_MODEL",
        "PROMPT_GENERATE_PROVIDER",
        "BEDROCK_SONNET_ARN",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")


def test_prompt_generation_on_cloud_never_uses_customer_gateway_keys(org, monkeypatch):
    _prompt_generation_deployment(monkeypatch, is_cloud=True)
    save_gateway_key(org, "openai", f"https://{HOST}")
    save_gateway_key(org, "anthropic", "https://api.anthropic.com", key="vendor-key")

    resolved = resolve_prompt_generate_llm_config(organization_id=org.id)

    assert resolved.source == "platform_default"
    assert resolved.provider == "vertex_ai"
    assert resolved.api_key is None


def test_self_hosted_prompt_generation_skips_a_key_for_a_custom_host(org, monkeypatch):
    _prompt_generation_deployment(monkeypatch, is_cloud=False)
    save_gateway_key(org, "openai", f"https://{HOST}")

    with pytest.raises(PromptGenerateCredentialsError, match="Provider API Keys"):
        resolve_prompt_generate_llm_config(organization_id=org.id)

    save_gateway_key(org, "anthropic", "https://api.anthropic.com", key="vendor-key")
    resolved = resolve_prompt_generate_llm_config(organization_id=org.id)

    assert resolved.source == "org_byok_fallback"
    assert resolved.provider == "anthropic"
    assert resolved.api_key == "vendor-key"


def test_speech_handlers_refuse_a_key_for_a_custom_host(org):
    save_gateway_key(org, "cartesia", f"https://{HOST}")
    handler = OtherServicesManager().get_speech_handler("cartesia")

    with patch("requests.post") as post, pytest.raises(Exception) as refused:
        handler(SimpleNamespace(model="cartesia/sonic"), 0.0, resolve(org, "cartesia"))

    post.assert_not_called()
    assert KEY not in str(refused.value)


def test_a_custom_voice_is_not_checked_with_a_key_for_a_custom_host(org):
    save_gateway_key(org, "cartesia", f"https://{HOST}")

    with patch("requests.get") as get, pytest.raises(ValidationError, match="base URL"):
        create_custom_voice(org, "Voice", "voice-1", "cartesia")

    get.assert_not_called()


@pytest.mark.requires_ee
@pytest.mark.parametrize(
    ("gateway_name", "provider", "model", "url_method", "url"),
    [
        (
            "openai",
            "openai",
            "gpt-4o-mini",
            "_openai_chat_completions_url",
            f"https://{HOST}/v1/chat/completions",
        ),
        (
            "anthropic",
            "anthropic",
            "claude-3-5-haiku-20241022",
            "_anthropic_messages_url",
            f"https://{HOST}/v1/messages",
        ),
        (
            "google",
            "vertex_ai",
            "gemini-2.5-flash",
            "_openai_chat_completions_url",
            f"https://{HOST}/v1beta/openai/chat/completions",
        ),
    ],
)
def test_agent_evaluator_calls_the_saved_host(
    org, gateway_name, provider, model, url_method, url
):
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
    from ee.falcon_ai.llm_client import FalconLLMClient

    save_gateway_key(org, gateway_name, f"https://{HOST}")
    evaluator = AgentEvaluator.__new__(AgentEvaluator)
    evaluator.organization_id = str(org.id)
    evaluator.workspace_id = None

    with patch(
        "model_hub.utils.custom_model_credentials.api_base_url_error",
        return_value=None,
    ):
        name, kwargs = evaluator._resolve_direct_provider_client_kwargs(provider, model)

    client = FalconLLMClient(provider=provider, model=name, **kwargs)
    assert getattr(client, url_method)() == url


@pytest.mark.requires_ee
def test_agent_evaluator_refuses_a_forbidden_host(org):
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        InvalidProviderKeyError,
    )
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    save_gateway_key(org, "openai", "http://169.254.169.254")
    evaluator = AgentEvaluator.__new__(AgentEvaluator)
    evaluator.organization_id = str(org.id)
    evaluator.workspace_id = None

    with pytest.raises(InvalidProviderKeyError):
        evaluator._resolve_direct_provider_client_kwargs("openai", "gpt-4o-mini")


def test_a_settings_key_still_wins_over_the_gateway_key(org):
    save_gateway_key(org, "openai", f"https://{HOST}")
    ApiKey.no_workspace_objects.create(
        organization=org, provider="openai", key="settings-key"
    )

    assert resolve(org, "openai") == "settings-key"
    assert lookup_gateway_provider_credential(org.id, "openai")[1]["api_key"] == KEY
