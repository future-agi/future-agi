"""Agent evaluations on the organization's own model, without the managed gateway.

A self-hosted install with no license can't reach the managed gateway. An
evaluation on a custom model then runs at that model's own address with the
credentials saved with it, and one on another provider's catalog model runs with
the key saved for that provider. A model that can't be called directly gives a
reason the user can act on. Managed-only models still need a license.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from accounts.models.workspace import Workspace
from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from agentic_eval.core_evals.run_prompt.litellm_models import (
    InvalidCustomModelKeyError,
    MissingProviderKeyError,
)
from ee.evals.llm.agent_evaluator.evaluator import (
    AgentEvaluator,
    ManagedGatewayRequiredError,
)
from ee.evals.llm.agent_evaluator.tests.test_managed_transport import (
    _FAKE_VERTEX_SA,
    _OPERATOR_ENV,
    _make_org_and_workspace,
)
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils.custom_model_credentials import (
    API_BASE_NOT_ALLOWED,
    API_KEY_REQUIRED,
    AWS_CREDENTIALS_REQUIRED,
)
from tfc.middleware.workspace_context import clear_workspace_context

API_BASE = "http://models.example.test:11434/v1"
OWN_KEY = "own-model-key"
OPENAI_CONFIG = {"key": OWN_KEY, "api_base": API_BASE}
VERDICT = '{"result": "Pass", "explanation": "ok"}'

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean_workspace_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.fixture(autouse=True)
def _operator_env(monkeypatch):
    """The server has keys of its own; no run here may use them."""
    for name, value in _OPERATOR_ENV.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def allowed_address(monkeypatch):
    monkeypatch.setattr(
        "model_hub.utils.custom_model_credentials.api_base_url_error",
        lambda *_args, **_kwargs: None,
    )


@pytest.fixture
def scope(user):
    return _make_org_and_workspace(user, "Own-Model")


def _save_model(scope, name, provider="openai", config=None, rates=(0, 0)):
    organization, workspace = scope
    return CustomAIModel.no_workspace_objects.create(
        user_model_id=name,
        provider=provider,
        key_config=OPENAI_CONFIG if config is None else config,
        input_token_cost=rates[0],
        output_token_cost=rates[1],
        organization=organization,
        workspace=workspace,
    )


def _save_key(scope, provider, key):
    organization, workspace = scope
    ApiKey.no_workspace_objects.create(
        organization=organization, workspace=workspace, provider=provider, key=key
    )


def _evaluator(scope, model):
    organization, workspace = scope
    return AgentEvaluator(
        rule_prompt="Check {{input}}.",
        model=model,
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )


def _run(evaluator, *, managed=False, tokens=(0, 0)):
    """Run the evaluation up to the agent loop and return the client it got."""
    clients = []

    async def agent_run(loop, *_args, **_kwargs):
        clients.append(loop.llm_client)
        loop.final_turn_content = VERDICT
        return {
            "content": VERDICT,
            "tool_calls": [],
            "input_tokens": tokens[0],
            "output_tokens": tokens[1],
        }

    with (
        patch.object(
            AgentEvaluator, "_managed_ai_available", staticmethod(lambda: managed)
        ),
        patch("ee.falcon_ai.agent.AgentLoop.run", new=agent_run),
    ):
        evaluator.run(input="sample text")
    assert len(clients) == 1
    return clients[0]


def _refused(evaluator, error):
    """Run an evaluation that must stop with ``error`` before any model call."""
    agent_run = AsyncMock()
    with (
        patch.object(
            AgentEvaluator, "_managed_ai_available", staticmethod(lambda: False)
        ),
        patch("ee.falcon_ai.agent.AgentLoop.run", new=agent_run),
        pytest.raises(error) as raised,
    ):
        evaluator.run(input="sample text")
    agent_run.assert_not_awaited()
    return raised.value


# A name of no known family, ids with a slash and a known family's name: the
# saved row decides, never the name.
@pytest.mark.parametrize(
    "name", ["qwen2.5:3b", "openai/gpt-oss-20b", "groq/my-model", "gpt-4o", "claude-x"]
)
def test_a_custom_model_runs_at_its_own_address_with_its_own_key(
    scope, allowed_address, name
):
    _save_key(scope, "openai", "openai-provider-key")
    _save_model(scope, name)

    client = _run(_evaluator(scope, name))

    assert client.use_managed_gateway is False
    assert client.provider == "openai"
    assert client.model == name
    assert client.api_key == OWN_KEY
    assert client._openai_chat_completions_url() == f"{API_BASE}/chat/completions"


def test_the_custom_models_server_gets_the_call(scope, allowed_address):
    _save_model(scope, "qwen2.5:3b")
    client = _run(_evaluator(scope, "qwen2.5:3b"))
    sent = []

    class Response:
        status_code = 200

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            yield 'data: {"choices": [{"delta": {"content": "ok"}}]}'
            yield "data: [DONE]"

    class Stream:
        async def __aenter__(self):
            return Response()

        async def __aexit__(self, *_exc):
            return False

    class AsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        def stream(self, method, url, *, json, headers):
            sent.append((method, url, json["model"], headers["Authorization"]))
            return Stream()

    async def consume():
        messages = [{"role": "user", "content": "hi"}]
        return [chunk async for chunk in client._stream_openai(messages)]

    with patch("ee.falcon_ai.llm_client.httpx.AsyncClient", AsyncClient):
        chunks = asyncio.run(consume())

    assert len(chunks) == 1
    assert sent == [
        ("POST", f"{API_BASE}/chat/completions", "qwen2.5:3b", f"Bearer {OWN_KEY}")
    ]


def test_a_custom_model_without_an_address_uses_the_providers(scope):
    _save_model(scope, "openai/my-tuned-model", config={"key": OWN_KEY})

    client = _run(_evaluator(scope, "openai/my-tuned-model"))

    assert client.model == "my-tuned-model"
    assert client.api_key == OWN_KEY
    assert client.api_url == "https://api.openai.com"


def test_a_custom_anthropic_model_uses_its_own_key(scope):
    _save_key(scope, "anthropic", "anthropic-provider-key")
    _save_model(scope, "claude-tuned", "anthropic", {"key": OWN_KEY})

    client = _run(_evaluator(scope, "claude-tuned"))

    assert (client.provider, client.model) == ("anthropic", "claude-tuned")
    assert client.api_key == OWN_KEY
    assert client.api_url == "https://api.anthropic.com"


def test_a_custom_bedrock_model_uses_its_own_aws_keys(scope):
    config = {
        "aws_access_key_id": "AKIAOWNMODEL",
        "aws_secret_access_key": "own-secret",
        "aws_region_name": "eu-west-1",
    }
    _save_model(scope, "bedrock/qwen.qwen3-32b-v1:0", "bedrock", config)

    client = _run(_evaluator(scope, "bedrock/qwen.qwen3-32b-v1:0"))

    assert (client.provider, client.model) == ("bedrock", "qwen.qwen3-32b-v1:0")
    assert client.aws_access_key_id == "AKIAOWNMODEL"
    assert client.aws_secret_access_key == "own-secret"
    assert client.bedrock_region == "eu-west-1"


def test_a_custom_vertex_model_uses_its_own_service_account(scope):
    _save_model(scope, "vertex_ai/gemini-2.5-pro", "vertex_ai", _FAKE_VERTEX_SA)

    client = _run(_evaluator(scope, "vertex_ai/gemini-2.5-pro"))

    assert (client.provider, client.model) == ("vertex_ai", "google/gemini-2.5-pro")
    assert client.vertex_credentials["project_id"] == "tenant-vertex-proj"


def test_a_custom_model_is_priced_at_its_own_rates(scope, allowed_address):
    # Also when its name is one the catalog has a price for.
    _save_model(scope, "gpt-4o", rates=(0.5, 2))
    evaluator = _evaluator(scope, "gpt-4o")

    _run(evaluator, tokens=(1_000_000, 100_000))

    assert evaluator.cost["total_cost"] == pytest.approx(0.7)


def test_another_workspaces_custom_model_is_not_used(scope, user, allowed_address):
    organization, _ = scope
    sibling = Workspace.no_workspace_objects.create(
        name="Sibling",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    _save_model((organization, sibling), "qwen2.5:3b")

    error = _refused(_evaluator(scope, "qwen2.5:3b"), EvalConfigError)

    assert "not available in the current model catalog" in str(error)


@pytest.mark.parametrize(
    "provider,config,reason",
    [
        ("openai", {"key": " ", "api_base": API_BASE}, API_KEY_REQUIRED),
        (
            "openai",
            {"key": OWN_KEY, "api_base": "http://169.254.169.254/v1"},
            API_BASE_NOT_ALLOWED,
        ),
        # A Bedrock API key passes the shared check, but this client signs
        # with AWS keys only.
        (
            "bedrock",
            {"api_key": "bearer-only", "aws_region_name": "us-east-1"},
            AWS_CREDENTIALS_REQUIRED,
        ),
    ],
    ids=["blank-key", "refused-address", "bedrock-api-key"],
)
def test_unusable_saved_credentials_name_what_to_fix(scope, provider, config, reason):
    _save_key(scope, "openai", "openai-provider-key")
    _save_model(scope, "my-model", provider, config)

    error = _refused(_evaluator(scope, "my-model"), InvalidCustomModelKeyError)

    assert reason in str(error)


@pytest.mark.parametrize(
    "provider,config",
    [
        ("azure", {"key": OWN_KEY, "api_base": "https://acme.openai.azure.com"}),
        ("custom", {"url": "https://models.example.test/predict"}),
    ],
)
def test_a_provider_that_cannot_be_called_directly_says_so(scope, provider, config):
    _save_model(scope, "my-model", provider, config)

    error = _refused(_evaluator(scope, "my-model"), EvalConfigError)

    assert "'my-model'" in str(error)
    assert "license" in str(error)


@pytest.mark.parametrize(
    "model,provider,sent_name,url",
    [
        (
            "groq/llama-3.3-70b-versatile",
            "groq",
            "llama-3.3-70b-versatile",
            "https://api.groq.com/openai/v1/chat/completions",
        ),
        (
            # Not OpenAI's own model, whatever its last part looks like.
            "openrouter/openai/gpt-4o",
            "openrouter",
            "openai/gpt-4o",
            "https://openrouter.ai/api/v1/chat/completions",
        ),
    ],
)
def test_a_catalog_model_uses_the_key_saved_for_its_provider(
    scope, model, provider, sent_name, url
):
    _save_key(scope, provider, "saved-provider-key")

    client = _run(_evaluator(scope, model))

    assert client.use_managed_gateway is False
    assert client.model == sent_name
    assert client.api_key == "saved-provider-key"
    assert client._openai_chat_completions_url() == url


def test_a_catalog_model_with_no_saved_key_names_the_provider(scope):
    error = _refused(
        _evaluator(scope, "groq/llama-3.3-70b-versatile"), MissingProviderKeyError
    )

    assert error.provider == "groq"


@pytest.mark.parametrize("model", ["turing_large", "protect"])
def test_managed_only_models_still_need_a_license(scope, model):
    # Also when a custom model is saved under the managed model's name.
    _save_model(scope, model, config={"key": OWN_KEY})
    evaluator = _evaluator(scope, model)
    evaluator._current_eval_id = "eval-1"

    with (
        patch.object(
            AgentEvaluator, "_managed_ai_available", staticmethod(lambda: False)
        ),
        pytest.raises(ManagedGatewayRequiredError, match="license"),
    ):
        evaluator._run_agent("Check the answer.")


def test_a_licensed_install_keeps_the_managed_gateway(scope, allowed_address):
    _save_model(scope, "qwen2.5:3b")

    client = _run(_evaluator(scope, "qwen2.5:3b"), managed=True)

    assert client.use_managed_gateway is True
    assert client.api_key is None
